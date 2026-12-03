"""The CLI tells a host which boards it holds (`X-Boardctrl-Lease`).

A board's own control lines belong to its lease holder, and the host token says nothing about which board: a client
that acquired a board presents that token with the commands that do not take `--lease` themselves — `gpio set`,
`relay on`, `button click` on the board's reset line. A stateless client (`--stateless`, every boardd job) keeps no
book, so it presents `BOARDCTRL_LEASE`.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import uvicorn

from frontends.server.app import create_app
from frontends.server.config import HostConfig

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "tests" / "fixtures" / "site"


def _live(tmp_path):
    import socket

    cfg = HostConfig.load(SITE / "hosts" / "dev-mock.yaml")
    os.environ["BOARDCTRL_STATE_DIR"] = str(tmp_path / "state")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(cfg), host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    return server, t, port


def _cli():
    from frontends.cli.main import main

    return main


def test_the_book_presents_the_boards_this_client_holds(tmp_path, monkeypatch, capsys):
    """A host that remembers tokens keeps them in its book; the next command on the board's line presents them."""
    monkeypatch.setenv("BOARDCTRL_CONFIG", str(tmp_path / "config" / "leases.json"))
    monkeypatch.setenv("BOARDCTRL_STATE_DIR", str(tmp_path / "state"))
    server, t, port = _live(tmp_path)
    url = ["--url", f"http://127.0.0.1:{port}"]
    try:
        main = _cli()
        assert main([*url, "--json", "dut", "acquire", "mock-board", "--holder", "alice"]) == 0
        capsys.readouterr()
        # No `--lease` here: the book has it, and the client presents it.
        assert main([*url, "--json", "button", "click", "mock-board/reset", "--ms", "5"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] and out["result"]["state"] == "released"
        # Once the board is another member's, the book's token no longer opens its line.
        assert main([*url, "--json", "dut", "release", "mock-board"]) == 0
        capsys.readouterr()
        assert main([*url, "--json", "dut", "acquire", "mock-board", "--holder", "bob"]) == 0
        capsys.readouterr()
        # Another client, with a book of its own: bob's token is not alice's, and alice's opens nothing now.
        bob = ["--url", f"http://127.0.0.1:{port}", "--stateless"]
        assert main([*bob, "--json", "button", "click", "mock-board/reset", "--ms", "5"]) == 1
        out = json.loads(capsys.readouterr().out)
        assert not out["ok"] and "bob" in out["error"]["message"]
    finally:
        server.should_exit = True
        t.join(5)
