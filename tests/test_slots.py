"""Slots: every console on a host is a slot; reset lines, download ports and DUTs are attached to it."""
import json
import sys
import types
from datetime import date
from pathlib import Path

import pytest

from core.errors import Conflict, InvalidRequest, NotFound
from core.dut import probe as probe_mod
from core.dut.slots import SlotTable, is_slot_ref

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "tests" / "fixtures" / "site"


def table(tmp_path, consoles, started=None, **cfg):
    started = [] if started is None else started
    return SlotTable(tmp_path / "slots.json", lambda: consoles, lambda alias, dev: started.append((alias, dev)), cfg)


def test_every_console_is_a_slot_and_slots_outlive_their_adapters(tmp_path):
    consoles = [
        # a daemon whose adapter is gone (re-cabled): an offline slot, kept
        {"id": "board1", "kind": "serial-mux", "alias": "board1", "device": None, "usb_port": "usb-1.3:1.0", "busy": True},
        {"id": "ttyUSB0", "kind": "tty", "device": "/dev/ttyUSB0", "usb_port": "2-1.1"},
        {"id": "ttyUSB9", "kind": "tty", "device": "/dev/ttyUSB9", "usb_port": "2-1.9"},
    ]
    started = []
    t = table(tmp_path, consoles, started, exclude=["/dev/ttyUSB9"])
    change = t.refresh()
    assert change["added"] == ["s1", "s2"] and started == [("s2", "/dev/ttyUSB0")]
    views = {s["id"]: s for s in t.all()}
    assert views["s1"]["alias"] == "board1" and not views["s1"]["online"]
    assert views["s2"]["online"] and views["s2"]["alias"] == "s2"
    # The daemon now owns ttyUSB0: the same port is the same slot, nothing new.
    consoles[1] = {"id": "s2", "kind": "serial-mux", "alias": "s2", "device": "/dev/ttyUSB0", "usb_port": "2-1.1", "busy": True}
    assert t.refresh()["added"] == []
    # Slots and their history survive a restart.
    t.note("s2", "added", dut="k3-a", reset="P33", control="gpio-relay", usb="usb:2-1.2")
    t.note("s2", "removed", dut="k3-a")
    again = table(tmp_path, consoles)
    again.refresh()
    assert again.get("s2")["reset"] == "P33" and again.last_dut("s2") == "k3-a"
    assert again.history_pins() == ["P33"]
    # Only an offline slot nobody uses can be forgotten.
    with pytest.raises(InvalidRequest):
        again.forget("s2", lambda alias: None)
    with pytest.raises(Conflict):
        again.forget("s1", lambda alias: "old-board")
    assert again.forget("dev/s1", lambda alias: None)["forgotten"] == "s1"
    with pytest.raises(NotFound):
        again.get("s1")
    assert is_slot_ref("s3") and is_slot_ref("host-1/s3") and not is_slot_ref("k3-a") and not is_slot_ref("a/b/s3")


class FakeGpio:
    """Header pins; pulsing one makes the consoles wired to it print into their serial-mux logs."""

    def __init__(self, logs, wiring, history_modes=()):
        self.logs, self.wiring, self.pulsed = logs, wiring, []
        self.pins = [{"key": f"P{n}", "target": f"P{n}", "label": f"GPIO{n}", "number": n,
                      "channel": {"mode": "relay" if f"P{n}" in history_modes else "gpio"}} for n in (3, 5, 7, 33)]

    def list_pins(self, gpio_only=True):
        return self.pins

    def resolve(self, ref):
        return types.SimpleNamespace(key=ref)

    def get(self, ref):
        return next(p for p in self.pins if p["target"] == ref)

    def pulse(self, target, ms, level, wait, force):
        self.pulsed.append(target)
        for alias in self.wiring.get(target, []):
            text = "ROMB: hello\nROMB: usb2 init\nxx download handler\n" if isinstance(alias, str) else alias[1]
            name = alias if isinstance(alias, str) else alias[0]
            (self.logs[name] / f"{date.today().isoformat()}.log").open("a").write(text)
        noise = self.wiring.get(f"{target}:noise")
        if noise:
            self.wiring.pop(f"{target}:noise")
            for name in noise:
                (self.logs[name] / f"{date.today().isoformat()}.log").open("a").write("U-Boot 2024.01 (Jan 01 2026)\n")
        for name in self.wiring.get(f"{target}:typing", []):
            (self.logs[name] / f"{date.today().isoformat()}.log").open("a").write("~ # lsusb\nBus 001 Device 001\n~ # \n")


