import json
import re
import sys
import types
import os
import stat
import subprocess
from pathlib import Path

import time
import pytest

from core.errors import Conflict, Forbidden, HardwareError, HardwareTimeout, InvalidRequest, NotFound
from core.hooks import HookRunner
from core.dut.boot import BootRunner
from core.dut.manager import DutManager
from core.dut.records import DutRegistry
from core.dut.leases import LeaseManager
from core.sdk.catalog import SdkCatalog

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "tests" / "fixtures" / "site"
SPEC = {"id": "b1", "board": "board-x", "soc": "soc-b", "console": {"alias": "board1"},
        "fastboot": {"usb": "usb:2-1.2"}, "control": {"backend": "gpio-relay", "reset": {"pin": "P33"},
                                                     "fdl": {"strategy": "strapped"}}, "sdks": ["upstream-a"]}


def test_leases(tmp_path):
    lm = LeaseManager(tmp_path / "l.json")
    a = lm.acquire("b1", "alice", 600, "test")
    with pytest.raises(Conflict) as e:
        lm.acquire("b1", "bob", 600)
    assert "alice" in e.value.message and "another" in e.value.hint
    assert lm.acquire("b1", "alice", 900, token=a["token"])["token"] == a["token"]   # renew
    with pytest.raises(Forbidden):
        lm.check("b1", "wrong")
    lm.check("b1", a["token"])
    assert LeaseManager(tmp_path / "l.json").view("b1")["holder"] == "alice"           # persisted
    with pytest.raises(Forbidden):
        lm.release("b1", "wrong")
    assert lm.release("b1", a["token"])["released"]
    with pytest.raises(Forbidden) as e:
        lm.check("b1", None)
    assert "acquire" in e.value.hint


def test_a_release_event_carries_the_holder_who_let_go(tmp_path):
    """boardd renews its own lease every minute, so a host that reads `released` as news needs to know whose it was:
    boardd's own (`boardlab:...`) is the renewal cycle, a person's is the board going free."""
    events = []
    lm = types.SimpleNamespace(acquire=lambda *a, **k: {"token": "t", "holder": "user:bob", "purpose": "p", "expires_in_s": 600},
                               release=lambda *a, **k: {"released": True, "holder": "user:bob"})
    mod = types.SimpleNamespace(leases=lm, board=lambda dut: dut, sessions=types.SimpleNamespace(reap=lambda dut: []),
                                ctx=types.SimpleNamespace(host_id="lab-1"), _event=lambda topic, **d: events.append((topic, d)))
    DutManager.acquire(mod, "b1", "user:bob", 600, "p", None)
    DutManager.release(mod, "b1", "t", False)
    assert events[0] == ("leased", {"dut": "b1", "holder": "user:bob", "purpose": "p"})
    assert events[1] == ("released", {"dut": "b1", "forced": False, "holder": "user:bob", "sessions": None})


def test_registry_add_conflicts_and_persists(tmp_path):
    reg = DutRegistry("hostA", None, tmp_path / "duts.json")
    reg.add(SPEC)
    with pytest.raises(Conflict):
        reg.add({**SPEC, "id": "b2"})                       # same usb/console
    reg.add({**SPEC, "id": "b2", "fastboot": {"usb": "usb:3-1"}, "console": {"alias": "board2"}})
    again = DutRegistry("hostA", None, tmp_path / "duts.json")
    assert sorted(again.all()) == ["b1", "b2"] and again.all()["b1"].host == "hostA"
    again.remove("b1")
    with pytest.raises(InvalidRequest):
        again.add({"id": "x"})


# ------------------------------------------------------------ boot runner --
class FakeFastboot:
    usb, binary = "usb:2-1.2", "fastboot"

    def __init__(self, console):
        self.console, self.product, self.calls = console, "DFU download", []

    def state(self):
        return {"product": self.product, "usb": self.usb} if self.product else None

    def cmd(self, *args, timeout=0):
        self.calls.append(args)
        if args[0] == "continue":                           # board moves to the next stage
            nxt = {"DFU download": ("Android Fastboot", "U-Boot SPL 2022.10\n"),
                   "Android Fastboot": ("Android Fastboot", "U-Boot 2022.10 (Oct 29 2026)\n")}
            if self.staged == "kernel":
                self.product = None
                self.console.emit("Run /init as init process\n~ # ")
            else:
                self.product, banner = nxt[self.product]
                self.console.emit(banner)
        if args[0] == "stage":
            self.staged = "kernel" if args[1].endswith("Image.itb") else "fw"
        return "OKAY"


class FakeConsole:
    alias = "board1"

    def __init__(self, tmp):
        self.path = tmp / "console.log"
        self.path.write_text("")
        self.sent = []

    def emit(self, text):
        with open(self.path, "a") as f:
            f.write(text)

    def mark(self):
        return self.path, self.path.stat().st_size

    def read_since(self, mark):
        return self.path.read_text()[mark[1]:]

    def tail(self, n=10, grep=None):
        return self.path.read_text().splitlines()[-n:]

    def wait(self, pattern, fail=None, timeout=60, mark=None, stall=None, nudge=None):
        import re

        text = self.read_since(mark)
        if fail and re.search(fail, text):
            raise HardwareError("console reported failure")
        if pattern and not re.search(pattern, text):
            raise HardwareError(f"/{pattern}/ not seen: {text!r}")
        return text

    def send(self, text, pattern=None, fail=None, timeout=60, mark=None, stall=None, nudge=None):
        self.sent.append(text)
        self.emit(f"{text}\n")
        if pattern:
            self.emit("READY\n")
        return {"sent": text, "output": "READY" if pattern else ""}


class FakeControl:
    def __init__(self, console):
        self.console, self.resets = console, 0

    def enter_fdl(self, log, ready=None):
        self.resets += 1
        self.console.emit("ROM: usb download handler\n")


class FakeStore:
    def pull(self, ssh, files, log, jobs=None):
        return {r: {"path": p, "remote": p, "sha256": "x", "size": 1, "age_s": 0} for r, p in files.items()}


def test_boot_runner_executes_load_recipe(tmp_path):
    sdk = SdkCatalog(SITE / "sdk").get("bsp-a")
    con = FakeConsole(tmp_path)
    fb = FakeFastboot(con)
    ctl = FakeControl(con)
    lines = []
    res = BootRunner("b1", ctl, fb, con, FakeStore()).run(sdk, "load", None, lines.append)
    assert ctl.resets == 1 and res["sdk"] == "bsp-a"
    staged = [c[1].rsplit("/", 1)[-1] for c in fb.calls if c[0] == "stage"]
    assert staged == ["FSBL.bin", "u-boot-opensbi.itb", "Image.itb"]
    assert any("~ # " in l or "step 10/10" in l for l in lines)


def test_boot_runner_uboot_only_variant(tmp_path):
    sdk = SdkCatalog(SITE / "sdk").get("bsp-a")
    con = FakeConsole(tmp_path)
    fb = FakeFastboot(con)
    BootRunner("b1", FakeControl(con), fb, con, FakeStore()).run(sdk, "load", "uboot-only", lambda m: None)
    assert [c[1].rsplit("/", 1)[-1] for c in fb.calls if c[0] == "stage"] == ["FSBL.bin", "u-boot-opensbi.itb"]


def test_boot_runner_send_step_types_one_line_and_waits(tmp_path):
    con = FakeConsole(tmp_path)
    lines = []
    BootRunner("b1", FakeControl(con), FakeFastboot(con), con, FakeStore()).run_steps(
        [{"do": "send", "text": "reboot", "serial": "READY", "timeout": 5}], lines.append)
    assert con.sent == ["reboot"]
    assert any("sent 'reboot'" in line and "/READY/ seen" in line for line in lines)


def test_a_run_scoped_boot_args_overrides_the_recipe_hook_args(tmp_path):
    """`--boot-args` changes the kernel command line for one boot: it reaches the hook as args.boot_args, over the
    recipe's own, and the recipe default stands when no override is given."""
    con = FakeConsole(tmp_path)
    seen: list[dict] = []

    class Hooks:
        def run(self, kind, name, req, timeout=0, log=None, progress=None):
            seen.append(dict(req["args"]))
            import types
            return types.SimpleNamespace(data={})

    steps = [{"do": "hook", "kind": "boot", "name": "example", "args": {"boot_args": "console=ttyS0 quiet", "port": 1}}]
    runner = BootRunner("b1", FakeControl(con), FakeFastboot(con), con, FakeStore(), hooks=Hooks())
    runner.run_steps(steps, lambda m: None)
    assert seen[-1]["boot_args"] == "console=ttyS0 quiet" and seen[-1]["port"] == 1   # the recipe's own
    runner.boot_args = "maxcpus=1 dyndbg=+p"
    runner.run_steps(steps, lambda m: None)
    assert seen[-1]["boot_args"] == "maxcpus=1 dyndbg=+p" and seen[-1]["port"] == 1   # overridden, the rest kept


# ------------------------------- a person presses the download button once too often --
class SlippingFastboot(FakeFastboot):
    """A board whose download button is pressed again mid-load: after `slips` continues it is back in its boot
    ROM, and the load that was under way is gone. `leave` makes it leave the bus and come back (a re-enumeration),
    for a console that could not say. `on_stage` slips on the stage command instead of the continue, so the
    banner lands between two steps and no step's own wait ever sees it."""

    def __init__(self, console, slips=1, leave=False, on_stage=False):
        super().__init__(console)
        self.slips, self.leave, self.on_stage, self.continued = slips, leave, on_stage, 0
        self.gone = False

    def state(self):
        if self.gone:
            self.gone = False
            return None
        return super().state()

    def slip(self, args):
        self.continued += 1
        self.product, self.gone = "DFU download", self.leave
        self.console.emit("U-Boot SPL 2022.10\nROM: usb download handler\n")
        self.calls.append(args)
        return "OKAY"

    def cmd(self, *args, timeout=0):
        if self.on_stage and args[0] == "stage" and self.continued < self.slips:
            return self.slip(args)
        if args[0] == "continue" and self.continued < self.slips:
            return self.slip(args)
        return super().cmd(*args, timeout=timeout)


class HumanControl(FakeControl):
    needs_human = True

    def human_timeout(self):
        return 5.0

    def enter_fdl(self, log, ready=None):
        super().enter_fdl(log, ready)
        if ready is not None:
            ready()


