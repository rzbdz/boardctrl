"""Client-side state and fleet logic for the `bsp` CLI (stdlib only).

Fleet = the bsp hosts this CLI talks to, discovered with zero configuration:
  * host mode  — a boardctrld answers on 127.0.0.1: only that host (it drives its own boards)
  * remote mode — otherwise: every configured remote (built-in list + ~/.config/boardctrl/remotes.json)
  `-r NAME[,NAME|all]` overrides either.
DUT commands are routed to whichever host owns the DUT.
"""

from __future__ import annotations

from core import naming

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from frontends.cli.remotes import Remote, RemoteError, RemoteStore
from frontends.cli.transport import Unreachable


def config_dir() -> Path:
    """Where this client keeps its state: $BOARDCTRL_CONFIG's directory, else ~/.config/boardctrl."""
    if naming.get("BOARDCTRL_CONFIG"):
        return Path(naming.get("BOARDCTRL_CONFIG") or "").parent
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "boardctrl"


# ------------------------------------------------------------- leases --
class LeaseBook:
    """Remembers lease tokens this user acquired (dut:<id>, sdk:<id>) so later
    commands need no --lease. Disabled in stateless mode (use BOARDCTRL_LEASE / --lease)."""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.path = config_dir() / "leases.json"
        self.data: dict[str, Any] = {}
        if enabled and self.path.exists():
            try:
                self.data = json.loads(self.path.read_text())
            except ValueError:
                self.data = {}

    def get(self, key: str) -> str | None:
        e = self.data.get(key)
        if e and e.get("expires", 0) > time.time():
            return e["token"]
        return None

    def put(self, key: str, token: str, ttl: int, **extra: Any) -> None:
        if not self.enabled:
            return
        self.data[key] = {"token": token, "expires": time.time() + ttl, **extra}
        self._save()

    def drop(self, key: str) -> None:
        if self.enabled and self.data.pop(key, None) is not None:
            self._save()

    def drop_token(self, token: str | None) -> None:
        """Forget a lease by its token: what a board's release names (the token, not the book's key)."""
        if not self.enabled or not token:
            return
        gone = [k for k, e in self.data.items() if e.get("token") == token]
        for key in gone:
            del self.data[key]
        if gone:
            self._save()

    def tokens(self) -> str | None:
        """The live tokens to present on every request (`X-Boardctrl-Lease`), so a host's own check of a board's
        lease lets its holder through whatever verb they use; `$BOARDCTRL_LEASE` counts for a stateless caller."""
        now = time.time()
        held = [e["token"] for e in self.data.values() if e.get("expires", 0) > now and e.get("token")]
        env = naming.get("BOARDCTRL_LEASE")
        if env:
            held.append(env)
        return " ".join(dict.fromkeys(held)) or None

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)


# --------------------------------------------------------------- hosts --
class HostHandle:
    """One reachable boardctrld: its remote entry, working transport and host id."""

    def __init__(self, remote: Remote, transport: Any, status: dict[str, Any]):
        self.remote = remote
        self.transport = transport
        self.status = status
        self.id = status.get("host") or remote.name

    def call(self, tool: str, args: dict[str, Any] | None = None, timeout: float = 120) -> dict[str, Any]:
        return self.transport.request("POST", f"/api/v1/tools/{tool}", args or {}, timeout=timeout)

    def get(self, path: str, timeout: float = 30) -> Any:
        return self.transport.request("GET", path, timeout=timeout)


def connect(remote: Remote, quick: float = 2.0, leases: str | None = None) -> HostHandle:
    errors = []
    for t in remote.transports(leases):
        try:
            if t.kind == "http" and not t.reachable(quick):
                errors.append(f"{t.label}: no route")
                continue
            st = t.request("GET", "/api/v1/status", timeout=15)
            if not (st or {}).get("ok"):
                errors.append(f"{t.label}: not a boardctrld")
                continue
            return HostHandle(remote, t, st["result"])
        except Unreachable as e:
            errors.append(str(e))
    raise Unreachable(remote.name, "; ".join(errors) or "no transport configured")


