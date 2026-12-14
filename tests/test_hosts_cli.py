"""`bsp hosts`: each reachable host with its modules, DUTs and artifact cache, and the ones it could not reach."""
from types import SimpleNamespace

from frontends.cli import dutcli


def test_hosts_report_their_cache():
    cache = {"path": "/var/cache/x", "used": 10, "entries": 2, "held": 0, "max_bytes": 100, "ttl_s": 60, "min_free_bytes": 5, "free": 1000}
    hosts = [
        SimpleNamespace(id="h1", transport=SimpleNamespace(label="http"), status={"modules": {"dut": {"duts": ["a"], "cache": cache}}}),
        SimpleNamespace(id="h2", transport=SimpleNamespace(label="ssh"), status={"modules": {"dut": {"duts": []}}}),
    ]
    fleet = SimpleNamespace(hosts=lambda: hosts, errors={"h3": "connection refused"}, mode="remote")
    out, text = dutcli.hosts(fleet, None)
    assert out == [
        {"host": "h1", "via": "http", "modules": ["dut"], "duts": ["a"], "cache": cache},
        {"host": "h2", "via": "ssh", "modules": ["dut"], "duts": [], "cache": None},
        {"host": "h3", "error": "connection refused"},
    ]
    assert "UNREACHABLE" in text


def test_a_plain_sdk_boot_does_not_send_dry_run_to_the_host(monkeypatch):
    """An ordinary `dut boot --sdk` omits `dry_run`, because a host on an older boardctrl tree refuses a parameter its
    command spec does not list; `--dry-run` is sent only when asked for."""
    class Host:
        id = "h1"

        def __init__(self):
            self.calls = []

        def call(self, cmd, args=None, timeout=None):
            self.calls.append((cmd, dict(args or {})))
            if cmd == "dut_boot":
                if args.get("dry_run"):
                    return {"ok": True, "result": {"dry_run": True, "dut": "b1", "sdk": "x", "method": "load", "steps": []}}
                return {"ok": True, "result": {"job": "j1"}}
            return {"ok": True, "result": {}}

    host = Host()
    monkeypatch.setattr(dutcli, "_resolve", lambda fleet, ref, c: (host, "b1", None))
    book = SimpleNamespace(get=lambda key: None)

    def args(dry_run):
        return SimpleNamespace(dut="b1", dut_cmd="boot", sdk="x", files=None, method="load", variant=None, brk=None,
                               boot_args=None, dry_run=dry_run, no_wait=True, timeout=10, lease=None, json=False)

    dutcli.dut_cmd(None, args(False), book)
    boot = [a for c, a in host.calls if c == "dut_boot"][-1]
    assert "dry_run" not in boot and boot["dut"] == "b1" and boot["sdk"] == "x"

    host.calls.clear()
    out, text = dutcli.dut_cmd(None, args(True), book)
    boot = [a for c, a in host.calls if c == "dut_boot"][-1]
    assert boot["dry_run"] is True
    assert out["dry_run"] is True and "dry run, nothing ran" in text
