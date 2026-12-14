#!/usr/bin/env python3
"""boardctrl SDK helper — runs ON the build server (piped over ssh, or locally).

Stdlib only, Python >= 3.6. One JSON request on argv[1], one JSON reply on stdout:
    {"ok": true, "result": ...}  |  {"ok": false, "error": {"code", "message", "hint"}}

State lives inside the SDK tree under .boardctrl/ :
    .boardctrl/lease.json            who holds the SDK, task branch, what was stashed
    .boardctrl/jobs/<id>/{script,log,rc,meta.json}   detached build jobs
    .boardctrl/build.lock            flock: one build per SDK at a time
"""
import json
import os
import shutil
import subprocess
import sys
import time
import uuid

DEFAULT_TTL = 8 * 3600


class Fail(Exception):
    def __init__(self, code, message, hint=None, details=None):
        Exception.__init__(self, message)
        self.err = {"code": code, "message": message}
        if hint:
            self.err["hint"] = hint
        if details is not None:
            self.err["details"] = details


def sh(args, cwd=None, check=True):
    p = subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    out, err = p.communicate()
    if check and p.returncode != 0:
        raise Fail("command_failed", "{} failed in {}: {}".format(" ".join(args), cwd, (err or out).strip()[-400:]))
    return p.returncode, out.strip()


def git(proj, *args, **kw):
    return sh(["git"] + list(args), cwd=proj, **kw)[1]


def state_dir(path):
    d = os.path.join(path, ".boardctrl")
    if not os.path.isdir(d):
        os.makedirs(d)
    return d


def read_lease(path):
    p = os.path.join(path, ".boardctrl", "lease.json")
    if not os.path.exists(p):
        return None
    with open(p) as f:
        lease = json.load(f)
    if lease.get("expires", 0) < time.time():
        lease["expired"] = True
    return lease


def write_lease(path, lease):
    p = os.path.join(state_dir(path), "lease.json")
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(lease, f, indent=2)
    os.rename(tmp, p)


def public(lease):
    if not lease:
        return None
    out = dict(lease)
    out.pop("token", None)
    out["expires_in_s"] = int(lease["expires"] - time.time())
    return out


def proj_state(path, proj):
    p = os.path.join(path, proj)
    if not os.path.isdir(os.path.join(p, ".git")) and not os.path.isfile(os.path.join(p, ".git")):
        raise Fail("not_found", "{} is not a git checkout".format(p))
    branch = git(p, "rev-parse", "--abbrev-ref", "HEAD")
    head = git(p, "rev-parse", "HEAD")
    dirty = [l for l in git(p, "status", "--porcelain", "--untracked-files=no").splitlines() if l.strip()]
    stashes = git(p, "stash", "list", "--format=%H %gs").splitlines()
    return {"project": proj, "branch": branch, "head": head[:12], "head_full": head,
            "dirty": len(dirty), "dirty_files": [l[3:] for l in dirty][:30], "stashes": len(stashes),
            "subject": git(p, "log", "-1", "--format=%s")[:100]}


# ------------------------------------------------------------------ ops --
def op_status(req):
    path = req["path"]
    lease = read_lease(path)
    jobs_dir = os.path.join(path, ".boardctrl", "jobs")
    jobs = sorted(os.listdir(jobs_dir))[-5:] if os.path.isdir(jobs_dir) else []
    return {"path": path, "lease": public(lease) if lease and not lease.get("expired") else None,
            "projects": [proj_state(path, p) for p in req.get("projects", [])],
            "recent_jobs": [job_view(path, j) for j in jobs]}


def _check_holder(lease, token, what):
    if lease and not lease.get("expired") and lease.get("token") != token:
        raise Fail("conflict", "workspace is leased by {} for task '{}' via sdk {} ({}s left)".format(
            lease["holder"], lease.get("task"), lease.get("sdk", "?"), int(lease["expires"] - time.time())),
            hint="every SDK target in this workspace shares the lease: wait, ask {} to release it, "
                 "or use an SDK in another workspace".format(lease["holder"]),
            details={"what": what, "holder": lease["holder"], "task": lease.get("task"), "sdk": lease.get("sdk")})


