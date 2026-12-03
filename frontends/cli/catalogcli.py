"""`boardctrl catalog ...`: the SDK catalog kept by the registry (see registry/catalog.py).

Documents are SDK instances (with their load and flash recipes), families, build servers and
workspaces, addressed as `<id>` (an sdk) or `<kind>/<id>`. `get -o FILE` writes the document with
a first line naming its revision; `put -f FILE` reads that line back as the revision the change is
based on, so editing a copy someone else has meanwhile changed is a conflict, not a lost update.
"""

from __future__ import annotations

from core import naming

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from core.errors import BspError, InvalidRequest
from frontends.cli.remotes import Remote, RemoteError, RemoteStore
from frontends.cli.transport import HttpTransport, Unreachable

HEADER = re.compile(r"^# boardctrl catalog: (\S+) revision (\d+)\b.*\n?")


def registry_url(store: RemoteStore | None = None) -> str | None:
    if naming.get("BOARDCTRL_REGISTRY"):
        return naming.get("BOARDCTRL_REGISTRY") or ""
    try:
        return (store or RemoteStore()).registry_url
    except RemoteError:
        return None


def registry_layer(stale: list[str] | None = None) -> Path | None:
    """The registry's catalog as a local catalog root, fetched when it changed; the last copy when the
    registry cannot be reached; None without a registry.

    When the registry cannot be reached and a copy is used, a line saying so is added to `stale` (if given), and
    printed to stderr otherwise: a command answering from an old catalog must say it did."""
    from core.hostregistry.catalog import layer_rev, materialize

    url = registry_url()
    if not url:
        return None
    tag = f"catalog-{hashlib.sha1(url.encode()).hexdigest()[:10]}"
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / naming.CMD / tag
    try:
        r = HttpTransport(url).request("GET", "/api/v1/catalog/snapshot", timeout=8)
        if (r or {}).get("ok") and r["result"]["rev"] != layer_rev(cache):
            cache.parent.mkdir(parents=True, exist_ok=True)
            materialize(r["result"], cache)
    except Unreachable as e:
        if cache.is_dir():
            # An old catalog is better than none, but a command answering from it must say which copy it read.
            note = (f"registry {url} unreachable ({e.reason}); using this machine's cached catalog copy {tag} "
                    f"(it may not be the newest)")
            if stale is not None:
                stale.append(note)
            else:
                print(note, file=sys.stderr)
    return cache if cache.is_dir() else None


def registry_files(sync: bool = True) -> Path | None:
    """The registry's shared SoC facts and hooks as a local layer (socs/, hooks/), fetched when they changed; the
    last copy when the registry cannot be reached; None without a registry or without a copy."""
    from core.hostregistry.files import layer_digest, materialize as write_files

    url = registry_url()
    if not url:
        return None
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / naming.CMD / \
        f"files-{hashlib.sha1(url.encode()).hexdigest()[:10]}"
    if sync:
        import json
        import urllib.request

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        token = naming.get("BOARDCTRL_REGISTRY_TOKEN") or naming.get("BOARDCTRL_TOKEN")

        def get(path: str) -> bytes:
            req = urllib.request.Request(url.rstrip("/") + path)
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            with opener.open(req, timeout=60) as r:
                return r.read()
        try:
            manifest = json.loads(get("/api/v1/registry/files"))["result"]
            if manifest["digest"] != layer_digest(cache):
                cache.parent.mkdir(parents=True, exist_ok=True)
                write_files(manifest, cache, lambda sha: get(f"/api/v1/registry/blobs/{sha}"))
        except Exception:  # noqa: BLE001 - offline, or a registry without shared files: keep what we have
            pass
    return cache if cache.is_dir() else None


def registry_files_stale(note: list[str]) -> None:
    """Whether the shared SoC facts and hooks are present with the cached catalog, adding a line to `note` when they
    are not: a catalog whose SoC facts or hooks are missing plans a boot against half a picture."""
    url = registry_url()
    if url and registry_files(sync=False) is None:
        note.append(f"the shared SoC facts and hooks of registry {url} are not cached on this machine: "
                    "a recipe that needs them may not find them")


def _author(args) -> str:
    return args.author or naming.get("BOARDCTRL_HOLDER") or os.environ.get("USER") or "anonymous"


def _read(path: str) -> tuple[str, int | None]:
    text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    m = HEADER.match(text)
    return (text[m.end():], int(m.group(2))) if m else (text, None)


