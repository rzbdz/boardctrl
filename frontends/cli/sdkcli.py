"""`boardctrl sdk ...` — SDK instances on build servers (client side, no service needed).

Everything runs on the build server through core/sdk/helper.py: piped over ssh,
or executed locally when the CLI already runs on that server.
"""

from __future__ import annotations

from core import naming

import argparse
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from core.errors import InvalidRequest, NotFound, BspError
from core.dut.artifacts import SLACK_S, when
from core.sdk.catalog import SdkCatalog, sharing

HELPER = Path(__file__).resolve().parents[2] / "core" / "sdk" / "helper.py"

# default (non -v) view: problems and milestones only; a heartbeat shows progress
HIGHLIGHT = re.compile(r"\berror\b|\bwarning:|\bfailed\b|\*\*\*|Image\.itb|\.itb\b.*(created|done)|"
                       r"^\s*(OBJCOPY|ITB|MKIMAGE)\s|^bsp:", re.I)


def catalog() -> SdkCatalog:
    from core.site import layered

    roots = layered("sdk")
    from frontends.cli.catalogcli import registry_files_stale, registry_layer

    stale: list[str] = []
    layer = registry_layer(stale)            # the registry's catalog above the site, when there is a registry
    if layer:
        roots.append(layer)
        registry_files_stale(stale)          # a cached catalog whose SoC facts and hooks are missing is half a picture
    for note in stale:
        print(note, file=sys.stderr)
    if naming.get("BOARDCTRL_SDK_CATALOG"):
        roots.append(Path(naming.get("BOARDCTRL_SDK_CATALOG")))
    return SdkCatalog(roots)


def _local_ips() -> set[str]:
    ips = {"127.0.0.1"}
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=3).stdout
        ips |= set(out.split())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ips


def is_local(server) -> bool:
    if naming.get("BOARDCTRL_SDK_LOCAL") == "1":
        return True
    fq = socket.getfqdn()
    names = {server.id, server.raw.get("dns", ""), server.host}
    return server.host in _local_ips() or fq in names or socket.gethostname() in names