def _slipping_runner(tmp_path, control, slips=1, leave=False, download_mode=None, on_stage=False):
    sdk = SdkCatalog(SITE / "sdk").get("bsp-a")
    con = FakeConsole(tmp_path)
    fb = SlippingFastboot(con, slips=slips, leave=leave, on_stage=on_stage)
    lines = []
    runner = BootRunner("b1", control(con), fb, con, FakeStore(),
                        download_mode=download_mode or {"console": "ROM: usb download handler",
                                                        "fastboot": "DFU download"})
    runner.run(sdk, "load", None, lines.append)
    return con, fb, lines


def test_a_second_press_of_the_download_button_is_recovered_from(tmp_path):
    """The person pressed FDL, the load began, they pressed it again: the load starts over from its first stage
    and finishes, without asking anyone a second time."""
    con, fb, lines = _slipping_runner(tmp_path, HumanControl)
    staged = [c[1].rsplit("/", 1)[-1] for c in fb.calls if c[0] == "stage"]
    assert staged == ["FSBL.bin", "FSBL.bin", "u-boot-opensbi.itb", "Image.itb"]
    assert any("starts over from step 2" in line for line in lines)
    assert any("replaying (attempt 2 of 3)" in line for line in lines)


def test_the_recovery_is_seen_on_the_usb_port_when_the_console_cannot_say(tmp_path):
    con, fb, lines = _slipping_runner(tmp_path, HumanControl, leave=True,
                                      download_mode={"fastboot": "DFU download"})
    staged = [c[1].rsplit("/", 1)[-1] for c in fb.calls if c[0] == "stage"]
    assert staged == ["FSBL.bin", "FSBL.bin", "u-boot-opensbi.itb", "Image.itb"]
    assert any("download device is back" in line for line in lines)


def test_a_press_between_steps_is_caught_before_the_next_file_is_staged(tmp_path):
    """The banner lands while no step is waiting (the next stage command is already under way): it is still a
    restart, and the next file is not staged onto a load that is gone."""
    con, fb, lines = _slipping_runner(tmp_path, HumanControl, on_stage=True)
    staged = [c[1].rsplit("/", 1)[-1] for c in fb.calls if c[0] == "stage"]
    assert staged == ["FSBL.bin", "FSBL.bin", "u-boot-opensbi.itb", "Image.itb"]
    assert any("starts over from step 2" in line for line in lines)


def test_a_load_that_works_is_never_replayed(tmp_path):
    con, fb, lines = _slipping_runner(tmp_path, HumanControl, slips=0)
    staged = [c[1].rsplit("/", 1)[-1] for c in fb.calls if c[0] == "stage"]
    assert staged == ["FSBL.bin", "u-boot-opensbi.itb", "Image.itb"]
    assert not any("starts over" in line or "replay" in line for line in lines)


def test_a_relay_board_is_not_replayed_it_has_nobody_to_blame(tmp_path):
    """Only a person's hand slips: on a relay the same board state is a defect to report, not to paper over."""
    con = FakeConsole(tmp_path)
    fb = SlippingFastboot(con)
    control = FakeControl(con)
    control.enter_fdl = lambda log, ready=None: control.console.emit("ROM: usb download handler\n")
    lines = []
    runner = BootRunner("b1", control, fb, con, FakeStore(),
                        download_mode={"console": "ROM: usb download handler", "fastboot": "DFU download"})
    steps = [{"do": "enter-fdl"}, {"do": "stage", "artifact": "fsbl"}, {"do": "continue"},
             {"do": "wait", "fastboot": "Fastboot", "timeout": 5}]
    with pytest.raises(HardwareTimeout):
        runner.run_steps(steps, lines.append, arts={"fsbl": {"path": "/tmp/FSBL.bin", "size": 1}})
    assert not any("starts over" in line for line in lines)


def test_a_flash_recipe_is_not_started_over_nothing_is_written_twice(tmp_path):
    """Replaying a RAM load is safe: the board is in its boot ROM and nothing was written. A `download` recipe
    writes the board, so the same recovery there would repeat its writes without its author asking: it is left as
    the failure it is (running it again is the person's, or a script's, call)."""
    import types

    sdk = types.SimpleNamespace(id="pkg-dl", server=types.SimpleNamespace(ssh="u@h"),
                                artifacts=lambda: {"fsbl": "/out/FSBL.bin"},
                                boot_plan=lambda method, variant, brk=None: {"steps": [
                                    {"do": "enter-fdl"}, {"do": "stage", "artifact": "fsbl"},
                                    {"do": "continue"}, {"do": "wait", "fastboot": "Fastboot", "timeout": 1}]})
    con = FakeConsole(tmp_path)
    fb = SlippingFastboot(con)
    lines = []
    runner = BootRunner("b1", HumanControl(con), fb, con, FakeStore(),
                        download_mode={"console": "ROM: usb download handler", "fastboot": "DFU download"})
    with pytest.raises(HardwareTimeout):
        runner.run(sdk, "download", None, lines.append)
    assert [c[1] for c in fb.calls if c[0] == "stage"] == ["/out/FSBL.bin"]
    assert not any("starts over" in line or "replay" in line for line in lines)


def test_a_board_that_keeps_falling_back_gives_up_and_says_why(tmp_path):
    with pytest.raises(HardwareError) as e:
        _slipping_runner(tmp_path, HumanControl, slips=99)
    assert "went back to its boot ROM 3 times" in e.value.message
    assert "download button" in e.value.hint


class FileFastboot(FakeFastboot):
    """For a file boot: the board comes back after the first file and is slipped once on the way."""

    def __init__(self, console, slips=1):
        super().__init__(console)
        self.slips, self.continued, self.product = slips, 0, "DFU download"

    def cmd(self, *args, timeout=0):
        self.calls.append(args)
        if args[0] == "continue":
            self.continued += 1
            if self.continued <= self.slips:
                self.product = "DFU download"
                self.console.emit("ROM: usb download handler\n")
            else:
                self.product = "Android Fastboot"
                self.console.emit("U-Boot SPL 2022.10\n")
        return "OKAY"


def test_a_file_boot_starts_over_after_a_second_press_of_the_download_button(tmp_path):
    con = FakeConsole(tmp_path)
    fb = FileFastboot(con)
    lines = []
    runner = BootRunner("b1", HumanControl(con), fb, con, FakeStore(),
                        download_mode={"console": "ROM: usb download handler", "fastboot": "DFU download"})
    files = [{"name": f"f{i}.bin", "path": f"/tmp/f{i}.bin", "sha256": "x", "size": 1} for i in (1, 2)]
    res = runner.run_files(files, lines.append, first_wait=0, later_wait=0, port_timeout=0.2, poll=0.02)
    assert res["restarts"] == 1
    assert [c[1] for c in fb.calls if c[0] == "stage"] == ["/tmp/f1.bin", "/tmp/f1.bin", "/tmp/f2.bin"]
    assert any("starts over from file 1" in line for line in lines)


# ------------------------------------------------- a fastboot link that switches to USB 3 --
class MovingFastboot(FakeFastboot):
    """A board that re-enumerates on another port while it loads: `oem speed:super-speed` at the SPL stage stores
    the request, and U-Boot's fastboot (the next `Android Fastboot` after the u-boot file is staged) comes up on the
    USB 3 half of the same connector — the same port numbers, a new bus number."""

    def __init__(self, console, path="usb:1-1.2", peer="usb:2-1.2"):
        super().__init__(console)
        self.usb, self.peer, self.requested, self.uboot_up = path, peer, False, False

    def _moved(self):
        return self.requested and not self.uboot_up and self.product == "Android Fastboot"

    def state(self):
        if self._moved():
            self.uboot_up = True                      # read once: this is where the move becomes visible
            self.usb = self.peer
        return super().state()

    def cmd(self, *args, timeout=0):
        out = super().cmd(*args, timeout=timeout)
        if args[0] == "oem" and any("super-speed" in str(a) for a in args[1:]) and not self.uboot_up:
            self.requested = True                     # only the SPL's fastboot stores the request
        return out


def _speed_recipe(oem_at_spl):
    return [{"do": "enter-fdl"},
            {"do": "stage", "artifact": "fsbl"}, {"do": "continue"},
            {"do": "wait", "serial": "SPL", "fastboot": "Fastboot", "timeout": 5},
            *([{"do": "oem", "cmd": "speed:super-speed"}] if oem_at_spl else []),
            {"do": "stage", "artifact": "uboot-sbi"}, {"do": "continue"},
            {"do": "wait", "serial": "U-Boot 20", "fastboot": "Fastboot", "timeout": 5},
            *([] if oem_at_spl else [{"do": "oem", "cmd": "speed:super-speed"}]),
            {"do": "stage", "artifact": "kernel-fit"}, {"do": "continue"},
            {"do": "wait", "serial": "# $", "timeout": 5}]


ARTS = {"fsbl": {"path": "/tmp/FSBL.bin", "size": 1}, "uboot-sbi": {"path": "/tmp/u-boot-opensbi.itb", "size": 1},
        "kernel-fit": {"path": "/tmp/Image.itb", "size": 1}}


class NoSuchOem(FakeFastboot):
    """A U-Boot whose fastboot has no such oem verb: it answers FAILED, as fastboot's CLI reports it."""

    def cmd(self, *args, timeout=0):
        if args[0] == "oem":
            self.calls.append(args)
            raise HardwareError("fastboot oem speed:super-speed failed: FAILED (remote: 'unrecognized command')")
        return super().cmd(*args, timeout=timeout)


def test_an_oem_a_board_does_not_know_is_a_failed_boot_unless_the_step_says_optional(tmp_path):
    """A recipe that asks for something the board cannot do must stop there (the next stage would go to a board
    that was never told). A step marked `optional` (`skip_fail` in a vendor's own yaml) says it is a preference."""
    con = FakeConsole(tmp_path)
    lines = []
    runner = BootRunner("b1", FakeControl(con), NoSuchOem(con), con, FakeStore())
    with pytest.raises(HardwareError):
        runner.run_steps([{"do": "oem", "cmd": "speed:super-speed"}], lines.append)
    assert any(c[0] == "oem" for c in runner.fb.calls)
    runner.run_steps([{"do": "oem", "cmd": "speed:super-speed", "optional": True}], lines.append)
    assert any("not taken by this board (optional)" in line for line in lines)


