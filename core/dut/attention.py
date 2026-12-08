"""Requests for a person to act on a board, and their confirmations (one per DUT).

A module that waits for a person publishes an `Attention` as the host's `dut_attention` service; the DUT manager
asks and confirms. Every request has an id that travels with it (page, CLI, `attention` event). A confirmation names
the request it answers: the same id twice is idempotent — a person clicking 「我做好了」 after the host already saw the
board arrive is told it was confirmed, not that nothing was waiting. A confirmation without an id answers whatever
is waiting for that DUT now. Answered requests are kept (bounded) so a late or repeated confirmation still
resolves to what it answered; one that arrives for an ask no longer pending at all (a host that restarted since) is
answered as spent, never as a failure — the person did what was asked.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Callable

from core.errors import NotFound


class Attention:
    HISTORY = 32

    def __init__(self, publish: Callable[..., None] = lambda *a, **k: None):
        self._pending: dict[str, dict[str, Any]] = {}
        self._answered: dict[str, dict[str, dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._publish = publish

    def request(self, dut: str, action: str, message: str) -> dict[str, Any]:
        ev = threading.Event()
        req = {"id": uuid.uuid4().hex[:12], "action": action, "message": message, "since": time.time(), "event": ev}
        with self._lock:
            older = self._pending.get(dut)
            if older and older["id"] != req["id"]:
                # Asked again before the first was answered: the older request answers as superseded, never NotFound.
                self._answered.setdefault(dut, {})[older["id"]] = {
                    "dut": dut, "request": older["id"], "confirmed": older["action"],
                    "waited_s": round(time.time() - older["since"], 1), "repeat": False, "how": "superseded"}
                self._trim(dut)
            self._pending[dut] = req
        self._publish("attention", dut=dut, id=req["id"], action=action, message=message)
        return req

    def confirm(self, dut: str, note: str = "", request: str | None = None) -> dict[str, Any]:
        with self._lock:
            p = self._pending.get(dut)
            # A click that arrives after the ask already ended is the normal case, not an error: the wait it answers
            # may have ended just before (the board arrived on its own, a person clicked twice, the host restarted),
            # and the page that drew the button cannot know. It is answered as a spent ask — `repeat` with the reason,
            # and the request id it answered — so a person is told what happened instead of a failure for doing the
            # right thing. A wrong id when something IS waiting is still refused, with what it is.
            if request:
                done = self._answered.get(dut, {}).get(request)
                if done:
                    return {**done, "repeat": True}
                if not p:
                    return self._spent(dut, request, "gone")
                if p["id"] != request:
                    raise NotFound(f"{dut}: request {request} is not waiting for a person",
                                   hint=f"request {p['id']} is what {dut} waits for now; "
                                        "`boardctrl dut status` shows it")
            if not p:
                return self._spent(dut, None, "gone")
            result = {"dut": dut, "request": p["id"], "confirmed": p["action"],
                      "waited_s": round(time.time() - p["since"], 1), "repeat": False, "how": "by a person"}
            self._answered.setdefault(dut, {})[p["id"]] = result
            self._trim(dut)
        p["note"] = note
        p["event"].set()
        self._publish("attention.confirmed", dut=dut, id=p["id"], action=p["action"], note=note)
        return result

    def _spent(self, dut: str, request: str | None, how: str) -> dict[str, Any]:
        """A confirmation for an ask that is no longer pending and was not kept as answered (a host that restarted, an
        ask asked before this host's memory of answered ones): said plainly, and not a failure."""
        return {"dut": dut, "request": request, "confirmed": None, "waited_s": None, "repeat": True, "how": how}

    def clear(self, dut: str, ev: threading.Event) -> None:
        with self._lock:
            if self._pending.get(dut, {}).get("event") is ev:
                del self._pending[dut]

    def detected(self, dut: str, req: dict[str, Any], evidence: str) -> dict[str, Any]:
        """The board showed the requested state on its own: the request is answered without a person."""
        return self._answer(dut, req, "detected", evidence)

    def expired(self, dut: str, req: dict[str, Any]) -> dict[str, Any]:
        """Nobody acted in time: kept so a late confirmation says the wait ended instead of 'nothing waiting'."""
        return self._answer(dut, req, "expired")

    def _answer(self, dut: str, req: dict[str, Any], how: str, evidence: str | None = None) -> dict[str, Any]:
        result = {"dut": dut, "request": req["id"], "confirmed": req["action"],
                  "waited_s": round(time.time() - req["since"], 1), "repeat": False, "how": how,
                  **({"evidence": evidence} if evidence else {})}
        with self._lock:
            self._answered.setdefault(dut, {})[req["id"]] = result
            self._trim(dut)
        return result

    def view(self, dut: str) -> dict[str, Any] | None:
        p = self._pending.get(dut)
        return {k: p[k] for k in ("id", "action", "message")} | {"waiting_s": round(time.time() - p["since"])} if p else None

    def _trim(self, dut: str) -> None:
        kept = self._answered.get(dut) or {}
        for stale in list(kept)[:-self.HISTORY]:
            del kept[stale]