def _exclude_state_dir(path, proj):
    """Keep .boardctrl/ out of `git status` when the workspace root is itself a repo."""
    p = os.path.join(path, proj)
    if os.path.realpath(p) != os.path.realpath(path):
        return
    info = os.path.join(p, ".git", "info")
    if not os.path.isdir(info):
        return
    ex = os.path.join(info, "exclude")
    lines = open(ex).read().splitlines() if os.path.exists(ex) else []
    if "/.boardctrl/" not in lines:
        with open(ex, "a") as f:
            f.write("/.boardctrl/\n")


def op_acquire(req):
    path, task, holder = req["path"], req["task"], req.get("holder") or "anonymous"
    if not task or any(c in task for c in " ~^:?*[\\"):
        raise Fail("invalid_request", "task name must be a simple branch-safe word, e.g. fix-usb-resume")
    lease = read_lease(path)
    _check_holder(lease, req.get("token"), "acquire")
    branch = req.get("branch") or "boardctrl/{}".format(task)
    renewing = lease and not lease.get("expired") and lease.get("token") == req.get("token")
    if renewing and lease.get("task") != task:
        raise Fail("conflict", "you already hold this SDK for task '{}'".format(lease["task"]),
                   hint="release it first (restores the stashed work) or keep using that task")
    projects = dict(lease["projects"]) if renewing else {}
    for proj in req.get("projects", []):
        p = os.path.join(path, proj)
        _exclude_state_dir(path, proj)
        if proj in projects:
            continue
        st = proj_state(path, proj)
        rec = {"orig_branch": st["branch"], "orig_head": st["head_full"], "stash": None}
        if st["dirty"]:
            git(p, "stash", "push", "-m", "boardctrl:{}:{} (before task)".format(task, holder))
            rec["stash"] = git(p, "rev-parse", "stash@{0}")
        rc, _ = sh(["git", "rev-parse", "--verify", "--quiet", branch], cwd=p, check=False)
        if rc == 0:
            git(p, "checkout", branch)
            rec["resumed_branch"] = True
        else:
            git(p, "checkout", "-b", branch)
        projects[proj] = rec
    new = {"holder": holder, "task": task, "branch": branch, "projects": projects,
           "sdk": (lease.get("sdk") if renewing else None) or req.get("sdk"), "workspace": req.get("workspace"),
           "token": lease["token"] if renewing else uuid.uuid4().hex[:16],
           "acquired": lease["acquired"] if renewing else time.time(),
           "expires": time.time() + int(req.get("ttl") or DEFAULT_TTL)}
    write_lease(path, new)
    out = public(new)
    out["token"] = new["token"]
    out["state"] = [proj_state(path, p) for p in req.get("projects", [])]
    return out


def op_release(req):
    path = req["path"]
    lease = read_lease(path)
    if not lease:
        return {"released": False, "message": "SDK was not leased"}
    if lease.get("token") != req.get("token") and not req.get("force") and not lease.get("expired"):
        raise Fail("forbidden", "SDK is leased by {}; token does not match".format(lease["holder"]),
                   hint="only the holder can release it (or pass force=true as an operator)")
    report = {}
    for proj, rec in lease.get("projects", {}).items():
        p = os.path.join(path, proj)
        r = {"branch": lease["branch"]}
        if req.get("restore", True):
            st = proj_state(path, proj)
            if st["dirty"]:
                git(p, "stash", "push", "-m", "boardctrl:{}:{} (uncommitted work at release)".format(lease["task"], lease["holder"]))
                r["wip_stash"] = git(p, "rev-parse", "stash@{0}")
            orig = rec["orig_branch"] if rec["orig_branch"] != "HEAD" else rec["orig_head"]
            git(p, "checkout", orig)
            if rec.get("stash"):
                hashes = git(p, "stash", "list", "--format=%H").splitlines()
                if rec["stash"] in hashes:
                    git(p, "stash", "pop", "stash@{{{}}}".format(hashes.index(rec["stash"])))
                    r["restored_stash"] = rec["stash"][:12]
                else:
                    r["warning"] = "stash {} no longer exists".format(rec["stash"][:12])
            r["now_on"] = orig if len(orig) < 40 else orig[:12]
        report[proj] = r
    os.remove(os.path.join(path, ".boardctrl", "lease.json"))
    return {"released": True, "holder": lease["holder"], "task": lease["task"], "projects": report,
            "note": "the task branch {} is kept".format(lease["branch"])}