def test_wait_fastboot_names_the_path_it_began_on(tmp_path):
    """A board that never appears says the path it was looked for on."""
    con = FakeConsole(tmp_path)
    fb = FakeFastboot(con)
    fb.usb = "usb:9-9.9"
    with pytest.raises(HardwareTimeout) as e:
        BootRunner("b1", FakeControl(con), fb, con, FakeStore()).wait_fastboot("Fastboot", 0.3, lambda m: None)
    assert "did not appear on usb:9-9.9" in e.value.message


def test_run_steps_logs_the_exact_fastboot_command_it_issues(tmp_path):
    """Feedback #107/#109: a boot's log names the fastboot verb and the port it runs on, not only the step number."""
    con = FakeConsole(tmp_path)
    fb = FakeFastboot(con)
    lines = []
    BootRunner("b1", FakeControl(con), fb, con, FakeStore()).run_steps(_speed_recipe(True), lines.append, arts=ARTS)
    joined = "\n".join(lines)
    assert "fastboot -s usb:2-1.2 stage /tmp/FSBL.bin" in joined
    assert "fastboot -s usb:2-1.2 continue" in joined
    assert "fastboot -s usb:2-1.2 oem speed:super-speed" in joined


def test_a_file_boot_logs_the_exact_fastboot_commands_it_issues(tmp_path):
    """Feedback #107/#109: `boot <board> <files>` is visible step by step too, not only SDK recipe boots."""
    con = FakeConsole(tmp_path)
    fb = FakeFastboot(con)
    lines: list[str] = []
    files = [{"name": "FSBL.bin", "path": "/tmp/FSBL.bin", "sha256": "0" * 64, "size": 1}]
    BootRunner("b1", FakeControl(con), fb, con, FakeStore()).run_files(files, lines.append, first_wait=0, later_wait=0,
                                                                       port_timeout=0.2, poll=0.02)
    joined = "\n".join(lines)
    assert "fastboot -s usb:2-1.2 stage /tmp/FSBL.bin" in joined
    assert "fastboot -s usb:2-1.2 continue" in joined


def test_an_oem_at_the_spl_brings_uboot_up_on_the_peer_path(tmp_path):
    """`oem speed:super-speed` before U-Boot is staged is the order that works: the recipe's own wait for U-Boot's
    fastboot finds it on the USB 3 half of its connector, says so, and every stage after it — the kernel — goes to
    where the board is. The same steps with the oem misplaced never see the move."""
    con = FakeConsole(tmp_path)
    fb = MovingFastboot(con)
    lines = []
    BootRunner("b1", FakeControl(con), fb, con, FakeStore()).run_steps(_speed_recipe(True), lines.append, arts=ARTS)
    assert fb.usb == "usb:2-1.2"
    assert any("re-enumerated on usb:2-1.2 (was usb:1-1.2)" in line for line in lines)
    assert [c[1] for c in fb.calls if c[0] == "stage"] == ["/tmp/FSBL.bin", "/tmp/u-boot-opensbi.itb", "/tmp/Image.itb"]


def test_an_oem_after_uboots_wait_matches_never_sees_the_move(tmp_path):
    """The oem sent to U-Boot's own fastboot is read after the gadget initialised: the board never moves, so the
    recipe cannot depend on this ordering — it is the one that made a RAM boot fail."""
    con = FakeConsole(tmp_path)
    fb = MovingFastboot(con)
    lines = []
    BootRunner("b1", FakeControl(con), fb, con, FakeStore()).run_steps(_speed_recipe(False), lines.append, arts=ARTS)
    assert fb.usb == "usb:1-1.2"
    assert not any("re-enumerated" in line for line in lines)


# ------------------------------------------------------ serial send (echo) --
def _console(tmp_path):
    from providers.smtty import serial as hostio

    (tmp_path / "b1").mkdir(exist_ok=True)
    return hostio.SerialConsole("b1", log_dir=str(tmp_path))


def _fake_smtty(monkeypatch, log, *chunks):
    from providers.smtty import serial as hostio

    def fake_run(argv, timeout):
        with open(log, "a") as f:
            for chunk in chunks:
                f.write(chunk)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(hostio, "_run", fake_run)


def test_console_send_does_not_accept_the_echoed_line(tmp_path, monkeypatch):
    """`text` itself contains the wait pattern; only what the board prints after the echo counts."""
    con = _console(tmp_path)
    _fake_smtty(monkeypatch, con._log_path(), "[2026-11-12 10:00:00] echo READY\nREADY\n")
    out = con.send("echo READY", "READY", timeout=2)
    assert out["sent"] == "echo READY" and "READY" in out["output"]


def test_console_send_times_out_on_the_echo_alone(tmp_path, monkeypatch):
    con = _console(tmp_path)
    _fake_smtty(monkeypatch, con._log_path(), "[2026-11-12 10:00:00] reboot now\n")
    with pytest.raises(HardwareTimeout):
        con.send("reboot now", "reboot now", timeout=0.2)


def test_console_send_fail_pattern_in_the_echo_is_not_a_failure(tmp_path, monkeypatch):
    con = _console(tmp_path)
    _fake_smtty(monkeypatch, con._log_path(), "[2026-11-12 10:00:00] watch PANIC\n")
    with pytest.raises(HardwareTimeout):
        con.send("watch PANIC", "released", fail="PANIC", timeout=0.2)


def test_console_send_without_an_echo_matches_the_output(tmp_path, monkeypatch):
    con = _console(tmp_path)
    _fake_smtty(monkeypatch, con._log_path(), "READY\n")
    out = con.send("status", "READY", timeout=1)
    assert out["output"].startswith("READY")


def test_a_send_step_refuses_more_than_one_line(tmp_path):
    con = _console(tmp_path)
    with pytest.raises(InvalidRequest):
        con.send("one\ntwo", timeout=1)
    with pytest.raises(InvalidRequest):
        con.send("   ", timeout=1)