class Fleet:
    def __init__(self, store: RemoteStore, selector: str | None, url: str | None, token: str | None,
                 leases: str | None = None, leases_now: Callable[[], str | None] | None = None):
        self.store = store
        self.selector = selector
        self.url = url
        self.token = token
        # What to present as lease tokens: the ones held when the fleet was made, and, where the book can tell later
        # (a command that just took a board's lease), the ones held then.
        self.leases = leases
        self.leases_now = leases_now
        self.errors: dict[str, str] = {}
        self._hosts: list[HostHandle] | None = None
        self._dut_rows_cache: list[tuple[HostHandle, list[str]]] | None = None
        self._dut_hosts: dict[str, HostHandle] = {}
        self.mode = "remote"

    def candidates(self) -> list[Remote]:
        if self.url or self.selector or naming.get("BOARDCTRL_URL") or naming.get("BOARDCTRL_REMOTE"):
            return self.store.select(self.url, self.selector, self.token)
        rs = self.store.remotes()
        local = rs.get("local")
        if local:
            try:
                h = connect(local, quick=0.5)
                if "dut" in h.status.get("modules", {}):     # a registry-only hostd drives no boards
                    self.mode = "local"
                    return [local]
            except Unreachable:
                pass
        default = self.store.default_name
        if default and default in rs and default != "local":
            return [rs[default]]
        return [r for n, r in rs.items() if n != "local"]

    def hosts(self) -> list[HostHandle]:
        if self._hosts is None:
            cands = self.candidates()
            out: list[HostHandle] = []

            def one(r: Remote):
                try:
                    return connect(r, leases=self._leases())
                except Unreachable as e:
                    self.errors[r.name] = str(e.reason)
                    return None

            with ThreadPoolExecutor(max_workers=8) as pool:
                for h in pool.map(one, cands):
                    if h:
                        out.append(h)
            if self.store.registry_error:
                self.errors["registry"] = self.store.registry_error
            self._hosts = out
        return self._hosts

    def _leases(self) -> str | None:
        return self.leases_now() if self.leases_now else self.leases

    def require(self) -> list[HostHandle]:
        hs = self.hosts()
        if not hs:
            detail = "; ".join(f"{k}: {v}" for k, v in self.errors.items())
            raise RemoteError(f"no bsp host reachable ({detail})", code="unreachable",
                              hint="check `bsp hosts`; add one with `bsp remote add NAME URL --ssh user@host`")
        return hs

    def fan(self, tool: str, args: dict[str, Any] | None = None, timeout: float = 120) -> list[tuple[HostHandle, dict]]:
        hs = self.require()
        with ThreadPoolExecutor(max_workers=8) as pool:
            res = list(pool.map(lambda h: _safe_call(h, tool, args, timeout), hs))
        return list(zip(hs, res))

    def _dut_rows(self) -> list[tuple[HostHandle, list[str]]]:
        if self._dut_rows_cache is None:
            rows: list[tuple[HostHandle, list[str]]] = []
            for h, r in self.fan("dut_list"):
                if r.get("ok"):
                    rows.append((h, [d["id"] for d in r["result"]]))
            self._dut_rows_cache = rows
        return self._dut_rows_cache

    def find_dut(self, dut: str) -> HostHandle:
        """The host of a DUT, by its name or its slot (`<host>/s3`; a bare `s3` when there is one host)."""
        host, _, slot = dut.rpartition("/")
        if host:
            for h in self.require():
                if h.id == host:
                    return h
            raise RemoteError(f"no reachable host {host!r} (from slot {dut})", code="not_found",
                              hint=f"hosts: {', '.join(h.id for h in self.hosts()) or '(none)'}")
        if re.fullmatch(r"s\d+", dut):
            hs = self.require()
            owners = [h for h in self.require() if dut in (((h.status.get("modules") or {}).get("dut") or {}).get("duts") or [])]
            if owners:
                return owners[0]
            if len(hs) == 1:
                return hs[0]
            raise RemoteError(f"slot {dut} is ambiguous with several hosts", code="invalid_request",
                              hint=f"name the host: {', '.join(f'{h.id}/{dut}' for h in hs)}")
        # A DUT's host does not change while this CLI runs (a rpc worker answers many commands); remember where each
        # DUT was found, and ask the hosts again only when one is not known there. Each host's /api/v1/status already
        # names its DUTs, so most lookups need no `dut_list` tool call; a DUT only in the detailed list is found there
        # and remembered too. A log window therefore does not pay for the fleet listing on every request. When a host
        # listing too has no such DUT, the known list says what there is, as before.
        known_host: HostHandle | None = self._dut_hosts.get(dut)
        if known_host is not None:
            for h in self.require():
                if h is known_host:
                    return h
        known: list[str] = []
        status_known = False
        for h in self.require():
            duts = ((h.status.get("modules") or {}).get("dut") or {}).get("duts")
            if not isinstance(duts, list):
                continue
            status_known = True
            known += [f"{i}@{h.id}" for i in duts]
            if dut in duts:
                for item in duts:
                    self._dut_hosts[item] = h
                return h
        if not status_known:
            rows = self._dut_rows()
            for h, ids in rows:
                known += [f"{i}@{h.id}" for i in ids]
                if dut in ids:
                    for item in ids:
                        self._dut_hosts[item] = h
                    return h
        import difflib
        if status_known:
            known = list(dict.fromkeys(known))

        names = [k.split("@")[0] for k in known]
        close = difflib.get_close_matches(dut, names, n=3, cutoff=0.4)
        raise RemoteError(
            f"no DUT {dut!r} on any reachable host", code="not_found",
            hint=(f"did you mean: {', '.join(close)}? " if close else "")
            + f"known: {', '.join(known) or '(none — run `bsp probe`)'}"
            + (f"; unreachable: {', '.join(self.errors)}" if self.errors else ""))


def _safe_call(h: HostHandle, tool: str, args, timeout) -> dict[str, Any]:
    try:
        return h.call(tool, args, timeout)
    except Unreachable as e:
        return {"ok": False, "error": {"code": "unreachable", "message": str(e)}}