def fake_host(tmp_path, monkeypatch, wiring, aliases=("s1", "s2"), **probe_cfg):
    from core.dut.soc import SocFacts

    logs = {a: tmp_path / "logs" / a for a in aliases}
    for d in logs.values():
        d.mkdir(parents=True)
    consoles = [{"id": a, "kind": "serial-mux", "alias": a, "device": f"/dev/{a}", "usb_port": f"port-{a}", "busy": True}
                for a in aliases]
    slots = table(tmp_path, consoles)
    slots.refresh()
    gpio = FakeGpio(logs, wiring, history_modes=probe_cfg.pop("relays", ()))
    added = []
    mod = types.SimpleNamespace(
        probe_cfg={"watch_s": 0, **probe_cfg}, socs=SocFacts([SITE / "socs"]),
        boards={}, slots=slots, serial_log_dir=str(tmp_path / "logs"), fastboot_bin="fastboot",
        hooks=types.SimpleNamespace(run=lambda kind, name, req, timeout=0, log=None: types.SimpleNamespace(data={"devices": []})),
        ctx=types.SimpleNamespace(host_id="lab-9", service=lambda name: gpio), _event=lambda topic, **d: None)
    mod.refresh_slots = lambda: slots.refresh()

    def slot_list():
        return [{**s, "dut": next((d for d, b in mod.boards.items() if b == s["alias"]), None), "console_up": True}
                for s in slots.all()]

    def add(spec, replace):
        mod.boards[spec["id"]] = spec["console"]["alias"]
        added.append((spec["id"], len(gpio.pulsed)))
        slots.note(spec["console"]["alias"], "added", dut=spec["id"], reset=(spec["control"].get("reset") or {}).get("pin"))
        return {"slot": slots.by_alias(spec["console"]["alias"])["id"]}

    mod.slot_list, mod.add = slot_list, add
    monkeypatch.setattr(probe_mod.time, "sleep", lambda s: None)
    return mod, gpio, added, slots


def test_probe_registers_each_board_as_found_and_tries_historic_lines_first(tmp_path, monkeypatch):
    mod, gpio, added, slots = fake_host(tmp_path, monkeypatch, {"P7": ["s1"], "P33": ["s2"]})
    # s2 held a board on P33 before it was removed; s1 never had one.
    slots.note("s2", "added", dut="k3-deb1-32g", reset="P33")
    slots.note("s2", "removed", dut="k3-deb1-32g")
    lines = []
    res = probe_mod.Prober(mod, None, None, identify=False, default_sdks=None, register=True).run(lines.append)
    assert gpio.pulsed[0] == "P33"                       # the line s2 had comes first
    # Each board was registered right after its line was found, not at the end; s2 got its old name back.
    assert added == [("k3-deb1-32g", 1), ("soc-b-s1", 4)]
    assert [r["slot"] for r in res["registered"]] == ["s2", "s1"]
    assert any(l.startswith("registered k3-deb1-32g in slot s2") for l in lines)
    assert slots.get("s1")["reset"] == "P7"