# ------------------------------------------------------------------ hooks --
def _hook(dir_: Path, kind: str, name: str, body: str):
    p = dir_ / kind / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("#!/usr/bin/env python3\nimport json,sys\nreq=json.load(sys.stdin)\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


def test_hook_contract_and_override_order(tmp_path, monkeypatch):
    site, user = tmp_path / "site", tmp_path / "user"
    _hook(site, "probe", "x", "print('working'); print(json.dumps({'who': 'site', 'echo': req['a']}))")
    _hook(user, "probe", "x", "print(json.dumps({'who': 'user'}))")
    _hook(site, "probe", "none", "print(json.dumps({'found': []})); sys.exit(2)")
    _hook(site, "probe", "bad", "print(json.dumps({'error': 'no fastboot', 'hint': 'install it'})); sys.exit(1)")
    monkeypatch.setenv("BOARDCTRL_HOOKS_PATH", f"{user}:{site}")
    hr = HookRunner()
    assert hr.run("probe", "x", {"a": 1}).data["who"] == "user"            # earlier dir wins
    monkeypatch.setenv("BOARDCTRL_HOOKS_PATH", str(site))
    hr = HookRunner()
    lines = []
    r = hr.run("probe", "x", {"a": 7}, log=lines.append)
    assert r.data == {"who": "site", "echo": 7} and lines == ["probe/x: working"]
    assert not hr.run("probe", "none", {}).applicable
    with pytest.raises(HardwareError) as e:
        hr.run("probe", "bad", {})
    assert "no fastboot" in e.value.message and e.value.hint == "install it"
    assert {"consoles", "usb-devices", "identify"} <= set(HookRunner().names("probe"))   # repo hooks


def test_registry_update_and_rename(tmp_path):
    reg = DutRegistry("hostA", None, tmp_path / "duts.json")
    reg.add(SPEC)
    reg.add({**SPEC, "id": "b2", "fastboot": {"usb": "usb:3-1"}, "console": {"alias": "board2"}})
    reg.update("b1", {**SPEC, "id": "board-a", "soc": "soc-a"})
    assert sorted(reg.all()) == ["b2", "board-a"] and reg.all()["board-a"].soc == "soc-a"
    with pytest.raises(Conflict):
        reg.update("board-a", {**SPEC, "id": "b2"})                     # name taken
    with pytest.raises(Conflict):
        reg.update("b2", {**SPEC, "id": "b2"})                          # would steal board-a's usb


def test_soc_profiles_detect_and_layer_merge(tmp_path):
    from core.dut.soc import SocFacts

    site = SITE / "socs"
    p = SocFacts([site])
    assert p.detect("ROMB: hello\nROMB: usb2 init")[0] == "soc-b"
    assert p.detect("ROMA: boot start\nROMA: usb init")[0] == "soc-a"
    assert p.detect("random noise")[0] is None
    assert p.in_download_mode("xx download handler", "") and not p.in_download_mode("", "Android Fastboot")
    # a higher layer overrides fields and supplies the image files
    top = tmp_path / "socs" / "soc-a"
    top.mkdir(parents=True)
    (top / "soc.yaml").write_text("images: {fsbl: {sha256: abc}}\ndownload_mode: {fastboot: OTHER}\n")
    (top / "fsbl.bin").write_bytes(b"x")
    m = SocFacts([site, tmp_path / "socs"]).get("soc-a")
    assert m["download_mode"] == {"console": "download handler", "fastboot": "OTHER"}
    assert m["images"]["fsbl"] == {"file": "fsbl.bin", "sha256": "abc", "path": str(top / "fsbl.bin")}
    assert "path" not in m["images"]["uboot"]                        # file not present in any layer


def test_a_site_overlay_adds_media_boot_and_images_to_a_pack_profile(tmp_path):
    """A site is an overlay: it writes only what it adds, the public pack supplies everything else."""
    from core.dut import images
    from core.dut.soc import SocFacts

    site = tmp_path / "socs" / "k3"
    site.mkdir(parents=True)
    (site / "soc.yaml").write_text(
        "images:\n"
        "  handoff: {file: media-handoff.bin, sha256: 'abababababababababababababababababababababababababababababababab', source: {url: 'https://example.org/x.bin'}}\n"
        "media_boot:\n"
        "  name: media-handoff\n"
        "  steps: [{do: check, serial: 'sys: 0x'}, {do: stage, image: handoff}, {do: continue}]\n")
    p = SocFacts([ROOT / "platforms" / "spacemit" / "socs", tmp_path / "socs"])
    prof = p.get("k3")
    # the pack's facts survive
    assert prof["download_mode"]["fastboot"] == "DFU download"
    assert prof["identify"]["fields"]["model"]
    assert prof["images"]["fsbl"]["file"] == "FSBL.bin"
    # and the site's additions are merged on top
    assert prof["media_boot"]["name"] == "media-handoff"
    assert prof["images"]["handoff"]["source"]["url"] == "https://example.org/x.bin"
    plan = {row["image"]: row["state"] for row in images.plan(p, tmp_path)}
    assert plan["handoff"] == "fetchable" and plan["fsbl"] == "missing"


def test_common_boot_banners_count_as_a_boot_and_shell_chatter_does_not():
    from core.dut.soc import SocFacts

    p = SocFacts(None)
    for banner in ("NOTICE:  BL2: v2.7(release):v2.7-dirty", "NOTICE:  BL31: Built : 10:15:02, Jan 10 2026",
                   "INFO:    BL1: RAM 0x4022000 - 0x4023000", "DDR Version 1.16 20230821", "DDR V1.08 20221011",
                   "U-Boot TPL 2023.07 (Jan 01 2026 - 00:00:00)", "U-Boot SPL board init",
                   "Trying to boot from MMC1", "Hit any key to stop autoboot:  2", "OpenSBI v1.3",
                   "U-Boot 2024.01 (Jan 01 2026)", "Starting kernel ..."):
        assert p.looks_like_boot(banner), banner
    for chatter in ("~ # lsusb\nBus 001 Device 001: ID 1d6b:0002\n~ # ", "root@board:~# ls /boot\nImage  dtb\n",
                    "$ echo NOTICE\nNOTICE\n", "root@board:~# cat notes.txt\nddr is fine\n"):
        assert not p.looks_like_boot(chatter), chatter


def test_console_wait_nudges_a_quiet_prompt(tmp_path, monkeypatch):
    """A prompt without a newline only reaches the line-based log after Enter."""
    from providers.smtty import serial as hostio

    con = hostio.SerialConsole("b1", log_dir=str(tmp_path))
    (tmp_path / "b1").mkdir()
    log = con._log_path()
    log.write_text("run init ...\n")
    mark = con.mark()
    sent = []

    def fake_run(argv, timeout):
        sent.append(argv)
        with open(log, "a") as f:
            f.write("~ # \n")

    monkeypatch.setattr(hostio, "_run", fake_run)
    assert "~ # " in con.wait(r"~ # ", None, timeout=5, mark=mark, nudge=0.3)
    assert sent and sent[0][-2:] == ["--send", " "]


def _human(cfg=None):
    import threading

    from core.dut.records import spec_from_dict as parse_spec
    from core.dut.attention import Attention
    from core.dut.control import GpioRelayControl
    from providers.human.provider import HumanControl

    def make_control(spec, services):
        """The relay provider the record names: the human module's, or the gpio one."""
        return (HumanControl if spec.control.get("backend") in ("human", "manual") else GpioRelayControl)(spec, services)

    att = Attention()
    spec = parse_spec({"id": "slot-1", "host": "h", "board": "b", "console": {"alias": "slot-1"},
                              "fastboot": {"usb": "usb:1-1"}, "control": {"backend": "human", **(cfg or {})}})
    return make_control(spec, lambda name: att), att, threading


def test_human_backend_waits_for_confirm():
    ctl, att, threading = _human()
    assert ctl.needs_human
    lines = []
    t = threading.Thread(target=ctl.enter_fdl, args=(lines.append,))
    t.start()
    for _ in range(50):
        if att.view("slot-1"):
            break
        time.sleep(0.02)
    assert att.view("slot-1")["action"] == "enter download mode"
    assert att.confirm("slot-1", "pressed")["confirmed"] == "enter download mode"
    t.join(5)
    assert not t.is_alive() and att.view("slot-1") is None
    assert any("ACTION NEEDED" in l for l in lines) and lines[-1].endswith("confirmed by a person")


def test_human_backend_detects_the_board_itself_and_times_out():
    ctl, att, _ = _human({"human": {"timeout_s": 0.3}})
    lines = []
    ctl.reset(lines.append, ready=lambda: "the boot ROM on the console")
    assert lines[-1] == "reset: detected the boot ROM on the console"
    with pytest.raises(HardwareTimeout) as e:
        ctl.reset(lines.append, ready=lambda: None)
    assert "boardctrl dut confirm slot-1" in e.value.hint
    # The error says a person was needed, so an agent asks one instead of rewiring the host.
    assert "reset by a person (no relay)" in e.value.message and "nobody did 'reset'" in e.value.message
    assert "ask a person" in e.value.hint and "rebuild" not in e.value.hint
    # Nothing pending any more: a click that arrives late is answered as settled, not as a failure.
    assert att.confirm("slot-1")["how"] == "gone"


def test_human_probe_pairs_the_console_that_speaks_with_the_usb_port_that_appears(tmp_path, monkeypatch):
    """No GPIO: each board first boots normally, then a person resets it into download mode; the console and the USB
    port that appear together are paired."""
    import types

    from core.hooks import HookRunner as _H  # noqa: F401 - the real hooks are replaced below
    from core.dut import probe as probe_mod
    from core.dut.soc import SocFacts

    logs = {a: tmp_path / a for a in ("con-a", "con-b")}
    for d in logs.values():
        d.mkdir()
    usb = {"usb:1-1": {"usb": "usb:1-1", "devnum": 3, "product": "hub"}}
    order = ["con-b", "con-a"]                     # the boards a person works through, in turn
    ports = {"con-b": "usb:2-1.4", "con-a": "usb:2-1.2"}

    class Hooks:
        def run(self, kind, name, req, timeout=0, log=None):
            if name == "consoles":
                return types.SimpleNamespace(data={"consoles": [
                    {"id": a, "kind": "serial-mux", "alias": a, "device": f"/dev/{a}", "log": str(d)} for a, d in logs.items()]})
            return types.SimpleNamespace(data={"devices": list(usb.values())})

    events = []
    mod = types.SimpleNamespace(
        probe_cfg={}, socs=SocFacts([SITE / "socs"]), hooks=Hooks(), boards={},
        serial_log_dir=str(tmp_path / "logs"), fastboot_bin="fastboot",
        ctx=types.SimpleNamespace(host_id="lab-9", service=lambda name: (_ for _ in ()).throw(NotFound("no gpio"))),
        _event=lambda topic, **d: events.append(d))
    lines = []
    clock = {"t": 0.0}
    acted = set()                                   # (board index, "boot" | "fdl")

    def fake_sleep(s):
        clock["t"] += s
        if not lines:
            return
        from datetime import date

        asked = lines[-1]
        import re as _re
        found = _re.search(r"\(board (\d+)\)", asked)
        if not found:
            return
        k = int(found.group(1)) - 1                # the board the instruction is for
        if asked.startswith("ACTION NEEDED (board") and "start normally" in asked and (k, "boot") not in acted:
            acted.add((k, "boot"))
            (logs[order[k]] / f"{date.today().isoformat()}.log").open("a").write(
                "U-Boot SPL 2022.10\nStarting kernel ...\nlogin: ")
        elif "hold its BOOT" in asked and (k, "fdl") not in acted:
            acted.add((k, "fdl"))
            con, port = order[k], ports[order[k]]
            (logs[con] / f"{date.today().isoformat()}.log").open("a").write(
                "ROMB: hello\nROMB: usb2 init\nxx download handler\n")
            usb[port] = {"usb": port, "devnum": 9, "product": "DFU download"}

    monkeypatch.setattr(probe_mod.time, "sleep", fake_sleep)
    monkeypatch.setattr(probe_mod.time, "monotonic", lambda: clock["t"])
    p = probe_mod.Prober(mod, None, None, identify=False, default_sdks=None, human=True, rounds=5, wait_s=10)
    res = p.run(lines.append)
    specs = [x["spec"] for x in res["proposals"]]
    assert [(s["console"]["alias"], s["fastboot"]["usb"], s["control"]["backend"]) for s in specs] == [
        ("con-b", "usb:2-1.4", "human"), ("con-a", "usb:2-1.2", "human")]
    assert all(s["soc"] == "soc-b" and s["probed"]["human"] for s in specs)
    assert all(s["control"]["fdl"]["strategy"] == "button" for s in specs)   # BOOT+RESET, not a strapped reset
    assert res["unmatched_consoles"] == []
    # Two steps per board, and each asks the page to notify a person.
    assert sum("ACTION NEEDED" in line for line in lines) == 4
    assert [e["action"] for e in events[:4]] == ["boot normally", "enter download mode", "boot normally", "enter download mode"]
    assert all(e["dut"] == "probe@lab-9" for e in events)


def test_human_probe_starts_from_a_running_board_not_one_already_in_download_mode(tmp_path, monkeypatch):
    """A board left in download mode would match at once; the first step asks for a normal boot instead."""
    import types

    from core.dut import probe as probe_mod
    from core.dut.soc import SocFacts

    logdir = tmp_path / "logs" / "con-a"
    logdir.mkdir(parents=True)
    usb = {"usb:1-1": {"usb": "usb:1-1", "devnum": 3, "product": "hub"}}

    class Hooks:
        def run(self, kind, name, req, timeout=0, log=None):
            if name == "consoles":
                return types.SimpleNamespace(data={"consoles": [{"id": "con-a", "kind": "serial-mux", "alias": "con-a",
                                                                 "device": "/dev/con-a", "log": str(logdir)}]})
            return types.SimpleNamespace(data={"devices": list(usb.values())})

    mod = types.SimpleNamespace(
        probe_cfg={}, socs=SocFacts([SITE / "socs"]), hooks=Hooks(), boards={},
        serial_log_dir=str(tmp_path / "logs"), fastboot_bin="fastboot",
        ctx=types.SimpleNamespace(host_id="lab-9", service=lambda name: (_ for _ in ()).throw(NotFound("no gpio"))),
        _event=lambda topic, **d: None)
    lines, clock, state = [], {"t": 0.0}, {"step": 0}

    def write(text):
        from datetime import date

        (logdir / f"{date.today().isoformat()}.log").open("a").write(text)

    def fake_sleep(s):
        clock["t"] += s
        asked = lines[-1] if lines else ""
        if "start normally" in asked and state["step"] == 0:
            state["step"] = 1
            write("xx download handler\n")          # already in download mode: does not count as a normal boot
        elif "start normally" in asked and state["step"] == 1 and clock["t"] > 5:
            state["step"] = 2
            write("U-Boot SPL 2022.10\nStarting kernel ...\n")   # the person reset it normally
        elif "hold its BOOT" in asked and state["step"] == 2:
            state["step"] = 3
            write("ROMB: hello\nxx download handler\n")
            usb["usb:2-1.2"] = {"usb": "usb:2-1.2", "devnum": 9, "product": "DFU download"}

    monkeypatch.setattr(probe_mod.time, "sleep", fake_sleep)
    monkeypatch.setattr(probe_mod.time, "monotonic", lambda: clock["t"])
    res = probe_mod.Prober(mod, None, None, identify=False, default_sdks=None, human=True, rounds=1, wait_s=10).run(lines.append)
    assert [x["spec"]["console"]["alias"] for x in res["proposals"]] == ["con-a"]
    assert any("started in download mode and booted normally" in line for line in lines)
    assert sum("ACTION NEEDED" in line for line in lines) == 2


def test_enter_fdl_accepts_a_board_already_in_download_mode_when_a_person_resets_it(tmp_path):
    """A board already in download mode prints no new boot-ROM banner; for a person, its USB download device is
    enough (they may find it already waiting)."""
    con = FakeConsole(tmp_path)
    fb = FakeFastboot(con)                       # on the bus as "DFU download" already

    class Person:
        needs_human = True
        def human_timeout(self):
            return 5.0
        def enter_fdl(self, log, ready=None):
            assert ready() == "download-mode device on usb:2-1.2 (DFU download)"

    lines = []
    BootRunner("b1", Person(), fb, con, FakeStore(), download_mode={"console": "download handler", "fastboot": "DFU"}) \
        .enter_fdl(lines.append, timeout=2)
    assert lines[-1] == "board in download mode on usb:2-1.2 (DFU download)"


def test_a_relay_reset_needs_fresh_download_mode_evidence(tmp_path):
    """A wired reset must show: a download device that was on the bus before the pulse and never went away is not
    evidence by itself (the pulse may not have reached the board). It counts once it re-enumerates, or the console
    shows the ROM's download line after the action."""
    con = FakeConsole(tmp_path)
    fb = FakeFastboot(con)                       # already there before the reset
    dm = {"console": "download handler", "fastboot": "DFU"}

    class Quiet:                                 # the pulse did nothing
        def enter_fdl(self, log, ready=None):
            assert ready() is None

    with pytest.raises(HardwareTimeout) as e:
        BootRunner("b1", Quiet(), fb, con, FakeStore(), download_mode=dm).enter_fdl([].append, timeout=0.5)
    assert "already there before the reset and did not re-enumerate" in e.value.message
    assert "--no-reset" in e.value.hint and e.value.details["device"]["usb"] == "usb:2-1.2"

    class Bounce:                                # the device leaves the bus and comes back
        def enter_fdl(self, log, ready=None):
            fb.product = None
            assert ready() is None
            fb.product = "DFU download"

    lines = []
    BootRunner("b1", Bounce(), fb, con, FakeStore(), download_mode=dm).enter_fdl(lines.append, timeout=2)
    assert lines[-1] == "board in download mode on usb:2-1.2 (DFU download)"

    class Enumerated(FakeFastboot):              # a provider that reports each enumeration (USB devnum)
        devnum = "7"
        def enumeration(self):
            return self.devnum

    fe = Enumerated(con)

    class Renumber:
        def enter_fdl(self, log, ready=None):
            assert ready() is None               # same devnum: the same device
            fe.devnum = "8"

    BootRunner("b1", Renumber(), fe, con, FakeStore(), download_mode=dm).enter_fdl(lines.append, timeout=2)
    assert lines[-1] == "board in download mode on usb:2-1.2 (DFU download)"

    class Banner:                                # the ROM's line after the action is evidence on its own
        def enter_fdl(self, log, ready=None):
            con.emit("ROM: usb download handler\n")
            assert ready() == "download mode on the console (/download handler/)"

    BootRunner("b1", Banner(), fb, con, FakeStore(), download_mode=dm).enter_fdl(lines.append, timeout=2)

    class Retained:                              # a banner printed before the action does not count
        def enter_fdl(self, log, ready=None):
            assert ready() is None

    with pytest.raises(HardwareTimeout):
        BootRunner("b1", Retained(), fb, con, FakeStore(), download_mode=dm).enter_fdl([].append, timeout=0.5)

    # Neither the console nor the port can tell a fresh device: the device as it is still counts (availability).
    class Silent:
        def enter_fdl(self, log, ready=None):
            pass

    BootRunner("b1", Silent(), fb, con, FakeStore(), download_mode={"fastboot": "DFU"}).enter_fdl(lines.append, timeout=2)
    assert lines[-1] == "board in download mode on usb:2-1.2 (DFU download)"


def test_no_reset_accepts_the_boot_rom_or_a_running_uboot(tmp_path):
    """--no-reset: the port must be a download port — the SoC's boot ROM, or a U-Boot already in its fastboot gadget
    (a board a recipe loaded U-Boot onto, or one left at its U-Boot prompt). Anything else fails, naming both."""
    con = FakeConsole(tmp_path)
    fb = FakeFastboot(con)
    runner = BootRunner("b1", FakeControl(con), fb, con, FakeStore(), download_mode={"fastboot": "DFU"})
    assert runner.require_download_port()["product"] == "DFU download" and runner.gadget == "bootrom"
    fb.product = "Android Fastboot"                # a U-Boot's own gadget: stage/continue work on it too
    assert runner.require_download_port()["product"] == "Android Fastboot" and runner.gadget == "uboot"
    fb.product = "Some phone"                      # neither: refused, naming both it accepts
    with pytest.raises(HardwareError) as e:
        runner.require_download_port()
    assert "'Some phone'" in e.value.message and "/DFU|Android Fastboot/" in e.value.message
    assert "drop --no-reset" in e.value.hint
    fb.product = None
    with pytest.raises(HardwareError) as e:
        runner.require_download_port()
    assert "no download port on usb:2-1.2" in e.value.message
    fb.product = "Android Fastboot"                # nothing declared: any device on the port will do
    assert BootRunner("b1", FakeControl(con), fb, con, FakeStore()).require_download_port()


def test_enter_fdl_names_both_signs_when_neither_shows(tmp_path):
    con = FakeConsole(tmp_path)
    fb = FakeFastboot(con)
    lines = []
    class Nothing:
        def enter_fdl(self, log, ready=None):
            pass

    fb.product = None                            # neither sign: the error names both
    with pytest.raises(HardwareTimeout) as e:
        BootRunner("b1", Nothing(), fb, con, FakeStore(), download_mode={"console": "download handler"}) \
            .enter_fdl(lines.append, timeout=0.5)
    assert "neither the boot ROM's banner" in e.value.message and "usb:2-1.2" in e.value.message


def test_a_person_gets_the_whole_window_to_put_a_board_in_download_mode(tmp_path, monkeypatch):
    """A person confirms, then presses a moment later: the board is waited for past a relay's 30 seconds, within the
    person's window; if it never shows, the error says a person confirmed and the board did not follow."""
    import core.dut.boot as boot_mod

    con = FakeConsole(tmp_path)
    fb = FakeFastboot(con)
    fb.product = None
    clock = [1000.0]
    monkeypatch.setattr(boot_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(boot_mod.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    class Person:
        needs_human = True
        def human_timeout(self):
            return 300.0
        def enter_fdl(self, log, ready=None):
            clock[0] += 10                         # confirmed after 10 s, before the board is there

    lines = []
    runner = BootRunner("b1", Person(), fb, con, FakeStore(), download_mode={"console": "download handler", "fastboot": "DFU"})
    real_seen = runner.download_evidence

    def late(mark, fresh=False):
        check = real_seen(mark, fresh)
        def seen():
            if clock[0] >= 1100 and fb.product is None:     # pressed 100 s in: a relay's 30 s would have failed
                fb.product = "DFU download"
            return check()
        return seen
    runner.download_evidence = late
    runner.enter_fdl(lines.append, timeout=30)
    assert lines[-1].startswith("board in download mode")

    fb.product = None
    runner.download_evidence = real_seen                    # never shows: the person's window runs out
    with pytest.raises(HardwareTimeout) as e:
        runner.enter_fdl(lines.append, timeout=30)
    assert "a person confirmed b1 is in download mode" in e.value.message
    assert "reset by a person (no relay)" in e.value.hint and "rebuild" not in e.value.hint


def test_flash_hook_skips_a_medium_the_board_does_not_have(tmp_path):
    """U-Boot reports mtd-size NULL on a UFS-only board: the NOR layout is skipped, not flashed and failed."""
    import subprocess
    import zipfile

    pkg = tmp_path / "flash.zip"
    with zipfile.ZipFile(pkg, "w") as z:
        z.writestr("partition_64M.json", json.dumps({"format": "mtd", "partitions": [{"name": "fsbl", "image": "nor.bin"}]}))
        z.writestr("partition_universal.json", json.dumps({"format": "gpt", "partitions": [{"name": "bootfs", "image": "bootfs.vfat"}]}))
        z.writestr("nor.bin", "n")
        z.writestr("bootfs.vfat", "b")
    log = tmp_path / "fastboot.log"
    fb = tmp_path / "fastboot"
    fb.write_text(f"""#!/bin/sh
echo "$*" >> {log}
case "$3 $4" in
  "getvar mtd-size") echo "mtd-size: NULL" >&2 ;;
  "getvar blk-size") echo "blk-size: universal" >&2 ;;
  "flash mtd") echo "FAILED (remote: 'invalid partition or device')" >&2; exit 1 ;;
  *) echo OKAY >&2 ;;
esac
""")
    fb.chmod(0o755)
    hook = ROOT / "platforms" / "spacemit" / "hooks" / "flash" / "spacemit-pkg"
    req = {"usb": "usb:2-1.1", "fastboot": str(fb), "artifacts": {"flash-zip": str(pkg)}}
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps(req), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout
    result = json.loads(r.stdout.strip().splitlines()[-1])
    assert result["layouts"] == ["partition_universal.json"] and not result["failed"]
    assert "device has no mtd medium (mtd-size=NULL); skipping mtd" in r.stdout
    assert "flash mtd" not in log.read_text() and "flash gpt" in log.read_text()


def test_spacemit_pkg_flashes_a_package_directory_from_boot_rom_download_mode(tmp_path):
    """`bsp dut flash` hands over an unpacked directory with the board in the boot ROM: the package's
    fastboot.yaml stage/continue actions bring U-Boot up, then the layouts are flashed with progress."""
    import subprocess
    import sys

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "fastboot.yaml").write_text("version: 1\nactions:\n- stage: {file: FSBL.bin}\n- continue: {}\n"
                                       "- stage: {file: u-boot.itb}\n- continue: {}\n- getvar: {args: blk-size}\n"
                                       "- multi_flash: {relate_partition: [gpt]}\n")
    for name, data in (("FSBL.bin", "f"), ("u-boot.itb", "u"), ("bootfs.vfat", "b" * 300), ("rootfs.ext4", "r" * 700)):
        (pkg / name).write_text(data)
    (pkg / "partition_universal.json").write_text(json.dumps({"format": "gpt", "partitions": [
        {"name": "bootfs", "image": "bootfs.vfat"}, {"name": "rootfs", "image": "rootfs.ext4"}]}))
    log, state = tmp_path / "fastboot.log", tmp_path / "rom"
    state.write_text("rom")
    fb = tmp_path / "fastboot"
    # in the ROM the port says "DFU download"; each continue drops it off the bus for a moment
    fb.write_text(f"""#!/bin/sh
echo "$*" >> {log}
if [ "$1" = devices ]; then
  [ -e {tmp_path}/away ] && {{ rm {tmp_path}/away; exit 0; }}
  grep -q rom {state} && printf 'dfu\\tDFU download usb:2-1.1\\n' || printf 'x\\tfastboot usb:2-1.1\\n'
  exit 0
fi
case "$3 $4" in
  "getvar mtd-size") echo "mtd-size: NULL" >&2 ;;
  "getvar blk-size") echo "blk-size: universal" >&2 ;;
  "continue ") touch {tmp_path}/away; echo uboot > {state}; echo OKAY >&2 ;;
  *) echo OKAY >&2 ;;
esac
""")
    fb.chmod(0o755)
    hook = ROOT / "platforms" / "spacemit" / "hooks" / "flash" / "spacemit-pkg"
    req = {"usb": "usb:2-1.1", "fastboot": str(fb), "package_dir": str(pkg), "artifacts": {}, "args": {"port_timeout": 5}}
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps(req), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    lines = r.stdout.strip().splitlines()
    result = json.loads(lines[-1])
    assert [f["partition"] for f in result["flashed"]] == ["gpt", "bootfs", "rootfs"]
    # The hooks' progress lines carry the exact fastboot command and the tool's output, beside the summary.
    assert any(l.startswith("$ ") and f"stage {pkg}/FSBL.bin" in l for l in lines)
    assert any(l.startswith("$ ") and "flash gpt" in l for l in lines)
    assert any(l.strip() == "OKAY" for l in lines)
    calls = [l for l in log.read_text().splitlines() if not l.startswith("devices")]
    assert calls[:4] == [f"-s usb:2-1.1 stage {pkg}/FSBL.bin", "-s usb:2-1.1 continue",
                         f"-s usb:2-1.1 stage {pkg}/u-boot.itb", "-s usb:2-1.1 continue"]
    pcts = [json.loads(l)["progress"] for l in lines[:-1] if l.startswith('{"progress"')]
    assert pcts == sorted(pcts) and pcts[-1] == 100 and len(pcts) == 3
    assert pkg.is_dir() and (pkg / "rootfs.ext4").exists()              # the caller's directory is left alone


def test_spacemit_pkg_flashes_the_composed_image_when_a_partition_lists_its_inputs(tmp_path):
    """A builder that composed a filesystem lists its inputs (`image: [a, b]`, image_build.py's bootfs.vfat):
    the composed file is what gets flashed, and a partition whose files are all absent is skipped, not a crash."""
    import subprocess
    import sys

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "fastboot.yaml").write_text("version: 1\nactions:\n- multi_flash: {relate_partition: [gpt]}\n")
    for name, data in (("bootfs.vfat", "b" * 300), ("rootfs.ext4", "r" * 700), ("boot.img", "k" * 50)):
        (pkg / name).write_text(data)
    (pkg / "partition_universal.json").write_text(json.dumps({"format": "gpt", "partitions": [
        {"name": "bootfs", "image": ["boot.img", "bootfs.vfat"]},     # the composed one is what is there
        {"name": "vendor", "image": ["vendor.img"]},                 # nothing to write
        {"name": "rootfs", "image": "rootfs.ext4"}]}))
    log = tmp_path / "fastboot.log"
    fb = tmp_path / "fastboot"
    fb.write_text(f"""#!/bin/sh
echo "$*" >> {log}
if [ "$1" = devices ]; then printf 'x\\tfastboot usb:2-1.1\\n'; exit 0; fi
case "$3 $4" in
  "getvar mtd-size") echo "mtd-size: NULL" >&2 ;;
  "getvar blk-size") echo "blk-size: universal" >&2 ;;
  *) echo OKAY >&2 ;;
esac
""")
    fb.chmod(0o755)
    hook = ROOT / "platforms" / "spacemit" / "hooks" / "flash" / "spacemit-pkg"
    req = {"usb": "usb:2-1.1", "fastboot": str(fb), "package_dir": str(pkg), "artifacts": {}}
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps(req), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    result = json.loads(r.stdout.strip().splitlines()[-1])
    assert [f["partition"] for f in result["flashed"]] == ["gpt", "bootfs", "rootfs"]
    assert "skip vendor: none of vendor.img is in the package" in r.stdout
    calls = [l for l in log.read_text().splitlines() if l.startswith("-s ")]
    assert [c for c in calls if " flash " in c] == [
        f"-s usb:2-1.1 flash gpt {pkg}/partition_universal.json",
        f"-s usb:2-1.1 flash bootfs {pkg}/bootfs.vfat",
        f"-s usb:2-1.1 flash rootfs {pkg}/rootfs.ext4"]


def test_spacemit_pkg_flashes_layouts_in_vendor_order_and_stops_at_a_failure(tmp_path):
    """A package's zip layouts are flashed in the vendor's order, each one before its images, and images a
    partition names but the package lacks are left out — and the first failure stops the rest, with the hint
    a person needs, rather than carrying on to the next partition."""
    import subprocess
    import sys
    import zipfile

    pkg = tmp_path / "pkg.zip"
    with zipfile.ZipFile(pkg, "w") as f:
        f.writestr("partition_4M.json", json.dumps({"format": "mtd", "partitions": [
            {"name": "fsbl", "image": "factory/FSBL.bin"}, {"name": "uboot", "image": "u-boot.itb"}]}))
        f.writestr("partition_universal.json", json.dumps({"format": "gpt", "partitions": [
            {"name": "bootfs", "image": "bootfs.vfat"}, {"name": "rootfs"}, {"name": "ESP", "image": "esp.vfat"}]}))
        f.writestr("partition_64M.json", json.dumps({"format": "mtd", "partitions": []}))
        for name in ("factory/FSBL.bin", "u-boot.itb", "bootfs.vfat"):
            f.writestr(name, b"x" * 10)
    log = tmp_path / "fastboot.log"
    fb = tmp_path / "fastboot"
    fb.write_text(f"""#!/bin/sh
echo "$*" >> {log}
shift 2
case "$1" in
  getvar) case "$2" in mtd-size) echo "mtd-size: 4M" >&2;; blk-size) echo "blk-size: universal" >&2;; esac;;
  flash) [ "$2" = "$FAIL_PART" ] && {{ echo "FAILED (remote: 'boom')" >&2; exit 1; }}; echo "OKAY" >&2;;
esac
exit 0
""")
    fb.chmod(0o755)
    hook = ROOT / "platforms" / "spacemit" / "hooks" / "flash" / "spacemit-pkg"
    req = {"usb": "usb:2-1.2", "fastboot": str(fb), "artifacts": {"flash-zip": str(pkg)},
           "args": {"media": ["mtd", "gpt"], "skip": ["rootfs"]}}
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps(req), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    result = json.loads(r.stdout.strip().splitlines()[-1])
    assert result["layouts"] == ["partition_4M.json", "partition_universal.json"]
    # Each layout is written first, then the images of its table in order; esp.vfat is not in the package and
    # rootfs is skipped.
    assert [(f["layout"], f["partition"]) for f in result["flashed"]] == [
        ("partition_4M.json", "mtd"), ("partition_4M.json", "fsbl"), ("partition_4M.json", "uboot"),
        ("partition_universal.json", "gpt"), ("partition_universal.json", "bootfs")]
    assert not result["failed"]

    (tmp_path / "calls").write_text("")
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps(req), capture_output=True, text=True, timeout=60,
                       env={**__import__("os").environ, "FAIL_PART": "fsbl"})
    assert r.returncode == 1, r.stdout + r.stderr
    failed = json.loads(r.stdout.strip().splitlines()[-1])
    assert failed["failed"][0]["partition"] == "fsbl" and "hint" in failed
    calls = [l for l in (tmp_path / "calls").read_text().splitlines() if " flash " in l]
    # The 4M layout's fsbl failed first, so its uboot was never touched and the gpt layout was never started.
    assert not any(" flash uboot " in l for l in calls)
    assert not any("flash gpt" in l for l in calls)


