"""The host's `fastboot` CLI, bound to one USB path (multi-DUT safe: always `-s usb:<path>`)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

from core import proc
from core.errors import HardwareError, HardwareTimeout
from core.dut.contracts import DownloadPort, Log


def _run(argv: list[str], timeout: float):
    """Run fastboot in its own process group: a timeout or the job's cancel stops it (and what it started)."""
    try:
        return proc.run(argv, timeout=timeout)
    except proc.TimedOut:
        raise HardwareTimeout(f"`{' '.join(argv[:4])} ...` timed out after {timeout:g}s") from None
    except FileNotFoundError:
        raise HardwareError(f"{argv[0]} not found on this host",
                            hint="install it or set its path in the host config") from None


class Fastboot:
    """fastboot CLI bound to one board on the host's bus (multi-DUT safe: always `-s usb:<path>`).

    The board can re-enumerate on another path: when its fastboot asks for super-speed, U-Boot's gadget comes back on
    the USB 3 half of the same root hub (a new bus number, the same port numbers below it). The download gadget of
    one physical connector is never on two paths at once, so the board is found on its own path or its connector's
    peer path, and `usb` follows it."""

    USB_DEVICES = Path("/sys/bus/usb/devices")

    def __init__(self, usb: str, binary: str = "fastboot", root_hubs: Path | None = None):
        self.usb = usb
        self.binary = binary
        self.root_hubs = root_hubs or self.USB_DEVICES

    def devices(self) -> list[dict[str, str]]:
        r = _run([self.binary, "devices", "-l"], 10)
        out, entries, cur = (r.stdout + r.stderr).splitlines(), [], None
        for line in out:
            if not line.strip():
                continue
            if line.startswith(" ") and cur is not None and "usb:" in line:
                cur["usb"] = line.strip().split()[0]
                continue
            parts = line.split(None, 1)
            cur = {"serial": parts[0], "product": parts[1].strip() if len(parts) > 1 else "", "usb": ""}
            m = re.search(r"(usb:\S+)", line)
            if m:
                cur["usb"] = m.group(1)
            entries.append(cur)
        return entries

    def state(self) -> dict[str, str] | None:
        """This DUT's fastboot entry, or None if it is not on the bus.

        The path first; then the peer path of the same connector (the USB 3 half of its root hub, see `peer_bus`),
        which is where a board lands after its fastboot switched the link to super-speed. The board keeps no port of
        its own in between: only U-Boot's gadget is there, and it is the same board. A device on the peer path that
        belongs to another DUT's connector is never taken — the path numbers below the bus must be the same, and no
        other board may be recorded there (`usb:` paths of other boards are the caller's to refuse)."""
        seen = self.devices()
        exact = next((d for d in seen if d["usb"] == self.usb), None)
        if exact:
            return exact
        peer = self.peer_bus()
        if peer is None:
            return None
        for d in seen:
            if d["usb"] == f"usb:{peer}-{self.port_chain}":
                self.usb = d["usb"]
                return d
        return None

    @property
    def port_chain(self) -> str:
        """The port numbers below the bus of this board's path (`1.4` for `usb:4-1.4`), "" when the path has none."""
        m = re.fullmatch(r"(?:usb:)?\d+-(.+)", self.usb or "")
        return m.group(1) if m else ""

    def peer_bus(self) -> int | None:
        """The bus of this board's USB 2.0/3.0 peer root hub, or None when it cannot be told.

        A single xHCI controller exposes a USB 2 and a USB 3 root hub under the same parent device
        (`/sys/bus/usb/devices/usb4` and `usb5` are both children of one `xhci-hcd`); a gadget that switches its link
        speed re-enumerates on the other one, at the same port numbers. Nothing but the root hub whose parent is the
        same counts: two numbers that do not share a controller are two different ports."""
        m = re.fullmatch(r"(?:usb:)?(\d+)-.+", self.usb or "")
        if not m:
            return None
        try:
            mine = (self.root_hubs / f"usb{m.group(1)}").resolve().parent
        except OSError:
            return None
        for hub in sorted(self.root_hubs.glob("usb*")):
            if not hub.name[3:].isdigit() or hub.name == f"usb{m.group(1)}":
                continue
            try:
                if hub.resolve().parent == mine:
                    return int(hub.name[3:])
            except OSError:
                continue
        return None

    def cmd(self, *args: str, timeout: float = 120) -> str:
        r = _run([self.binary, "-s", self.usb, *args], timeout)
        out = (r.stdout + r.stderr).strip()   # fastboot reports on stderr
        if r.returncode != 0 or "FAILED" in out:
            raise HardwareError(f"fastboot {' '.join(args)} failed: {out[-300:]}",
                                hint="check `boardctrl dut status` (is the board in the expected stage?)")
        return out

    def getvar(self, name: str) -> str:
        out = self.cmd("getvar", name, timeout=15)
        m = re.search(rf"^{re.escape(name)}:\s*(.*)$", out, re.M)
        return m.group(1).strip() if m else out


# serial-mux's log lines start with the time they were read
_STAMP = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]")





class FastbootDownload(DownloadPort):
    """The `download` role over the host's fastboot: stage a file into RAM, flash a partition, report the port."""

    provider_name = "fastboot"

    def __init__(self, spec, config=None, binary: str = "fastboot"):
        super().__init__(spec, config)
        self.fb = Fastboot(str(self.config.get("usb") or getattr(spec, "usb", "") or ""), binary)

    # Where Linux keeps each USB device's own number (the fastboot's own default): read at each ask, so a test, or a
    # host whose bus is somewhere else, points it elsewhere after the port was made. The path's directory holds `devnum`.
    USB_DEVICES = Fastboot.USB_DEVICES

    @property
    def usb(self) -> str:
        return self.fb.usb

    @property
    def binary(self) -> str:
        return self.fb.binary

    def state(self):
        return self.fb.state()

    def enumeration(self) -> str | None:
        port = self.fb.usb[4:] if self.fb.usb.startswith("usb:") else ""
        if not port:
            return None
        try:
            return (Path(self.USB_DEVICES) / port / "devnum").read_text().strip() or None
        except OSError:
            return None

    def cmd(self, *args: str, timeout: float = 120) -> str:
        return self.fb.cmd(*args, timeout=timeout)

    def getvar(self, name: str) -> str:
        return self.fb.getvar(name)