def test_probe_presses_an_ambiguous_line_again_and_says_why_nothing_was_found(tmp_path, monkeypatch):
    # P33 resets the board on s1, but the first time the board on s2 also booted (someone reset it).
    mod, gpio, added, slots = fake_host(tmp_path, monkeypatch, {"P33": ["s1"], "P33:noise": ["s2"]})
    res = probe_mod.Prober(mod, None, None, identify=False, default_sdks=None, register=False).run(lambda l: None)
    assert gpio.pulsed.count("P33") == 2
    assert [p["spec"]["console"]["alias"] for p in res["proposals"]] == ["s1"]
    assert res["reasons"] == ["no reset line made console(s) s2 speak"]
    # --known tries only lines slots had before; there are none yet, so nothing is pressed.
    before = len(gpio.pulsed)
    res = probe_mod.Prober(mod, None, "s2", identify=False, default_sdks=None, known=True).run(lambda l: None)
    assert len(gpio.pulsed) == before and res["proposals"] == []


def test_probe_does_not_take_someone_typing_on_a_console_for_its_reset(tmp_path, monkeypatch):
    # While P5 is pressed someone types in s1's shell; P33 is s1's reset line. A reset nothing sees lands in
    # download mode is left for a person to say how it gets there, never a strategy that cannot run.
    mod, gpio, added, slots = fake_host(tmp_path, monkeypatch, {"P5:typing": ["s1"], "P33": [("s1", "U-Boot 2024.01 (Jan)\n")]},
                                        aliases=("s1",))
    lines = []
    res = probe_mod.Prober(mod, None, None, identify=False, default_sdks=None).run(lines.append)
    [proposal] = res["proposals"]
    assert proposal["spec"]["control"]["reset"]["pin"] == "P33"
    assert proposal["spec"]["control"]["fdl"] == {"strategy": "unset"}
    assert any("P5: console(s) s1 printed, but not a boot" in l for l in lines)


def test_probe_skips_offline_slots_and_probes_only_the_slots_asked_for(tmp_path, monkeypatch):
    mod, gpio, added, slots = fake_host(tmp_path, monkeypatch, {"P5": ["s2"]}, aliases=("s1", "s2", "s3"))
    slots._live["s3"]["online"] = False
    mod.refresh_slots = lambda: None
    lines = []
    res = probe_mod.Prober(mod, None, "lab-9/s2", identify=False, default_sdks=None).run(lines.append)
    assert [p["spec"]["console"]["alias"] for p in res["proposals"]] == ["s2"]
    assert res["unmatched_consoles"] == [] and res["skipped_consoles"] == []
    res = probe_mod.Prober(mod, None, None, identify=False, default_sdks=None).run(lines.append)
    assert res["skipped_consoles"] == ["s3"] and "skipped offline console(s) s3" in res["reasons"]


def test_identify_says_why_it_was_skipped():
    mod = types.SimpleNamespace(socs=types.SimpleNamespace(get=lambda soc: {"identify": {"sequence": []}}))
    lines = []
    assert probe_mod.identify_board(mod, None, True, "k3", None, lines.append) == {}
    assert lines == ["identify skipped: no download-mode USB port seen"]


def test_an_unplugged_adapter_drops_its_empty_slot_and_greys_one_holding_a_board(tmp_path):
    consoles = [{"id": a, "kind": "serial-mux", "alias": a, "device": f"/dev/{a}", "usb_port": f"port-{a}", "busy": True}
                for a in ("s1", "s2")]
    t = table(tmp_path, consoles)
    t.refresh()
    t.note("s1", "added", dut="k3-a", reset="P33")
    t.note("s2", "added", dut="old", reset="P7")
    t.note("s2", "removed", dut="old")
    # Both adapters unplugged: serial-mux keeps s1's daemon waiting for its device; s2's is gone altogether.
    consoles[:] = [{"id": "s1", "kind": "serial-mux", "alias": "s1", "device": None, "usb_port": "port-s1", "busy": True}]
    change = t.refresh(lambda alias: "k3-a" if alias == "s1" else None)
    assert change["gone"] == [{"id": "s2", "alias": "s2"}]
    assert [s["id"] for s in t.all()] == ["s1"] and not t.all()[0]["online"]     # kept, offline: a board is there
    assert "P7" in t.history_pins() and t.name_on("P7") == "old"              # what s2 knew is kept