def _spacemit_pkg_dir(tmp_path):
    """A package as pack_image makes it: a NOR layout and a block one, offsets as the vendor writes them."""
    pkg = tmp_path / "pkg"
    (pkg / "factory").mkdir(parents=True)
    (pkg / "fastboot.yaml").write_text("version: 1\nactions:\n- multi_flash: {relate_partition: [mtd, gpt]}\n")
    for name, size in (("factory/FSBL.bin", 400), ("env.bin", 100), ("u-boot.itb", 900), ("bootfs.vfat", 3000)):
        (pkg / name).write_bytes(b"x" * size)
    (pkg / "partition_4M.json").write_text(json.dumps({"version": "1.0", "format": "mtd", "partitions": [
        {"name": "fsbl", "offset": "128K", "size": "512K", "image": "factory/FSBL.bin"},
        {"name": "env", "offset": "640K", "size": "64K", "image": "env.bin"},
        {"name": "uboot", "offset": "2112K", "size": "-", "image": "u-boot.itb"}]}))
    (pkg / "partition_universal.json").write_text(json.dumps({"version": "1.0", "format": "gpt", "partitions": [
        {"name": "env", "hidden": True, "offset": "640K", "size": "64K", "image": "env.bin"},
        {"name": "bootfs", "offset": "12M", "size": "256M", "image": "bootfs.vfat", "compress": "gzip-5"},
        {"name": "rootfs", "size": "-"}]}))
    (pkg / "partition_notes.json").write_text("{}")          # not a layout: no medium format
    return pkg