def helper(inst, op: str, timeout: float = 120, **args: Any) -> Any:
    req = {"op": op, "path": inst.path, **args}
    src = HELPER.read_text()
    argv = ["python3", "-", json.dumps(req)]
    if not is_local(inst.server):
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", inst.server.ssh,
                " ".join(shlex.quote(a) for a in argv)]
    try:
        r = subprocess.run(argv, input=src, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise BspError(f"build server {inst.server.id} did not answer within {timeout:g}s") from None
    line = (r.stdout.strip().splitlines() or [""])[-1]
    try:
        reply = json.loads(line)
    except ValueError:
        raise BspError(f"cannot run the boardctrl helper on {inst.server.ssh}: {(r.stderr or r.stdout).strip()[-300:]}",
                       hint="needs ssh key access and python3 on the build server") from None
    if not reply.get("ok"):
        e = reply["error"]
        cls = {"conflict": _Conflict, "forbidden": _Forbidden, "not_found": NotFound,
               "invalid_request": InvalidRequest}.get(e.get("code"), BspError)
        raise cls(e["message"], hint=e.get("hint"), details=e.get("details"))
    return reply["result"]


class _Conflict(BspError):
    status, code = 409, "conflict"


class _Forbidden(BspError):
    status, code = 403, "forbidden"


class _CommandFailed(BspError):
    status, code = 400, "command_failed"


# ------------------------------------------------------------ commands --
def _key(i) -> str:
    return f"ws:{i.workspace.id}"            # leases belong to the workspace, not the SDK target


def sdk_list(args) -> tuple[Any, str]:
    items = [i.summary() for _, i in sorted(catalog().instances.items())]
    if getattr(args, "soc", None):
        items = [s for s in items if s["soc"] == args.soc]
    rows = [("SDK", "SOC", "WORKSPACE", "SERVER", "LOAD", "DOWNLOAD", "PATH")]
    rows += [(s["id"], s["soc"] or "-", s["workspace"], s["server"], s["boot"]["load"], s["boot"]["download"],
              s["path"]) for s in items]
    return items, _table(rows)


def _layout(i) -> dict[str, dict[str, Any]]:
    """Each component's directory in the SDK tree and the git branch it is on, read from the build server when it can
    be reached: a component the tree does not have is said so, not listed as if it were there."""
    components = i.component_dirs()
    try:
        answer = helper(i, "layout", components=components, timeout=30)
    except BspError:
        return {c: {**v, "exists": None, "branch": None} for c, v in components.items()}
    return answer.get("components", {})


def sdk_show(args) -> tuple[Any, str]:
    i = catalog().get(args.sdk)
    layout = _layout(i)
    out = {**i.summary(), "dev_projects": i.dev_projects, "artifacts": i.artifacts(),
           "component_dirs": layout,
           "shares_workspace_with": [x for x in sharing(catalog(), i.workspace.id) if x != i.id],
           "boot_notes": {m: b.notes for m, b in i.boot.items()},
           "breakers": {m: i.breakers(m) for m in i.boot}}
    text_lines = [f"{i.id}: {out['description']}",
                  f"  server     : {i.server.id} ({i.server.ssh})  path {i.path}",
                  f"  soc        : {i.soc}   workspace: {i.workspace.id}"
                  + (f" (shared with {', '.join(out['shares_workspace_with'])}: one lease covers all)"
                     if out["shares_workspace_with"] else ""),
                  f"  components : {', '.join(out['components'])}",
                  f"  dev repos  : {', '.join(i.dev_projects)}",
                  "  working in : any directory under path is this SDK's — see `boardctrl sdk where <dir>`",
                  "  component dirs (where each component is built; editing there edits this SDK):"]
    for comp in sorted(layout):
        entry = layout[comp]
        d = entry.get("dir") or "."
        full = i.path.rstrip("/") + "/" + d
        if entry.get("exists") is False:
            text_lines.append(f"    {comp:<12} {d:<18} (not in the tree right now)")
        elif entry.get("branch"):
            text_lines.append(f"    {comp:<12} {d:<18} branch {entry['branch']}" + (f" @{entry['head']}" if entry.get("head") else ""))
        else:
            text_lines.append(f"    {comp:<12} {d:<18}" + ("" if entry.get("exists") else " (not listed)"))
        text_lines.append(f"                 {full}")
    text_lines += ["  boot       : " + ", ".join(f"{m}={s}" for m, s in out['boot'].items()),
                   *[f"  break      : {m}: {', '.join(b)}" for m, b in out["breakers"].items() if b],
                   "  artifacts  :", *[f"    {r:<11} {p}" for r, p in out["artifacts"].items()]]
    return out, "\n".join(text_lines)


def sdk_where(args) -> tuple[Any, str]:
    """Which SDK (and component) a directory is in, resolved on the build server the directory would be on: the answer
    an agent needs so it does not mistake an SDK's U-Boot subdirectory for a tree outside the SDK."""
    from core.sdk.catalog import where as locate

    here = args.directory or "."
    answer = locate(catalog(), os.path.abspath(here))
    if not answer["in_sdk"]:
        return answer, "\n".join([
            f"{answer['directory']} is not inside any configured SDK ({', '.join(answer['known_sdks']) or 'none configured'}).",
            "It may be an SDK's build output, a copy, or outside: `boardctrl sdk list` shows the SDK paths, and",
            "`boardctrl sdk where <dir>` answers for a directory any one of them would hold."])
    lines = [f"{answer['directory']} is in SDK {', '.join(s['sdk'] for s in answer['in_sdk'])}:"]
    for s in answer["in_sdk"]:
        at = s["relative"] or "."
        line = f"  {s['sdk']} ({s['family']}, SoC {s['soc']}, workspace {s['workspace']})  root {s['root']}  here {at}"
        lines.append(line)
        if s["component"]:
            lines.append(f"    component {s['component']}: built by `boardctrl sdk build {s['sdk']} {s['component']}`")
        if s["project"]:
            lines.append(f"    dev repo {s['project']}: `boardctrl sdk acquire {s['sdk']}` branches it for a task")
        if s["in_repo_manifest"]:
            man = s["in_repo_manifest"]
            lines.append(f"    repo project {man['project']} (per {man['manifest']}): its checkout is this SDK's own tree")
        if s["shares_with"]:
            lines.append(f"    shares its workspace with {', '.join(s['shares_with'])}: one lease covers all")
    lines += ["", "Editing a file under an SDK's path is editing that SDK; build with `boardctrl sdk build <sdk> <component>`",
              "(a lease is only needed to stop others building in the tree meanwhile, not to make the edit count)."]
    return answer, "\n".join(lines)


def sdk_status(args) -> tuple[Any, str]:
    i = catalog().get(args.sdk)
    st = helper(i, "status", projects=i.dev_projects)
    lease = st.get("lease")
    shared = [x for x in sharing(catalog(), i.workspace.id) if x != i.id]
    lines = [f"{i.id} @ {i.server.id}:{i.path}  (workspace {i.workspace.id}"
             + (f", shared with {', '.join(shared)}" if shared else "") + ")",
             f"  lease : {lease['holder']} task={lease['task']} branch={lease['branch']} via {lease.get('sdk')} "
             f"({lease['expires_in_s']}s left)" if lease else "  lease : free"]
    for p in st["projects"]:
        lines.append(f"  {p['project']:<14} {p['branch']:<28} {p['head']} dirty={p['dirty']} stashes={p['stashes']}  {p['subject']}")
    for j in st.get("recent_jobs", [])[-3:]:
        lines.append(f"  job {j['id']}: {j['status']} {j['meta'].get('component', '')}")
    return st, "\n".join(lines)


def sdk_acquire(args, book) -> tuple[Any, str]:
    i = catalog().get(args.sdk)
    token = args.lease or naming.get("BOARDCTRL_SDK_LEASE") or book.get(_key(i))
    projects = args.projects.split(",") if args.projects else i.dev_projects
    res = helper(i, "acquire", task=args.task, holder=args.holder, ttl=args.ttl, token=token,
                 projects=projects, branch=args.branch, sdk=i.id, workspace=i.workspace.id)
    book.put(_key(i), res["token"], args.ttl, holder=args.holder, task=args.task)
    shared = [x for x in sharing(catalog(), i.workspace.id) if x != i.id]
    lines = [f"leased workspace {i.workspace.id} (sdk {i.id}) to {res['holder']} for task '{res['task']}' "
             f"({res['expires_in_s']}s)" + (f"; also covers {', '.join(shared)}" if shared else ""),
             f"token: {res['token']}"]
    for proj, rec in res["projects"].items():
        lines.append(f"  {proj}: was {rec['orig_branch']}@{rec['orig_head'][:12]}"
                     + (f", stashed local changes as {rec['stash'][:12]}" if rec.get("stash") else ", clean")
                     + f" -> now on {res['branch']}")
    lines.append(f"edit under {i.server.id}:{i.path}/{projects[0]} , then `boardctrl sdk build {i.id} <component>`")
    lines.append("a lease only keeps others from building in the tree meanwhile; editing or building by hand needs none")
    return res, "\n".join(lines)


def sdk_release(args, book) -> tuple[Any, str]:
    i = catalog().get(args.sdk)
    token = args.lease or naming.get("BOARDCTRL_SDK_LEASE") or book.get(_key(i))
    res = helper(i, "release", token=token, restore=not args.keep, force=args.force)
    book.drop(_key(i))
    if not res.get("released"):
        return res, res.get("message", "not leased")
    lines = [f"released {i.id} (task {res['task']}); {res['note']}"]
    for proj, r in res["projects"].items():
        lines.append(f"  {proj}: " + ", ".join(f"{k}={v}" for k, v in r.items()))
    return res, "\n".join(lines)


def sdk_build(args, book, out=sys.stdout) -> tuple[Any, str]:
    i = catalog().get(args.sdk)
    token = args.lease or naming.get("BOARDCTRL_SDK_LEASE") or book.get(_key(i))
    cmd = i.build_command(args.component, args.clean)
    job = helper(i, "build_start", command=cmd, component=args.component, token=token,
                 path_prepend=i.path_prepend, env_vars=i.env_vars)
    print(f"build job {job['id']} on {i.server.id}: {cmd}", file=out, flush=True)
    if job.get("attach"):
        print(f"  (attach: ssh {i.server.ssh} -t {job['attach']})", file=out, flush=True)
    if args.no_wait:
        return job, f"started; follow with `boardctrl sdk job {i.id} {job['id']}`"
    return follow_build(i, job["id"], args.verbose, out, args.timeout)


def follow_build(i, job_id: str, verbose: bool, out, timeout: float) -> tuple[Any, str]:
    offset, t0, tail, buf, count, beat = 0, time.time(), [], "", 0, time.time()
    while True:
        v = helper(i, "build_poll", id=job_id, offset=offset)
        offset = v["offset"]
        buf += v["chunk"]
        lines = buf.split("\n")
        buf = lines.pop()
        for line in lines:
            tail = (tail + [line])[-40:]
            count += 1
            if verbose or HIGHLIGHT.search(line):
                print(f"  | {line}", file=out, flush=True)
        if not verbose and time.time() - beat > 30:
            beat = time.time()
            last = tail[-1].strip()[:90] if tail else ""
            print(f"  ... {int(beat - t0)}s, {count} log lines, last: {last}", file=out, flush=True)
        if v["status"] != "running" and not v["chunk"]:
            break
        if time.time() - t0 > timeout:
            raise BspError(f"build {job_id} still running after {timeout:g}s",
                           hint=f"it keeps running; follow with `boardctrl sdk job {i.id} {job_id}`")
        if not v["chunk"]:
            time.sleep(1.0)
    v["elapsed_s"] = round(time.time() - t0, 1)
    v.pop("chunk", None)
    v["tail"] = tail[-25:]
    if v["status"] != "succeeded":
        raise BspError(f"build {job_id} failed (exit {v['rc']})",
                       hint=f"full log: {i.server.ssh}:{v['log']}  (boardctrl sdk job {i.id} {job_id} --log)",
                       details={"tail": tail[-25:]})
    arts = i.artifacts()
    v["artifacts"] = built_artifacts(i, job_id, out)
    return v, f"build {job_id} succeeded in {v['elapsed_s']}s; artifacts in {i.artifact_dir()}" + (
        f" (kernel-fit: {arts.get('kernel-fit')})" if "kernel-fit" in arts else "")


def built_artifacts(i, job_id: str, out) -> dict[str, Any]:
    """After a build: one line per artifact of the SDK as the build server has it now (sha256 computed there), and
    whether this job wrote it, so a boot's `artifact ...` lines can be matched against it. A server that cannot
    answer leaves the build's success alone."""
    try:
        r = helper(i, "artifacts", timeout=300, files=i.artifacts(), job=job_id)
    except BspError as e:
        print(f"  (artifact checksums unavailable: {e.message})", file=out, flush=True)
        return {}
    job = r.get("job") or {}
    lo, hi = job.get("started"), job.get("ended") or r.get("now")
    res: dict[str, Any] = {}
    for role, a in r.get("artifacts", {}).items():
        by_job = lo is not None and hi is not None and lo - SLACK_S <= a["mtime"] <= hi + SLACK_S
        a = {**a, "built": when(a["mtime"]), "job": job_id if by_job else None}
        res[role] = a
        line = (f"artifact {Path(a['path']).name} sha256 {a['sha256'][:12]} {a['size']:,} B "
                f"built {a['built']}")
        print(f"  {line} job {job_id}" if by_job else f"  {line} (not rewritten by job {job_id})", file=out, flush=True)
    return res


def sdk_job(args) -> tuple[Any, str]:
    i = catalog().get(args.sdk)
    if args.log:
        v = helper(i, "build_poll", id=args.id, offset=0)
        return v, v["chunk"][-20000:]
    if args.follow:
        return follow_build(i, args.id, False, sys.stderr if getattr(args, "json", False) else sys.stdout, 7200)
    v = helper(i, "build_poll", id=args.id, offset=10 ** 12)
    v.pop("chunk", None)
    return v, f"job {v['id']}: {v['status']} rc={v['rc']} log={v['log']}"


def sdk_jobs(args) -> tuple[Any, str]:
    i = catalog().get(args.sdk)
    js = helper(i, "jobs")
    return js, "\n".join(f"{j['id']}  {j['status']:<10} {j['meta'].get('component', '')}" for j in js) or "(no jobs)"


def _token(i, args, book):
    return getattr(args, "lease", None) or naming.get("BOARDCTRL_SDK_LEASE") or book.get(_key(i))


def sdk_exec(args, book) -> tuple[Any, str]:
    i = catalog().get(args.sdk)
    words = list(args.command)
    if words and words[0] == "--":
        words = words[1:]
    cmd = " ".join(words)
    if not cmd.strip():
        raise InvalidRequest("no command given", hint="boardctrl sdk exec <sdk> -- git status")
    cwd = args.cwd if args.cwd is not None else (i.dev_projects[0] if i.dev_projects else ".")
    r = helper(i, "exec", timeout=args.timeout + 30, command=cmd, cwd=cwd, timeout_s=args.timeout,
               token=_token(i, args, book), mutating=not args.read_only)
    if r["rc"] != 0:
        raise _CommandFailed(f"command exited {r['rc']} in {i.server.id}:{r['cwd']}", hint="output in details",
                       details={"tail": r["output"].splitlines()[-40:]})
    return r, r["output"].rstrip("\n")


def sdk_get(args, book) -> tuple[Any, str]:
    import base64

    i = catalog().get(args.sdk)
    r = helper(i, "get", file=args.file)
    data = base64.b64decode(r["b64"])
    if args.output:
        Path(args.output).write_bytes(data)
        return {"file": args.file, "saved": args.output, "size": r["size"]}, f"saved {args.file} -> {args.output} ({r['size']} B)"
    return {"file": args.file, "size": r["size"], "text": data.decode("utf-8", "replace")}, data.decode("utf-8", "replace").rstrip("\n")


def sdk_put(args, book) -> tuple[Any, str]:
    import base64

    i = catalog().get(args.sdk)
    data = Path(args.input).read_bytes() if args.input != "-" else sys.stdin.buffer.read()
    r = helper(i, "put", file=args.file, b64=base64.b64encode(data).decode(), token=_token(i, args, book))
    return r, f"wrote {args.file} ({r['size']} B) on {i.server.id}"


def sdk_plan(args) -> tuple[Any, str]:
    i = catalog().get(args.sdk)
    if args.boot:
        p = i.boot_plan(args.boot, args.variant)
        return p, "\n".join([f"{i.id} boot {args.boot}"] + [
            f"  {n:>2}. {s['do']:<10} " + " ".join(f"{k}={v}" for k, v in s.items() if k not in ("do", "artifact"))
            for n, s in enumerate(p["steps"], 1)])
    cmd = i.build_command(args.component or "kernel", False)
    return {"server": i.server.ssh, "command": cmd}, f"ssh {i.server.ssh}\n  {cmd}"


def _table(rows) -> str:
    w = [max(len(str(r[c])) for r in rows) for c in range(len(rows[0]))]
    return "\n".join("  ".join(str(x).ljust(w[c]) for c, x in enumerate(r)).rstrip() for r in rows)


def add_parser(sub) -> None:
    sp = sub.add_parser("sdk", help="SDK instances on build servers: lease + task branch, build, plans")
    s = sp.add_subparsers(dest="sdk_cmd", metavar="<action>")
    sl = s.add_parser("list", help="SDK targets: SoC, workspace, boot-method status")
    sl.add_argument("--soc", help="only SDKs for this SoC")
    for name, hlp in (("show", "one SDK: components, dev repos, artifact paths"),
                      ("status", "lease, branch and dirty state of the dev repos, recent builds"),
                      ("jobs", "recent build jobs")):
        s.add_parser(name, help=hlp).add_argument("sdk")
    a = s.add_parser("acquire", help="lease the SDK: stash local changes, check out task branch bsp/<task>")
    a.add_argument("sdk")
    a.add_argument("--task", required=True, help="task name -> branch bsp/<task>")
    a.add_argument("--holder", default=naming.get("BOARDCTRL_HOLDER") or os.environ.get("USER") or "anonymous")
    a.add_argument("--ttl", type=int, default=8 * 3600)
    a.add_argument("--branch", help="explicit branch name (default bsp/<task>)")
    a.add_argument("--projects", help="comma list of repos (default: family dev_projects)")
    a.add_argument("--lease")
    r = s.add_parser("release", help="release: park uncommitted work, restore original branch + stash")
    r.add_argument("sdk")
    r.add_argument("--keep", action="store_true", help="stay on the task branch, do not restore")
    r.add_argument("--force", action="store_true")
    r.add_argument("--lease")
    b = s.add_parser("build", help="build a component on the build server (follows the log, exit code = result)")
    b.add_argument("sdk")
    b.add_argument("component")
    b.add_argument("--clean", action="store_true")
    b.add_argument("--no-wait", action="store_true")
    b.add_argument("-v", "--verbose", action="store_true", help="print every log line")
    b.add_argument("--timeout", type=float, default=7200)
    b.add_argument("--lease")
    j = s.add_parser("job", help="state of a build job (--follow, --log)")
    j.add_argument("sdk")
    j.add_argument("id")
    j.add_argument("--follow", action="store_true")
    j.add_argument("--log", action="store_true")
    e = s.add_parser("exec", help="run a shell command in the SDK tree on its build server (remote dev)")
    e.add_argument("sdk")
    e.add_argument("command", nargs="*", help="after --, e.g. -- git diff --stat")
    e.add_argument("--cwd", help="dir relative to the SDK root (default: first dev repo, e.g. linux-6.18)")
    e.add_argument("--timeout", type=int, default=300)
    e.add_argument("--read-only", action="store_true", help="allowed even if someone else holds the lease")
    e.add_argument("--lease")
    gt = s.add_parser("get", help="print (or -o save) a file from the SDK tree")
    gt.add_argument("sdk")
    gt.add_argument("file", help="path relative to the SDK root, e.g. linux-6.18/init/main.c")
    gt.add_argument("-o", "--output")
    pt = s.add_parser("put", help="write a file into the SDK tree (needs your lease)")
    pt.add_argument("sdk")
    pt.add_argument("file", help="path relative to the SDK root")
    pt.add_argument("input", help="local file, or - for stdin")
    pt.add_argument("--lease")
    p = s.add_parser("plan", help="dry run: build command, or boot steps with --boot load|download")
    p.add_argument("sdk")
    p.add_argument("component", nargs="?")
    p.add_argument("--boot", choices=["load", "download"])
    p.add_argument("--variant")
    wh = s.add_parser("where", help="which SDK (and component) a directory is in: the tree's own path, home aliases "
                                    "and repo manifest resolved, for a working tree on a build server or here")
    wh.add_argument("directory", nargs="?", help="a directory (default: the current one)")


def run(args, book):
    c = args.sdk_cmd
    if c == "list":
        return sdk_list(args)
    if c == "show":
        return sdk_show(args)
    if c == "where":
        return sdk_where(args)
    if c == "status":
        return sdk_status(args)
    if c == "acquire":
        return sdk_acquire(args, book)
    if c == "release":
        return sdk_release(args, book)
    if c == "build":
        return sdk_build(args, book, sys.stderr if args.json else sys.stdout)
    if c == "job":
        return sdk_job(args)
    if c == "jobs":
        return sdk_jobs(args)
    if c == "plan":
        return sdk_plan(args)
    if c == "exec":
        return sdk_exec(args, book)
    if c == "get":
        return sdk_get(args, book)
    if c == "put":
        return sdk_put(args, book)
    raise InvalidRequest("missing sdk action", hint="boardctrl sdk --help")