def test_rebuild_starts_the_slots_over_and_finds_the_boards_by_their_old_reset_lines(tmp_path, monkeypatch):
    # Before: k3-a on s1 (reset P33). Then the host is re-cabled: its console moves to another USB port.
    mod, gpio, added, slots = fake_host(tmp_path, monkeypatch, {"P33": ["s2"]}, aliases=("s1", "s2"))
    slots.note("s1", "added", dut="k3-a", reset="P33")
    consoles = [{"id": "s2", "kind": "serial-mux", "alias": "s2", "device": "/dev/s2", "usb_port": "port-new", "busy": True}]
    slots._list = lambda: consoles
    assert slots.rebuild(lambda slot: False)["dropped"] == [{"id": "s1", "alias": "s1"}, {"id": "s2", "alias": "s2"}]
    slots.refresh()
    assert [s["id"] for s in slots.all()] == ["s1"] and slots.all()[0]["alias"] == "s2"     # renumbered from s1
    res = probe_mod.Prober(mod, None, None, identify=False, default_sdks=None, register=True).run(lambda l: None)
    assert gpio.pulsed[0] == "P33"                                              # its old line first
    assert [r["dut"] for r in res["registered"]] == ["k3-a"]                     # and its old name back


def test_probe_consoles_lists_usb_uarts_only_and_skips_a_leftover_acm_daemon(tmp_path):
    """A CDC device (a J-Link on ttyACM0) is not a board console: the default patterns are ttyUSB* only, and a
    daemon record still pointing at a ttyACM* is not listed (an older host started one before ACM was excluded)."""
    import os
    import subprocess

    hook = Path(__file__).resolve().parents[1] / "hooks" / "probe" / "consoles"
    run = tmp_path / "run"
    run.mkdir()
    now = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    for alias, dev in (("s4", "/dev/ttyUSB3"), ("s5", "/dev/ttyACM0")):
        (run / f"{alias}.json").write_text(json.dumps({"alias": alias, "device": dev, "pid": os.getpid(),
                                                       "boot_id": now, "socket": str(tmp_path / f"{alias}.sock")}))

    def listed(request):
        r = subprocess.run([sys.executable, str(hook)], input=json.dumps(request), capture_output=True, text=True)
        return json.loads(r.stdout.splitlines()[-1])["consoles"] if r.stdout.strip() else []

    consoles = listed({"serial_mux_run": str(run), "patterns": [], "exclude": []})
    assert [c["alias"] for c in consoles] == ["s4", "s5"]          # no patterns: every record, as before
    consoles = listed({"serial_mux_run": str(run)})
    assert [c["alias"] for c in consoles] == ["s4"]                # default: ttyUSB* only
    consoles = listed({"serial_mux_run": str(run), "patterns": ["ttyUSB*", "ttyACM*"]})
    assert [c["alias"] for c in consoles] == ["s4", "s5"]
    consoles = listed({"serial_mux_run": str(run), "patterns": ["ttyUSB*", "ttyACM*"], "exclude": ["/dev/ttyACM*"]})
    assert [c["alias"] for c in consoles] == ["s4"]


def test_a_waiting_daemon_does_not_keep_an_empty_slot(tmp_path):
    consoles = [{"id": "s1", "kind": "serial-mux", "alias": "s1", "device": "/dev/ttyUSB0", "usb_port": "p1", "busy": True}]
    t = table(tmp_path, consoles)
    t.refresh()
    consoles[0]["device"] = None                          # unplugged: the daemon waits, the slot is empty
    assert t.refresh(lambda alias: None)["gone"] == [{"id": "s1", "alias": "s1"}] and t.all() == []


