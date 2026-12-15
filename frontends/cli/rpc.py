"""A long-lived worker for callers that issue many `boardctrl` commands (boardlab's log reads, status polls):
one process keeps the CLI and its imports loaded, reads one JSON request per stdin line (`{"argv": [...]}` or a
command line string), and writes one JSON answer per stdout line (`{"code": n, "stdout": "...", "stderr": "..."}`
as `boardctrl --json` would print). Environment (`BOARDCTRL_*`, `BSP_*`, `BOARDCTRL_LEASE`) is read per request so a
stateless caller can vary its lease/token/registry between calls; `cwd` may be given per request too.
"""

from __future__ import annotations

import base64
import io
import json
import os
import sys
from typing import Any


def _run(argv: list[str], env: dict[str, str] | None, cwd: str | None) -> dict[str, Any]:
    # Import lazily so the worker imports the CLI once, before reading requests.
    from frontends.cli.main import main

    old_argv = sys.argv
    old_stdout, old_stderr = sys.stdout, sys.stderr
    old_cwd = os.getcwd() if cwd else None
    out, err = io.StringIO(), io.StringIO()
    code = 0
    saved_env: dict[str, str | None] = {}
    try:
        if env:
            for key, value in env.items():
                if value is None:
                    saved_env[key] = os.environ.pop(key, None)
                else:
                    saved_env[key] = os.environ.get(key)
                    os.environ[key] = str(value)
        if cwd:
            os.chdir(cwd)
        sys.argv = ['boardctrl', *argv]
        sys.stdout, sys.stderr = out, err
        try:
            code = int(main(argv) or 0)
        except SystemExit as e:
            code = int(e.code or 0)
        except BaseException as e:  # noqa: BLE001 - answer whatever a command raised, never kill the worker
            print(f'error: {type(e).__name__}: {e}', file=err)
            code = 1
    finally:
        sys.stdout, sys.stderr = old_stdout, old_stderr
        sys.argv = old_argv
        if old_cwd:
            try:
                os.chdir(old_cwd)
            except OSError:
                pass
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return {'code': code, 'stdout': out.getvalue(), 'stderr': err.getvalue()}


def serve(inp=None, out=None) -> int:
    inp = inp or sys.stdin
    out = out or sys.stdout
    for raw in inp:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if isinstance(req, list):
                req = {'argv': req}
            argv = req.get('argv')
            if isinstance(argv, str):
                import shlex
                argv = shlex.split(argv)
            if not isinstance(argv, list):
                raise ValueError('argv must be a list or a string')
            answer = _run([str(a) for a in argv], req.get('env'), req.get('cwd'))
        except Exception as e:  # noqa: BLE001
            answer = {'code': 2, 'stdout': '', 'stderr': f'boardctrl rpc: {e}'}
        if isinstance(req if 'req' in locals() else None, dict) and 'id' in req:
            answer['id'] = req['id']
        out.write(json.dumps(answer, ensure_ascii=False) + '\n')
        out.flush()
    return 0