def job_view(path, job_id, offset=0, max_bytes=65536):
    d = os.path.join(path, ".boardctrl", "jobs", job_id)
    if not os.path.isdir(d):
        raise Fail("not_found", "no build job {}".format(job_id))
    meta = {}
    if os.path.exists(os.path.join(d, "meta.json")):
        with open(os.path.join(d, "meta.json")) as f:
            meta = json.load(f)
    rc = None
    if os.path.exists(os.path.join(d, "rc")):
        with open(os.path.join(d, "rc")) as f:
            txt = f.read().strip()
            rc = int(txt) if txt.lstrip("-").isdigit() else -1
    log = os.path.join(d, "log")
    size = os.path.getsize(log) if os.path.exists(log) else 0
    chunk = ""
    if offset < size:
        with open(log, "rb") as f:
            f.seek(offset)
            chunk = f.read(max_bytes).decode("utf-8", "replace")
    return {"id": job_id, "status": "running" if rc is None else ("succeeded" if rc == 0 else "failed"),
            "rc": rc, "size": size, "offset": offset + len(chunk.encode("utf-8")), "chunk": chunk,
            "meta": meta, "log": log}


def op_build_start(req):
    path = req["path"]
    lease = read_lease(path)
    _check_holder(lease, req.get("token"), "build")
    job_id = "{}-{}".format(time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:4])
    d = os.path.join(state_dir(path), "jobs", job_id)
    os.makedirs(d)
    lock = os.path.join(path, ".boardctrl", "build.lock")
    script = os.path.join(d, "script")
    with open(script, "w") as f:
        f.write("#!/bin/bash\n")
        f.write("exec 9>{}\n".format(lock))
        f.write("if ! flock -n 9; then echo 'boardctrl: another build of this SDK is running'; exit 75; fi\n")
        for pre in req.get("path_prepend", []):
            f.write('export PATH="{}:$PATH"\n'.format(os.path.expanduser(pre)))
        for k, v in sorted((req.get("env_vars") or {}).items()):
            f.write('export {}="{}"\n'.format(k, os.path.expanduser(str(v))))
        f.write("set -o pipefail\n")
        f.write("echo \"boardctrl: $(date '+%F %T') start on $(hostname): {}\"\n".format(req["command"].replace('"', '\\"')))
        f.write(req["command"] + "\n")
    meta = {"component": req.get("component"), "command": req["command"], "started": time.time(),
            "holder": (lease or {}).get("holder") if lease and not lease.get("expired") else None}
    with open(os.path.join(d, "meta.json"), "w") as f:
        json.dump(meta, f)
    runner = "bash {s} > {d}/log 2>&1; echo $? > {d}/rc".format(s=script, d=d)
    # tmux keeps the build attachable, so it is tried first — but `new-session` exits 0 on a server it could not
    # reach (a missing socket directory, a sandbox), which would leave a job that says "running" forever. The
    # session has to be there afterwards, or the build is started on its own.
    started = False
    if shutil.which("tmux"):
        sh(["tmux", "new-session", "-d", "-s", "boardctrl-{}".format(job_id), runner])
        started = sh(["tmux", "has-session", "-t", "boardctrl-{}".format(job_id)], check=False)[0] == 0
        if started:
            meta["attach"] = "tmux attach -t boardctrl-{}".format(job_id)
    if not started:
        subprocess.Popen(["setsid", "bash", "-c", runner], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"id": job_id, "log": os.path.join(d, "log"), "attach": meta.get("attach")}


def op_build_poll(req):
    return job_view(req["path"], req["id"], int(req.get("offset", 0)))