def test_spacemit_pkg_plans_a_package_without_touching_the_board(tmp_path):
    """`plan: true` reads the layouts: every medium, its partitions in bytes, which ones have an image here."""
    import subprocess

    pkg = _spacemit_pkg_dir(tmp_path)
    hook = ROOT / "platforms" / "spacemit" / "hooks" / "flash" / "spacemit-pkg"
    req = {"plan": True, "package_dir": str(pkg), "usb": "usb:9-9", "fastboot": str(tmp_path / "no-fastboot")}
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps(req), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    plan = json.loads(r.stdout.strip().splitlines()[-1])["plan"]
    assert plan["package"] == "pkg" and plan["partial"] is True
    K, M = 1024, 1 << 20
    nor, block = plan["media"]
    assert (nor["id"], nor["size"], block["id"], block["size"]) == ("partition_4M.json", 4 * M, "partition_universal.json", None)
    assert nor["label"].startswith("NOR") and block["label"].startswith("block")
    assert nor["partitions"] == [
        {"name": "fsbl", "offset": 128 * K, "size": 512 * K, "image": "factory/FSBL.bin", "payload": 400, "selectable": True, "system": False},
        {"name": "env", "offset": 640 * K, "size": 64 * K, "image": "env.bin", "payload": 100, "selectable": True, "system": False},
        {"name": "uboot", "offset": 2112 * K, "size": None, "image": "u-boot.itb", "payload": 900, "selectable": True, "system": False}]
    rootfs = block["partitions"][-1]
    assert rootfs == {"name": "rootfs", "offset": 12 * M + 256 * M, "size": None, "image": None, "payload": None,
                      "selectable": False, "system": False}
    # The vendor's layout marks the boot chain's own partitions `hidden`; the plan reports that as `system`, not left
    # out: goflash writes such a partition like any other, so a page shows it (labelled) and a person may choose it.
    assert block["partitions"][0]["system"] is True and block["partitions"][1]["system"] is False
    assert not (tmp_path / "fastboot.log").exists()
    # No presets: which layouts are written is goflash's own choice from the sizes the board reports, so there is
    # nothing to pick between — a person chooses partitions, not media.
    assert "presets" not in plan
    assert [m["kind"] for m in plan["media"]] == ["nor", "emmc"]


