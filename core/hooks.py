"""Hooks: replaceable executables with a JSON contract.

A hook is any executable file ``<hooks-dir>/<kind>/<name>`` (any language).

    stdin   one JSON object: the request (documented per kind in hooks/README.md)
    stdout  progress lines (free text, shown as they come; `{"progress": N}` sets a job's percent) and,
            as the LAST line, one JSON object: the result
    exit    0 ok | 2 not applicable / nothing found (result still parsed) | other = failure
            (stderr / last stdout lines are surfaced in the error)

Search order (first match wins): $BSP_HOOKS_PATH (":"-separated), the caller's dirs
(host config, then: the site before the shipped platforms), ~/.config/boardctrl/hooks, then the core
hooks/ of the repo — so a site or a pack can add or override a hook without
touching core. A hook gets that search path as $BSP_HOOK_DIRS, so it can hand part of its work to another
(a site flasher that reads packages the way the platform's does, say).
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from core import naming, proc
from core.errors import HardwareError, HardwareTimeout, InvalidRequest, NotFound

REPO_HOOKS = Path(__file__).resolve().parents[1] / "hooks"


@dataclass
class HookResult:
    name: str
    code: int
    data: dict[str, Any]
    lines: list[str]
    elapsed_s: float

    @property
    def applicable(self) -> bool:
        return self.code == 0


def _tools_dir() -> Optional[str]:
    """The install's tools directory (programs that live beside boardctrld: a vendor flasher, say), handed to hooks as
    $BOARDCTRL_TOOLS unless the environment already names it. The unit sets it; a host installed before it did has it
    beside the venv boardctrld runs from (`<prefix>/tools`), or beside the site (`<site>/../tools`)."""
    given = os.environ.get("BOARDCTRL_TOOLS")
    if given:
        return given
    prefix = Path(sys.executable).parent.parent
    cands = [prefix / "tools"]
    if prefix.name == "current":
        cands.append(prefix.parent / "tools")
    site = naming.get("BOARDCTRL_SITE") or "/etc/boardctrl/site"
    cands.append(Path(site).expanduser().parent / "tools")
    for cand in cands:
        if cand.is_dir():
            return str(cand)
    return str(cands[0])


class HookRunner:
    def __init__(self, extra_dirs: tuple[str, ...] = (), env: dict[str, str] | None = None):
        env_dirs = [p for p in naming.get("BOARDCTRL_HOOKS_PATH", "").split(":") if p]
        dirs = [*env_dirs, *extra_dirs, str(Path.home() / ".config" / naming.CMD / "hooks"), str(REPO_HOOKS)]
        self.dirs = [Path(d).expanduser() for d in dirs]
        # The host config's `env:` map: in the hook's process environment too, so shell hooks can
        # use `${NAME:-default}` as they always have.
        self.env = dict(env or {})

    def find(self, kind: str, name: str) -> Path:
        for d in self.dirs:
            p = d / kind / name
            if p.is_file() and os.access(p, os.X_OK):
                return p
        raise NotFound(f"no hook {kind}/{name}", hint=f"available: {', '.join(self.names(kind)) or '(none)'}; "
                                                       f"search path: {', '.join(map(str, self.dirs))}")

    def names(self, kind: str) -> list[str]:
        seen: dict[str, None] = {}
        for d in self.dirs:
            k = d / kind
            if k.is_dir():
                for p in sorted(k.iterdir()):
                    if p.is_file() and os.access(p, os.X_OK) and not p.name.startswith((".", "_")):
                        seen.setdefault(p.name)
        return list(seen)

    def declares(self, kind: str, name: str, capability: str) -> bool:
        """Whether the hook says it has `capability`: a line `boardctrl-hook: <capability> ...` in its first 8 KB (a
        comment or docstring line). A hook written before the rename says `bsp-hook:`, which still counts. A hook that
        says nothing has none, so it is never called in a mode it does not know."""
        try:
            head = self.find(kind, name).read_bytes()[:8192].decode("utf-8", "replace")
        except (NotFound, OSError):
            return False
        for line in head.splitlines():
            s = line.strip().lstrip("#").strip()
            for prefix in ("boardctrl-hook:", "bsp-hook:"):
                if s.startswith(prefix) and capability in s[len(prefix):].replace(",", " ").split():
                    return True
        return False

    def check(self, kind: str, name: str, request: dict[str, Any], timeout: float = 30) -> dict[str, Any]:
        """Ask a hook whether it can run here, before anything is fetched or a board is touched:
        `{"ready": bool, "reason": str, "hint": str}`. A hook that declares `boardctrl-hook: check` gets the request with
        `"check": true`, must not touch hardware, and answers `{"ready": true}` (exit 0) or `{"ready": false,
        "reason", "hint"}`; one that declares nothing is taken as ready once it is found."""
        try:
            self.find(kind, name)
        except NotFound:
            return {"ready": False, "reason": f"no hook {kind}/{name} on this host", "hint": ""}
        if not self.declares(kind, name, "check"):
            return {"ready": True, "reason": "", "hint": ""}
        try:
            r = proc.run([str(self.find(kind, name))], input=json.dumps({**request, "check": True}), timeout=timeout,
                         grace=2, env={**os.environ, "BOARDCTRL_TOOLS": _tools_dir(), **self.env,
                                       "BOARDCTRL_HOOK_KIND": kind, "BOARDCTRL_HOOK_NAME": name,
                                       "BSP_HOOK_CHECK": "1", "PYTHONUNBUFFERED": "1"})
        except proc.TimedOut:
            return {"ready": False, "reason": f"its check did not answer in {timeout:g}s", "hint": ""}
        except OSError as e:
            return {"ready": False, "reason": f"cannot run it: {e.strerror or e}", "hint": ""}
        data: dict[str, Any] = {}
        for line in reversed((r.stdout or "").splitlines()):
            obj = _json_object(line)
            if obj is not None:
                data = obj
                break
        ready = r.returncode == 0 and data.get("ready", True) is not False and not data.get("error")
        reason = "" if ready else str(data.get("reason") or data.get("error")
                                      or ((r.stderr or "").strip().splitlines() or [f"its check exited {r.returncode}"])[-1])
        return {"ready": ready, "reason": reason, "hint": "" if ready else str(data.get("hint") or "")}

    def run(self, kind: str, name: str, request: dict[str, Any], timeout: float = 120,
            log: Optional[Callable[[str], None]] = None,
            progress: Optional[Callable[[float], None]] = None) -> HookResult:
        """Run a hook. Its stdout lines reach `log` as they come (prefixed `<kind>/<name>: `), so a long hook shows
        what it does while it runs. A line that is a JSON object with a progress value (`{"progress": 42}` or
        `{"type": "progress", "value": 42}`, percent) goes to `progress` instead, and to `log` as `42%` when it
        changed. The last JSON object line is the result. On timeout, or when the job running it is cancelled, the
        hook and what it started get SIGTERM (so they can let go of a device), then SIGKILL."""
        path = self.find(kind, name)
        t0 = time.monotonic()
        prefix = f"{kind}/{name}: "
        lines: list[str] = []
        held: list[Optional[dict[str, Any]]] = [None]   # the latest JSON object line: the result if nothing follows
        raw_held = [""]
        shown: list[Optional[int]] = [None]

        def emit(line: str) -> None:
            lines.append(line)
            if log:
                log(prefix + line)

        def use(obj: dict[str, Any], raw: str) -> None:
            """A JSON object line that turned out not to be the last one."""
            pct = _progress_of(obj)
            if pct is None:
                emit(raw)
                return
            if progress:
                progress(pct)
            msg = obj.get("msg") or obj.get("message")
            if int(pct) != shown[0] or msg:
                shown[0] = int(pct)
                emit(f"{pct:g}%" + (f" {msg}" if msg else ""))

        def on_line(line: str) -> None:
            if not line.strip():
                return
            if held[0] is not None:
                use(held[0], raw_held[0])
                held[0] = None
            obj = _json_object(line)
            if obj is not None:
                held[0], raw_held[0] = obj, line
            else:
                emit(line)

        # Its own process group: a timeout or a cancel stops the hook and what it started (SIGTERM, so it can let
        # go of a device, then SIGKILL).
        try:
            r = proc.run([str(path)], input=json.dumps(request), timeout=timeout, on_line=on_line, grace=10,
                         env={**os.environ, "BOARDCTRL_TOOLS": _tools_dir(), **self.env,
                              "BOARDCTRL_HOOK_KIND": kind, "BOARDCTRL_HOOK_NAME": name,
                              "BOARDCTRL_HOOK_DIRS": ":".join(map(str, self.dirs)), "PYTHONUNBUFFERED": "1"})
        except proc.TimedOut as t:
            raise HardwareTimeout(f"hook {kind}/{name} timed out after {timeout:g}s",
                                  hint="give it more time (a timeout option of the command, or the recipe step's "
                                       "`timeout`), and check what it printed last",
                                  details={"stdout": lines[-20:], "stderr": (t.result.stderr or "")[-1500:]}) from None
        err = r.stderr or ""
        data: dict[str, Any] = held[0] if held[0] is not None else {}
        res = HookResult(name, r.returncode, data, lines, round(time.monotonic() - t0, 2))
        if r.returncode not in (0, 2):
            msg = data.get("error") or (err.strip().splitlines() or lines or ["(no output)"])[-1]
            raise HardwareError(f"hook {kind}/{name} failed (exit {r.returncode}): {msg}",
                                hint=data.get("hint") or f"run it by hand: echo '<json>' | {path}",
                                details={"stderr": err[-1500:], "stdout": lines[-20:]})
        if not data and r.returncode == 0:
            raise InvalidRequest(f"hook {kind}/{name} printed no JSON result on its last line",
                                 hint="hooks must end stdout with one JSON object")
        return res


def _json_object(line: str) -> Optional[dict[str, Any]]:
    s = line.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None
    try:
        obj = json.loads(s)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _progress_of(obj: dict[str, Any]) -> Optional[float]:
    """The percent a progress line carries: `{"progress": N}` or `{"type": "progress", "value": N}`."""
    v = obj.get("progress") if "progress" in obj else obj.get("value") if obj.get("type") == "progress" else None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return max(0.0, min(100.0, float(v)))
