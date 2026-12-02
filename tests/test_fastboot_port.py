"""The fastboot client finds the board again when the link switches its speed.

A board whose fastboot asks for super-speed re-enumerates on the USB 3 half of its own connector: the bus number
changes (the root hub does), the port numbers below it do not. The client is bound to one board, not one path.
"""
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from providers.fastboot.cli import Fastboot  # noqa: E402


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A fake `fastboot devices -l` (the text is what the client parses) and a sysfs root hub tree:
    usb1 and usb2 are the two halves of one controller (same parent), usb3 another controller."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    lines = tmp_path / "devices.txt"
    fb = tmp_path / "fastboot"
    fb.write_text(f'#!/bin/sh\n[ "$1" = devices ] && cat "{lines}"\n')
    fb.chmod(0o755)
    dev = tmp_path / "usb-devices"
    for hub, parent in (("usb1", "0000:00:14.0"), ("usb2", "0000:00:14.0"), ("usb3", "0000:00:15.0")):
        d = dev / parent / hub
        d.mkdir(parents=True)
        # /sys/bus/usb/devices/usbN is a link to the root hub under its controller; its parent is the controller.
        (dev / hub).symlink_to(dev / parent / hub, target_is_directory=True)
    return lines, dev, fb


def _lines(text):
    return lambda: text


def test_a_board_on_its_peer_path_is_the_same_board(host):
    lines, root_hubs, binary = host
    lines.write_text("ABC123\tAndroid Fastboot\n usb:2-1.4\n")
    fb = Fastboot("usb:1-1.4", str(binary), root_hubs=root_hubs)
    st = fb.state()
    assert st["usb"] == "usb:2-1.4" and st["product"] == "Android Fastboot"
    assert fb.usb == "usb:2-1.4"                    # the client follows it: every verb goes to the board


def test_the_path_wins_and_nothing_else_is_taken(host, tmp_path):
    lines, root_hubs, binary = host
    lines.write_text("ABC123\tAndroid Fastboot\n usb:1-1.4\n"
                     "XYZ\tU-Boot\n usb:3-1.4\n")             # another board, on another controller, same ports
    fb = Fastboot("usb:1-1.4", str(binary), root_hubs=root_hubs)
    assert fb.state()["usb"] == "usb:1-1.4"
    lines.write_text("XYZ\tU-Boot\n usb:3-1.4\n")             # ours is gone; the neighbour must not be taken
    assert fb.state() is None and fb.usb == "usb:1-1.4"


def test_a_different_port_on_the_peer_bus_is_not_the_board(host):
    lines, root_hubs, binary = host
    lines.write_text("OTHER\tAndroid Fastboot\n usb:2-1.5\n")   # its neighbour on the same hub
    assert Fastboot("usb:1-1.4", str(binary), root_hubs=root_hubs).state() is None


def test_without_sysfs_only_the_path_counts(tmp_path):
    lines = tmp_path / "d.txt"
    lines.write_text("ABC\tAndroid Fastboot\n usb:2-1.4\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fb = tmp_path / "fastboot"
    fb.write_text(f'#!/bin/sh\n[ "$1" = devices ] && cat "{lines}"\n')
    fb.chmod(0o755)
    fbc = Fastboot("usb:1-1.4", root_hubs=tmp_path / "nonexistent")
    fbc.binary = str(fb)
    assert fbc.state() is None


def test_a_path_without_a_bus_is_never_moved(tmp_path):
    lines = tmp_path / "d.txt"
    lines.write_text("ABC\tAndroid Fastboot\n usb:2-1.4\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fb = tmp_path / "fastboot"
    fb.write_text(f'#!/bin/sh\n[ "$1" = devices ] && cat "{lines}"\n')
    fb.chmod(0o755)
    fbc = Fastboot("UNKNOWN", root_hubs=tmp_path)
    fbc.binary = str(fb)
    assert fbc.state() is None and fbc.usb == "UNKNOWN"