def test_spacemit_pkg_plans_a_package_read_for_its_layouts_alone(tmp_path):
    """A plan of a package unpacked only for its layouts: every partition the layout names an image for is still
    selectable (the host takes the image's size from the archive), and one the layout writes nothing for is not."""
    import subprocess

    pkg = _spacemit_pkg_dir(tmp_path)
    for image in ("factory/FSBL.bin", "env.bin", "u-boot.itb", "bootfs.vfat"):   # unpacked for the layouts, no images
        (pkg / image).unlink()
    hook = ROOT / "platforms" / "spacemit" / "hooks" / "flash" / "spacemit-pkg"
    req = {"plan": True, "package_dir": str(pkg), "usb": "usb:9-9", "fastboot": str(tmp_path / "no-fastboot")}
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps(req), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    plan = json.loads(r.stdout.strip().splitlines()[-1])["plan"]
    nor, block = plan["media"]
    assert [(p["name"], p["image"], p["payload"], p["selectable"]) for p in nor["partitions"]] == [
        ("fsbl", "factory/FSBL.bin", None, True), ("env", "env.bin", None, True), ("uboot", "u-boot.itb", None, True)]
    assert [(p["name"], p["image"], p["selectable"]) for p in block["partitions"] if not p["selectable"]] == [("rootfs", None, False)]


def test_spacemit_pkg_writes_one_layout_alone_when_a_preset_names_it(tmp_path):
    """`args.layout`: the preset's medium, and only it; a board without that medium is told so before anything is
    written, rather than handed another medium's partitions."""
    import subprocess

    pkg = _spacemit_pkg_dir(tmp_path)
    log = tmp_path / "fastboot.log"
    fb = tmp_path / "fastboot"
    fb.write_text(f"""#!/bin/sh
echo "$*" >> {log}
if [ "$1" = devices ]; then printf 'x\tfastboot usb:2-1.1\n'; exit 0; fi
case "$3 $4" in
  "getvar mtd-size") echo "mtd-size: 4M" >&2 ;;
  "getvar blk-size") echo "blk-size: universal" >&2 ;;
  *) echo OKAY >&2 ;;
esac
""")
    fb.chmod(0o755)
    hook = ROOT / "platforms" / "spacemit" / "hooks" / "flash" / "spacemit-pkg"
    req = {"usb": "usb:2-1.1", "fastboot": str(fb), "package_dir": str(pkg), "artifacts": {},
           "args": {"layout": "partition_4M.json"}}
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps(req), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    # The layout is written first (it is the table), then every partition of it that has an image here.
    assert [(f["layout"], f["partition"]) for f in json.loads(r.stdout.strip().splitlines()[-1])["flashed"]] == [
        ("partition_4M.json", "mtd"), ("partition_4M.json", "fsbl"), ("partition_4M.json", "env"),
        ("partition_4M.json", "uboot")]
    assert "partition_universal.json" not in r.stdout
    # The board says it has no NOR: the preset cannot be written, and the flash stops before the first write.
    fb.write_text(fb.read_text().replace("mtd-size: 4M", "mtd-size: NULL"))
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps(req), capture_output=True, text=True, timeout=60)
    assert r.returncode == 1 and "no NOR medium" in json.loads(r.stdout.strip().splitlines()[-1])["error"]


def test_spacemit_pkg_flashes_only_the_partitions_asked_for(tmp_path):
    """`args.only`: each medium with one of them gets its layout and those partitions; the others are left alone;
    a name no layout has is refused before the board is touched, with the names there are."""
    import subprocess

    pkg = _spacemit_pkg_dir(tmp_path)
    log = tmp_path / "fastboot.log"
    fb = tmp_path / "fastboot"
    fb.write_text(f"""#!/bin/sh
echo "$*" >> {log}
if [ "$1" = devices ]; then printf 'x\\tfastboot usb:2-1.1\\n'; exit 0; fi
case "$3 $4" in
  "getvar mtd-size") echo "mtd-size: 4M" >&2 ;;
  "getvar blk-size") echo "blk-size: universal" >&2 ;;
  *) echo OKAY >&2 ;;
esac
""")
    fb.chmod(0o755)
    hook = ROOT / "platforms" / "spacemit" / "hooks" / "flash" / "spacemit-pkg"
    req = {"usb": "usb:2-1.1", "fastboot": str(fb), "package_dir": str(pkg), "artifacts": {}, "args": {"only": ["bootfs"]}}
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps(req), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    result = json.loads(r.stdout.strip().splitlines()[-1])
    assert [(f["layout"], f["partition"]) for f in result["flashed"]] == [
        ("partition_universal.json", "gpt"), ("partition_universal.json", "bootfs")]
    assert "partition_4M.json: none of bootfs is on this medium; leaving it alone" in r.stdout

    req["args"] = {"only": ["env"]}            # on both media
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps(req), capture_output=True, text=True, timeout=60)
    assert [f["partition"] for f in json.loads(r.stdout.strip().splitlines()[-1])["flashed"]] == ["mtd", "env", "gpt", "env"]

    log.write_text("")
    req["args"] = {"only": ["bootfs", "nope"]}
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps(req), capture_output=True, text=True, timeout=60)
    assert r.returncode == 1
    err = json.loads(r.stdout.strip().splitlines()[-1])
    assert err["error"] == "no partition nope in this package"
    assert err["hint"] == "partitions with an image here: bootfs, env, fsbl, uboot"
    assert " flash " not in log.read_text()


def test_a_board_whose_fdl_is_not_known_says_what_to_set():
    import pytest

    from core.errors import InvalidRequest
    from core.dut.records import spec_from_dict as parse_spec
    from core.dut.control import GpioRelayControl as make_control

    spec = parse_spec({"id": "k3-s1", "host": "h", "board": "b", "console": {"alias": "s1"}, "fastboot": {"usb": "usb:1-1"},
                       "control": {"backend": "gpio-relay", "reset": {"pin": "P33"}, "fdl": {"strategy": "unset"}}})
    ctl = make_control(spec, lambda name: (_ for _ in ()).throw(AssertionError("no line is touched")))
    with pytest.raises(InvalidRequest) as e:
        ctl.enter_fdl(lambda line: None)
    assert "not set" in e.value.message and "--fdl strapped" in e.value.hint


def test_hook_lines_stream_as_they_come_and_progress_lines_set_a_percent(tmp_path, monkeypatch):
    """A long hook shows what it does while it runs; its progress lines set the job's percent."""
    site = tmp_path / "site"
    _hook(site, "flash", "slow", "import time\nprint('erasing', flush=True)\ntime.sleep(0.6)\n"
                                 "print(json.dumps({'progress': 40}))\nprint(json.dumps({'type': 'progress', 'value': 40.4}))\n"
                                 "print(json.dumps({'note': 'not progress'}))\n"
                                 "print(json.dumps({'type': 'progress', 'value': 100, 'msg': 'rootfs'}))\n"
                                 "print(json.dumps({'flashed': ['rootfs']}))")
    monkeypatch.setenv("BOARDCTRL_HOOKS_PATH", str(site))
    seen, pcts = [], []
    t0 = time.monotonic()
    r = HookRunner().run("flash", "slow", {}, log=lambda l: seen.append((round(time.monotonic() - t0, 1), l)),
                         progress=pcts.append)
    assert r.data == {"flashed": ["rootfs"]}
    assert seen[0][1] == "flash/slow: erasing" and seen[0][0] < 0.5          # before the hook is done
    assert [l for _, l in seen[1:]] == ["flash/slow: 40%", 'flash/slow: {"note": "not progress"}',
                                        "flash/slow: 100% rootfs"]
    assert pcts == [40.0, 40.4, 100.0]