def add_parser(sub) -> None:
    c = sub.add_parser("catalog", help="the SDK catalog in the registry: SDKs, flash recipes, build servers (shared, versioned)")
    cs = c.add_subparsers(dest="catalog_cmd", metavar="<action>")
    ls = cs.add_parser("list", help="documents, where each comes from (registry or site), revision, last change")
    ls.add_argument("--kind", choices=["sdk", "family", "server", "workspace"])
    g = cs.add_parser("get", help="one document as YAML (with -o: to a file you can edit and put back)")
    g.add_argument("ref", help="sdk id, or family/<id>, server/<id>, workspace/<id>")
    g.add_argument("-o", "--output")
    for name, hlp in (("put", "write a document (validated with the whole catalog first)"),
                      ("recipe", "replace an SDK's load (RAM boot) or download (flash) recipe")):
        p = cs.add_parser(name, help=hlp)
        if name == "put":
            p.add_argument("ref")
        else:
            p.add_argument("sdk")
            p.add_argument("method", choices=["load", "download"])
        p.add_argument("-f", "--file", required=True, help="the YAML (- for stdin); a recipe is a list of steps or "
                                                            "{status, steps, notes, variants}")
        p.add_argument("--base", type=int, help="the revision you edited (default: from the file's first line)")
        p.add_argument("--force", action="store_true", help="write even if someone changed it meanwhile")
        p.add_argument("--check", action="store_true", help="only validate, write nothing")
        p.add_argument("-m", "--message", default="")
        p.add_argument("--author")
    rm = cs.add_parser("rm", help="delete a document (hides the site's copy too)")
    rm.add_argument("ref")
    rm.add_argument("--base", type=int)
    rm.add_argument("--force", action="store_true")
    rm.add_argument("-m", "--message", default="")
    rm.add_argument("--author")
    h = cs.add_parser("history", help="every revision of a document")
    h.add_argument("ref")
    rb = cs.add_parser("rollback", help="write an earlier revision again (as a new revision)")
    rb.add_argument("ref")
    rb.add_argument("rev", type=int)
    rb.add_argument("-m", "--message", default="")
    rb.add_argument("--author")
    im = cs.add_parser("import", help="take the site's SDK documents the registry does not have into it")
    im.add_argument("--check", action="store_true")
    im.add_argument("--author")
    ex = cs.add_parser("export", help="write the registry's documents as site files (backup), with removed.json")
    ex.add_argument("--dir", required=True)
    cs.add_parser("status", help="the catalog revision, the revision each host has, and site edits it overrides")
    cs.add_parser("sync", help="fetch the registry's catalog, SoC facts and hooks to this machine now")
    cs.add_parser("refresh", help="clear this machine's cached catalog and have every host fetch it again now")


def run(args, store: RemoteStore, token: str | None) -> tuple[Any, str]:
    from frontends.cli.fleet import connect

    url = registry_url(store)
    if not url:
        raise InvalidRequest("no registry configured", hint='set "registry" in the site\'s remotes.json, or BSP_REGISTRY')
    try:
        h = connect(Remote("registry", url, token, source="registry"))
    except Unreachable as u:
        raise RemoteError(f"registry {url} unreachable: {u.reason}", code="unreachable") from None

    def call(tool: str, **kw: Any) -> Any:
        r = h.call(tool, {k: v for k, v in kw.items() if v is not None}, timeout=120)
        if not r.get("ok"):
            from core.errors import Conflict, Forbidden, NotFound

            e = r.get("error") or {}
            cls = {"conflict": Conflict, "not_found": NotFound, "invalid_request": InvalidRequest,
                   "forbidden": Forbidden}.get(e.get("code"), BspError)
            raise cls(e.get("message", "error"), hint=e.get("hint"), details=e.get("details"))
        return r["result"], r.get("text")

    c = args.catalog_cmd
    if c in (None, "list"):
        rows, text = call("catalog_list", kind=getattr(args, "kind", None))
        return rows, text or "(empty catalog)"
    if c == "get":
        doc, _ = call("catalog_get", ref=args.ref)
        body = f"# boardctrl catalog: {doc['ref']} revision {doc['rev']} (from {doc['origin']}; keep this line, put uses it)\n" + doc["text"]
        if args.output:
            Path(args.output).write_text(body, encoding="utf-8")
            return doc, f"wrote {doc['ref']} revision {doc['rev']} ({doc['origin']}) to {args.output}"
        return doc, body
    if c in ("put", "recipe"):
        text, base = _read(args.file)
        base = args.base if args.base is not None else base
        if c == "put":
            res, out = call("catalog_put", ref=args.ref, text=text, base=base, force=args.force, check=args.check,
                            author=_author(args), message=args.message)
        else:
            res, out = call("catalog_recipe", sdk=args.sdk, method=args.method, text=text, base=base, force=args.force,
                            check=args.check, author=_author(args), message=args.message)
        return res, out
    if c == "rm":
        return call("catalog_delete", ref=args.ref, base=args.base, force=args.force, author=_author(args),
                    message=args.message)
    if c == "history":
        return call("catalog_history", ref=args.ref)
    if c == "rollback":
        return call("catalog_rollback", ref=args.ref, rev=args.rev, author=_author(args), message=args.message)
    if c == "import":
        return call("catalog_import", author=_author(args), check=args.check)
    if c == "export":
        from core.hostregistry.catalog import materialize

        snap, _ = call("catalog_snapshot")
        dest = materialize(snap, Path(args.dir).expanduser().resolve())
        return {"dir": str(dest), "rev": snap["rev"], "documents": len(snap["docs"])}, \
            f"wrote catalog revision {snap['rev']} ({len(snap['docs'])} documents) to {dest}"
    if c == "status":
        return call("catalog_status")
    if c == "sync":
        from core.hostregistry.files import layer_digest

        sdk, files = registry_layer(), registry_files()
        from core.hostregistry.catalog import layer_rev

        res = {"rev": layer_rev(sdk) if sdk else None, "sdk": str(sdk) if sdk else None,
               "files": str(files) if files else None, "files_digest": layer_digest(files) if files else None}
        return res, (f"catalog revision {res['rev']} in {sdk}" if sdk else "no SDK catalog from the registry") + "\n" + (
            f"SoC facts and hooks {res['files_digest'][:12]} in {files}" if files else "no shared files from the registry")
    if c == "refresh":
        import shutil

        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / naming.CMD
        cleared = [str(p) for p in cache.glob("catalog-*")]
        for p in cleared:
            shutil.rmtree(p, ignore_errors=True)
        res, text = call("catalog_refresh")
        return {**res, "cleared": cleared}, (f"cleared {len(cleared)} cached catalog(s) here\n" if cleared else "") + (text or "")
    raise InvalidRequest(f"unknown catalog action {c}")