def test_a_dead_daemon_is_started_again(tmp_path):
    """serial-mux keeps a daemon's record after it dies (a reboot): an empty slot gets its console back."""
    consoles = [{"id": "s3", "kind": "serial-mux", "alias": "s3", "device": "/dev/ttyUSB2", "usb_port": "p3", "busy": False}]
    started = []
    t = table(tmp_path, consoles, started)
    change = t.refresh()
    assert started == [("s3", None)] and change["started"] == ["s1"] and t.all()[0]["online"]
    # A live one is left alone.
    consoles[0]["busy"] = True
    started.clear()
    t.refresh()
    assert started == []


def test_a_daemon_record_from_an_earlier_boot_is_not_alive(tmp_path):
    """After a reboot an old record's pid may belong to another process: the record's boot decides, not the pid."""
    import os
    import subprocess

    from providers.smtty.consoles import ConsoleManager

    run = tmp_path / "run"
    run.mkdir()
    live = {"alias": "s3", "device": "/dev/ttyUSB2", "pid": os.getpid(), "socket": str(tmp_path / "s3.sock")}
    (run / "s3.json").write_text(json.dumps({**live, "boot_id": "an-earlier-boot"}))
    probe = Path(__file__).resolve().parents[1] / "hooks" / "probe" / "consoles"
    out = subprocess.run([sys.executable, str(probe)], input=json.dumps({"serial_mux_run": str(run), "patterns": []}),
                         capture_output=True, text=True).stdout.splitlines()[-1]
    assert json.loads(out)["consoles"][0]["busy"] is False
    manager = ConsoleManager.__new__(ConsoleManager)
    manager.run_dir = run
    assert not manager.running("s3")
    # The same record written in this boot is alive.
    now = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    (run / "s3.json").write_text(json.dumps({**live, "boot_id": now}))
    assert manager.running("s3")



def test_a_waiting_serial_mux_daemon_is_not_an_up_console(tmp_path):
    """serial-mux keeps its daemon and socket while waiting for an unplugged USB-UART; its run record says
    `serial_state: waiting`. The console is not usable then (`up()` false), so boards report offline and a pipe
    refuses instead of opening onto nothing."""
    import os
    from providers.smtty.consoles import ConsoleManager

    run = tmp_path / "run"
    run.mkdir()
    errno_sock = tmp_path / "sock"
    errno_sock.mkdir()
    path = errno_sock / "s3.sock"
    path.write_text("")
    now = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    record = {"alias": "s3", "pid": os.getpid(), "boot_id": now, "socket": str(path), "baud": 115200}
    manager = ConsoleManager.__new__(ConsoleManager)
    manager.run_dir = run
    (run / "s3.json").write_text(json.dumps({**record, "device": "/dev/ttyUSB2", "serial_state": "open"}))
    assert manager.up("s3")
    (run / "s3.json").write_text(json.dumps({**record, "device": None, "usb_port": "p", "serial_state": "waiting"}))
    assert not manager.up("s3")


def test_an_unplugged_slot_fails_a_boot_rather_than_waits_out():
    """A board whose adapter went offline (physical cable pulled) is refused before a boot job starts, naming the
    cable and rebuild, not left to time out."""
    from core.errors import HardwareError
    from core.dut.manager import DutManager

    class B:
        console_alias = "s1"
        spec = types.SimpleNamespace(id="b1", console={"alias": "s1"})

    mod = object.__new__(DutManager)
    mod._slot_online = lambda b: False
    with pytest.raises(HardwareError) as e:
        mod._require_slot("b1", B())
    assert "slot's console adapter is not on this host" in e.value.message
    assert "rebuild" in e.value.hint and e.value.details["slot_online"] is False
    mod._slot_online = lambda b: True
    assert mod._require_slot("b1", B()) is None