def op_jobs(req):
    d = os.path.join(req["path"], ".boardctrl", "jobs")
    ids = sorted(os.listdir(d))[-int(req.get("limit", 10)):] if os.path.isdir(d) else []
    out = []
    for j in ids:
        v = job_view(req["path"], j, offset=10 ** 12)
        v.pop("chunk", None)
        out.append(v)
    return out


def _inside(path, rel):
    full = os.path.realpath(os.path.join(path, rel))
    if not (full == os.path.realpath(path) or full.startswith(os.path.realpath(path) + os.sep)):
        raise Fail("forbidden", "{} is outside the SDK tree".format(rel))
    return full


def op_exec(req):
    """Run a shell command inside the SDK tree (cwd = path/cwd). Needs the lease if one is held."""
    lease = read_lease(req["path"])
    if req.get("mutating", True):
        _check_holder(lease, req.get("token"), "exec")
    cwd = _inside(req["path"], req.get("cwd") or ".")
    # Its own session: a timeout stops the command and everything it started (a make and its compilers), not only
    # the shell, which left the rest running in the tree. The helper runs alone on the build server, so this is
    # core/proc.py's stop in stdlib terms: SIGTERM to the group, then SIGKILL.
    p = subprocess.Popen(["bash", "-c", req["command"]], cwd=cwd, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, universal_newlines=True, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=int(req.get("timeout_s", 300)))
    except subprocess.TimeoutExpired:
        _stop_group(p)
        raise Fail("timeout", "command timed out after {}s".format(req.get("timeout_s", 300)))
    return {"rc": p.returncode, "output": out[-200000:], "cwd": cwd}


def _stop_group(p, grace=3.0):
    """SIGTERM to the process group `p` leads, then SIGKILL to it if `p` is still there after `grace` seconds."""
    import signal
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except OSError:
            pass
        if sig == signal.SIGTERM:
            try:
                p.communicate(timeout=grace)
            except subprocess.TimeoutExpired:
                pass


def op_get(req):
    full = _inside(req["path"], req["file"])
    if not os.path.isfile(full):
        raise Fail("not_found", "{} not found in the SDK tree".format(req["file"]))
    with open(full, "rb") as f:
        data = f.read()
    if len(data) > 4 * 1024 * 1024:
        raise Fail("invalid_request", "file is larger than 4 MiB")
    import base64
    return {"file": req["file"], "size": len(data), "b64": base64.b64encode(data).decode()}


def op_put(req):
    _check_holder(read_lease(req["path"]), req.get("token"), "put")
    full = _inside(req["path"], req["file"])
    import base64
    data = base64.b64decode(req["b64"])
    tmp = full + ".boardctrltmp"
    with open(tmp, "wb") as f:
        f.write(data)
    if os.path.exists(full):
        os.chmod(tmp, os.stat(full).st_mode)
    os.rename(tmp, full)
    return {"file": req["file"], "size": len(data)}


def _sha256(path):
    """The file's sha256, by `sha256sum` when the server has it (fast on large files), else in chunks here."""
    if shutil.which("sha256sum"):
        rc, out = sh(["sha256sum", path], check=False)
        if rc == 0 and out:
            return out.split()[0]
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def op_artifacts(req):
    """The SDK's build products as they are now: role -> {path, sha256, size, mtime} for each file that exists (a
    glob takes its newest match), and with `job` that build job's start and end on this server's clock."""
    import glob as globmod
    out = {}
    for role, pattern in sorted((req.get("files") or {}).items()):
        if any(c in pattern for c in "*?["):
            found = sorted(globmod.glob(pattern), key=lambda f: os.stat(f).st_mtime)
            path = found[-1] if found else None
        else:
            path = pattern
        if not path or not os.path.isfile(path):
            continue
        st = os.stat(path)
        out[role] = {"path": path, "sha256": _sha256(path), "size": st.st_size, "mtime": int(st.st_mtime)}
    job = None
    if req.get("job"):
        d = os.path.join(req["path"], ".boardctrl", "jobs", req["job"])
        if os.path.isdir(d):
            rc = os.path.join(d, "rc")
            script = os.path.join(d, "script")
            job = {"id": req["job"], "started": int(os.stat(script).st_mtime) if os.path.exists(script) else None,
                   "ended": int(os.stat(rc).st_mtime) if os.path.exists(rc) else None}
    return {"artifacts": out, "job": job, "now": int(time.time())}


