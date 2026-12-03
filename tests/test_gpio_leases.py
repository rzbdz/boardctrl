"""A board's own control lines belong to whoever holds its board's lease (docs/architecture.md, "Resources").

The host token lets any client reach the host; it says nothing about which board. So the gpio service keeps the
lines a board's own aliases point at to that board's lease holder, and lets a board nobody holds be set up — that is
how a board is tested before it is registered. A call made inside the board's own control path (`dut reset`,
`dut boot`) has checked the lease already and is let through.
"""

import pytest

from core import caller
from core.dut.leases import LeaseManager
from core.errors import Forbidden


@pytest.fixture
def leases(tmp_path):
    return LeaseManager(tmp_path / "leases.json")


@pytest.fixture
def guarded(make_service, leases):
    def make(**kw):
        kw.setdefault("leases", lambda: leases)
        # P11 is a button and P13 a relay on the example header: the two kinds a board's control lines are.
        kw.setdefault("baseline", {"P11": {"mode": "button"}, "P13": {"mode": "relay", "active_low": True}})
        # The lines two boards own, as the DUT manager registers them when it sets a board up (before anybody may
        # hold the boards: a line's own board is not yet free to refuse being bound).
        base = kw.pop("baseline_aliases", {"DUT7/reset": "P11", "OTHER/power": "P13"})
        svc = make_service(**kw)
        with caller.for_board(["DUT7", "OTHER"]):
            for name, pin in base.items():
                tags = ",".join(["dut", name.split("/")[0], name.split("/", 1)[1]])
                svc.alias_add(name, pin, tags=tags, owner="dut")
        return svc
    return make


def test_a_boards_line_is_free_while_nobody_holds_the_board(guarded):
    guarded().switch("DUT7/reset", "press")


def test_another_boards_lines_stay_drivable(guarded, leases):
    """One lab's boards share a header: holding one must not keep the others' lines from being worked."""
    svc = guarded()
    token = leases.acquire("DUT7", "alice", 600)["token"]
    with caller.presenting(caller.presented_from(token)):
        svc.switch("DUT7/reset", "press")              # her own board
    svc.switch("OTHER/power", "on")                    # a board nobody holds: usable from the page
    with caller.presenting(caller.presented_from("")):
        with pytest.raises(Forbidden) as e:
            svc.switch("DUT7/reset", "release")
        assert "alice" in e.value.message and "DUT7" in e.value.message
        with pytest.raises(Forbidden):
            svc.pulse("DUT7/reset", 5)


def test_the_lease_token_lets_its_holder_change_the_line(guarded, leases):
    svc = guarded()
    token = leases.acquire("DUT7", "alice", 600)["token"]
    with caller.presenting(caller.presented_from(token)):
        assert svc.switch("DUT7/reset", "press")["state"] == "pressed"
    with caller.presenting(caller.presented_from(f"other {token}")):
        assert svc.switch("DUT7/reset", "release")["state"] == "released"


def test_a_boards_own_control_path_is_let_through(guarded, leases):
    """`dut reset` checked the lease before it drives the line; the same call made for another board is not."""
    svc = guarded()
    leases.acquire("DUT7", "alice", 600)
    with caller.for_board("DUT7"):
        svc.switch("DUT7/reset", "press")
    with caller.for_board("OTHER"):
        with pytest.raises(Forbidden):
            svc.switch("DUT7/reset", "press")


def test_configuring_and_unbinding_a_held_line_need_its_lease(guarded, leases):
    svc = guarded()
    token = leases.acquire("DUT7", "alice", 600)["token"]
    with caller.presenting(caller.presented_from("")):
        with pytest.raises(Forbidden):
            svc.configure("DUT7/reset", {"mode": "gpio"})    # another mode on her line
        with pytest.raises(Forbidden):
            svc.alias_add("DUT7/fdl", "P11")                 # binding her line under another name
        with pytest.raises(Forbidden):
            svc.free("DUT7/reset")                            # handing her line back
        with pytest.raises(Forbidden):
            svc.alias_delete("DUT7", prefix=True)             # taking her lines' names away
        assert "DUT7/reset" in svc.get("P11")["aliases"]
    with caller.presenting(caller.presented_from(token)):
        svc.configure("DUT7/reset", {"mode": "gpio"})


def test_a_renamed_board_is_new_until_its_own_setup_says_so(guarded, leases):
    """A rename drops the lease and re-points the aliases under the new id; until it has, the old id's lines are still
    that board's, and its own setup (for either id) is the path that moves them."""
    svc = guarded()
    leases.acquire("DUT7", "alice", 600)
    with caller.presenting(caller.presented_from("")):    # no request: the page's path
        with pytest.raises(Forbidden):
            svc.switch("DUT7/reset", "press")             # nobody holds the new name, and the line is the board's
    token = leases.acquire("NEW", "alice", 600)["token"]
    with caller.presenting(caller.presented_from("")):
        with pytest.raises(Forbidden):
            svc.switch("DUT7/reset", "press")             # holding the new name does not open the old one's line yet
    with caller.for_board(["DUT7", "NEW"]):
        svc.alias_delete("DUT7", prefix=True)             # the board's own setup takes its old names down
        svc.alias_add("NEW/reset", "P11", tags="dut,NEW,reset", owner="dut")
    with caller.presenting(caller.presented_from("")):
        with pytest.raises(Forbidden):
            svc.switch("NEW/reset", "press")              # now the new board's line: the page holds nothing
    with caller.presenting(caller.presented_from(token)):
        svc.switch("NEW/reset", "press")                  # the lease boardd holds for it opens it
