"""Who is asking the host to change something.

A host's service may be driven by a request from outside (the page, the CLI, boardd) or by the host itself (a
provider driving a board's line, a job following a boot). The distinction is what a lease check needs: a board's
own control path has already checked the board's lease where the board was used, while a request from outside must
present the lease token of any board whose lines it changes — the host token alone is shared by everyone who can
reach the host, so it says nothing about who holds a board.

The HTTP frontend tells every request what it presented (`X-Boardctrl-Lease`: the lease tokens, separated by
spaces or commas; none when the header is absent). With the middleware in `frontends/server/app.py` every request
is a caller from outside — an empty set when it named no token — while a call the host makes itself has
`presented() is None`. A provider that drives a board's own lines says so with `for_board()`, naming the board whose
lease it already checked.
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Iterable, Iterator

# The header a request names lease tokens in: boardd fills it from the leases it holds, the CLI from the tokens
# `dut acquire` remembered, a person from `--lease`/BOARDCTRL_LEASE.
PRESENTED = "x-boardctrl-lease"

_presented: contextvars.ContextVar[frozenset[str] | None] = contextvars.ContextVar(
    "boardctrl_presented_leases", default=None)
_acting: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar("boardctrl_acting_for", default=frozenset())


def presented() -> frozenset[str] | None:
    """The lease tokens the caller presented; None for a call made inside the host, which has no HTTP request."""
    return _presented.get()


def presented_from(value: str | None) -> frozenset[str]:
    """A header's tokens (spaces or commas); blank and over-long values are ignored, never an error."""
    return frozenset(token for token in (value or "").replace(",", " ").split() if 0 < len(token) <= 128)


def calling(tokens: frozenset[str]) -> contextvars.Token:
    """Make `tokens` what the caller presents from here on; `_presented.reset(token)` puts back what it was."""
    return _presented.set(tokens)


@contextmanager
def presenting(tokens: frozenset[str]) -> Iterator[None]:
    """Present `tokens` for the rest of this block (a host-side caller standing in for a request)."""
    token = _presented.set(tokens)
    try:
        yield
    finally:
        _presented.reset(token)


@contextmanager
def for_board(boards: str | Iterable[str]) -> Iterator[None]:
    """Act for a board, whose own control path has already checked its lease (`dut reset`, `dut boot`, `dut set`)."""
    token = _acting.set(_acting.get() | ({boards} if isinstance(boards, str) else set(boards)))
    try:
        yield
    finally:
        _acting.reset(token)


def acting_for(boards: Iterable[str]) -> bool:
    """Whether this call is one of these boards' own control path."""
    here = _acting.get()
    return any(board in here for board in boards)