def _layout_dir(path, comp, given):
    """Where a component's checkout is in the tree: the catalog's dir when it is there, otherwise a directory at the
    root named like the component (`uboot-2022.10` for `uboot`, `linux-6.18` for `kernel`) as the build server has
    it; a build.pre directory that does not exist is tried the same way (`linux-6.18/rootfs` -> `linux-6.18`)."""
    if os.path.isdir(os.path.join(path, given)):
        return given
    try:
        names = sorted(os.listdir(path))
    except OSError:
        return given
    stems = [comp] + (["linux"] if comp.startswith("kernel") else [])
    for stem in stems:
        like = [n for n in names
                if os.path.isdir(os.path.join(path, n)) and (n == stem or n.startswith(stem + "-") or n.startswith(stem + "."))]
        if like:
            return like[0]
    # A repo tree says where its projects are (`.repo/project.list`, one directory per line): `tianocore/edk2` is the
    # `edk2` component, `uboot-2022.10` its U-Boot.
    manifest = os.path.join(path, ".repo", "project.list")
    if os.path.isfile(manifest):
        try:
            with open(manifest, encoding="utf-8", errors="replace") as f:
                projects = [line.strip().strip("/") for line in f if line.strip()]
        except OSError:
            projects = []
        for proj in projects:
            base = proj.rsplit("/", 1)[-1]
            if any(base == stem or base.startswith(stem + "-") or base.startswith(stem + ".") for stem in stems):
                if os.path.isdir(os.path.join(path, proj)):
                    return proj
    # A subdirectory the catalog names inside a checkout (`linux-6.18/rootfs-cpio`): its top directory when present.
    head = given.split("/", 1)[0]
    if head and head != "." and os.path.isdir(os.path.join(path, head)):
        return head
    return given


def op_layout(req):
    """Which component directories exist in the SDK tree on this server and the branch each git checkout is on:
    `components` maps component -> dir from the catalog, corrected to a directory the tree actually has when the
    catalog's guess is named differently there; a missing dir, or a dir that is not a git checkout, is said as it is
    rather than guessed."""
    components = {}
    for comp, info in sorted((req.get("components") or {}).items()):
        d = _layout_dir(req["path"], comp, info.get("dir") or ".")
        full = os.path.join(req["path"], d)
        entry = {"dir": d, "exists": os.path.isdir(full), "repo": info.get("repo")}
        if entry["exists"]:
            try:
                if os.path.exists(os.path.join(full, ".git")):
                    entry["branch"] = git(full, "rev-parse", "--abbrev-ref", "HEAD")
                    entry["head"] = git(full, "rev-parse", "--short", "HEAD")
                else:
                    entry["branch"] = None
            except Exception as e:  # noqa: BLE001
                entry["error"] = str(e)
        components[comp] = entry
    return {"components": components, "path": req["path"]}


OPS = {"exec": op_exec, "get": op_get, "put": op_put, "status": op_status, "acquire": op_acquire, "release": op_release,
       "build_start": op_build_start, "build_poll": op_build_poll, "jobs": op_jobs,
       "artifacts": op_artifacts, "layout": op_layout}


def main():
    try:
        req = json.loads(sys.argv[1])
        op = OPS.get(req.get("op"))
        if not op:
            raise Fail("invalid_request", "unknown op {}".format(req.get("op")))
        if not os.path.isdir(req.get("path", "")):
            raise Fail("not_found", "SDK path {} does not exist on {}".format(req.get("path"), os.uname()[1]))
        print(json.dumps({"ok": True, "result": op(req)}))
    except Fail as e:
        print(json.dumps({"ok": False, "error": e.err}))
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": {"code": "internal_error", "message": repr(e)}}))


if __name__ == "__main__":
    main()