def test_a_hook_that_runs_too_long_gets_sigterm_first(tmp_path, monkeypatch):
    site = tmp_path / "site"
    mark = tmp_path / "terminated"
    _hook(site, "flash", "stuck", f"import signal,time\n"
                                  f"signal.signal(signal.SIGTERM, lambda *a: (open({str(mark)!r}, 'w').write('x'), sys.exit(143)))\n"
                                  f"print('working', flush=True)\ntime.sleep(30)")
    monkeypatch.setenv("BOARDCTRL_HOOKS_PATH", str(site))
    with pytest.raises(HardwareTimeout) as e:
        HookRunner().run("flash", "stuck", {}, timeout=1)
    assert "timed out after 1s" in e.value.message and "more time" in e.value.hint
    assert mark.exists() and e.value.details["stdout"] == ["working"]


def test_an_sdk_recipes_hook_step_gets_the_boards_soc_images(tmp_path):
    """A flasher shipped as a SoC image (fetched by `bsp images sync`) is handed to the recipe's hook step."""
    import types

    sdk = types.SimpleNamespace(id="pkg-sdk", server=types.SimpleNamespace(ssh="u@h"), artifacts=lambda: {"flash-zip": "/out/p.zip"},
                                boot_plan=lambda method, variant, brk=None: {"steps": [{"do": "hook", "kind": "flash", "name": "tool-a",
                                                                               "artifacts": ["flash-zip"]}]})
    seen = {}

    class Hooks:
        def run(self, kind, name, req, timeout=0, log=None, progress=None):
            seen.update(req)
            return types.SimpleNamespace(data={"flashed": []}, lines=[], code=0)

    con = FakeConsole(tmp_path)
    media = types.SimpleNamespace(profile={"images": {"tool-a-amd64": {"file": "tool", "path": "/site/.blobs/x/tool"},
                                                      "not-fetched": {"file": "other"}}})
    BootRunner("b1", FakeControl(con), FakeFastboot(con), con, FakeStore(), hooks=Hooks(), media=media) \
        .run(sdk, "download", None, lambda m: None)
    assert seen["images"] == {"tool-a-amd64": "/site/.blobs/x/tool"}
    assert seen["artifacts"] == {"flash-zip": "/out/p.zip"}


def test_preferred_gpio_numbers_are_read_however_they_are_typed():
    """`--prefer` takes what people actually write: spaces, Chinese commas, 、, ;, GPIO12, gpio_13, P15, 引脚16."""
    from core.dut.probe import pin_numbers

    for typed in ("12, 13", "12，13", "12、13", "12;13", "12 13", "GPIO12 gpio_13 P15 pin 16 引脚17",
                  "GPIO 18、GPIO_19\n20"):
        numbers = pin_numbers(typed)
        assert numbers == sorted(set(numbers)), (typed, numbers)
    assert pin_numbers("12, 13") == [12, 13]
    assert pin_numbers("GPIO 12、gpio_13; P14，引脚15") == [12, 13, 14, 15]
    assert pin_numbers("gpio_12 gpio_12") == [12]
    assert pin_numbers("") == [] and pin_numbers(None) == []


def test_prefer_named_by_gpio_number_matches_the_gpio_not_the_header_pin(tmp_path, monkeypatch):
    """`--prefer GPIO70` names the Linux GPIO (J40:26 on Com260), while `--prefer P15` / `26` names the header pin."""
    from core.dut import probe as probe_mod
    from core.dut.slots import SlotTable
    from core.dut.soc import SocFacts

    logs = tmp_path / "logs"
    logs.mkdir()
    consoles = [{"id": "s1", "kind": "serial-mux", "alias": "s1", "device": "/dev/s1", "usb_port": "p1", "busy": True}]
    slots = SlotTable(tmp_path / "slots.json", lambda: consoles, lambda a, d: None)
    slots.refresh()
    pins = [
        {"key": "J40:15", "number": 15, "target": "P15", "label": "GPIO126", "gpio": 126,
         "channel": {"mode": "gpio"}},
        {"key": "J40:26", "number": 26, "target": "P26", "label": "GPIO70", "gpio": 70,
         "channel": {"mode": "gpio"}},
        {"key": "J40:3", "number": 3, "target": "P3", "label": "GPIO83", "gpio": 83,
         "channel": {"mode": "gpio"}},
    ]
    gpio = types.SimpleNamespace(list_pins=lambda gpio_only=True: pins, resolve=lambda r: types.SimpleNamespace(key=r))
    mod = types.SimpleNamespace(
        probe_cfg={"watch_s": 0}, socs=SocFacts([]), boards={}, slots=slots,
        serial_log_dir=str(logs), hooks=types.SimpleNamespace(run=lambda *a, **k: types.SimpleNamespace(data={})),
        ctx=types.SimpleNamespace(host_id="h", service=lambda name: gpio), _event=lambda topic, **d: None)

    def order(prefer):
        return [p["target"] for p in probe_mod.Prober(mod, None, None, identify=False, default_sdks=None,
                                                       prefer=prefer).candidate_pins()]

    assert order("GPIO70")[0] == "P26"             # the Linux GPIO number, not pin 26's label
    assert order("P3")[0] == "P3"                  # a header pin
    assert order("26")[0] == "P26"                 # a bare number is a header pin
    assert order("gpio_83")[0] == "P3"
    assert order("GPIO70, GPIO83")[:2] == ["P26", "P3"]   # in the order the person named them


def test_confirm_names_the_request_and_a_repeat_is_idempotent():
    """A person clicks 「我做好了」 after bsp already saw the board arrive: the request id resolves to what it
    answered, so the click is not an error and the page can say it was already confirmed."""
    import threading

    from core.dut.records import spec_from_dict as parse_spec
    from core.dut.attention import Attention
    from core.dut.control import GpioRelayControl
    from providers.human.provider import HumanControl

    def make_control(spec, services):
        """The relay provider the record names: the human module's, or the gpio one."""
        return (HumanControl if spec.control.get("backend") in ("human", "manual") else GpioRelayControl)(spec, services)

    att = Attention()
    spec = parse_spec({"id": "slot-1", "host": "h", "board": "b", "console": {"alias": "slot-1"},
                       "fastboot": {"usb": "usb:1-1"}, "control": {"backend": "human"}})
    ctl = make_control(spec, lambda name: att)
    lines = []
    seen = {"now": None}
    t = threading.Thread(target=ctl.reset, args=(lines.append, lambda: seen["now"]))
    t.start()
    for _ in range(50):
        if att.view("slot-1"):
            break
        time.sleep(0.02)
    req = att.view("slot-1")["id"]
    seen["now"] = "the boot ROM on the console"          # the board arrives before anyone clicks
    t.join(5)
    assert not t.is_alive()

    again = att.confirm("slot-1", "clicked", request=req)
    assert again["repeat"] and again["how"] == "detected" and again["request"] == req
    # A second click on the same page button: still the same answer, never NotFound.
    assert att.confirm("slot-1", "", request=req)["repeat"]

    # An id nobody is waiting for while no ask is pending either: the click is answered as spent, not as a failure.
    spent = att.confirm("slot-1", request="nope")
    assert spent["repeat"] and spent["how"] == "gone" and spent["request"] == "nope"
    # A request with nothing pending at all is the same: a host restarted, the page still had its button.
    assert att.confirm("slot-2")["how"] == "gone"
    # A wrong id while something IS waiting is refused, and says what it waits for now.
    att.request("slot-3", "enter download mode", "please")
    with pytest.raises(NotFound) as e:
        att.confirm("slot-3", request="nope")
    assert "not waiting" in e.value.message and "boardctrl dut status" in e.value.hint


def test_confirm_without_a_request_answers_what_is_waiting_now():
    import threading

    from core.dut.records import spec_from_dict as parse_spec
    from core.dut.attention import Attention
    from core.dut.control import GpioRelayControl
    from providers.human.provider import HumanControl

    def make_control(spec, services):
        """The relay provider the record names: the human module's, or the gpio one."""
        return (HumanControl if spec.control.get("backend") in ("human", "manual") else GpioRelayControl)(spec, services)

    att = Attention()
    spec = parse_spec({"id": "slot-1", "host": "h", "board": "b", "console": {"alias": "slot-1"},
                       "fastboot": {"usb": "usb:1-1"}, "control": {"backend": "human"}})
    ctl = make_control(spec, lambda name: att)
    t = threading.Thread(target=ctl.enter_fdl, args=(lambda line: None,))
    t.start()
    for _ in range(50):
        if att.view("slot-1"):
            break
        time.sleep(0.02)
    done = att.confirm("slot-1", "pressed")
    assert done["confirmed"] == "enter download mode" and not done["repeat"] and done["request"]
    t.join(5)
    assert not t.is_alive()


def test_a_repeated_ask_supersedes_the_older_one_and_a_click_on_it_is_answered():
    """bsp asks again before a person answered (a second reset): a click on the first page button resolves to
    'superseded', not to an error, and the newer request carries its own id."""
    from core.dut.attention import Attention

    att = Attention()
    first = att.request("slot-1", "reset", "press RESET")
    second = att.request("slot-1", "reset", "press RESET")
    assert first["id"] != second["id"]
    assert att.view("slot-1")["id"] == second["id"]
    old = att.confirm("slot-1", "clicked", request=first["id"])
    assert old["repeat"] and old["how"] == "superseded" and old["request"] == first["id"]
    att.confirm("slot-1", "clicked", request=second["id"])
    after = att.confirm("slot-1", "", request=second["id"])
    assert after["repeat"] and after["how"] == "by a person"
