"""Live batched sessions in this server process."""

from __future__ import annotations

import threading
import weakref
from typing import Any

# 0 disables the cap; otherwise loads beyond this many live sessions cascade to a sibling
MAX_SESSIONS_ENV = "BATCHED_POLICY_MAX_SESSIONS"

_SESSIONS: weakref.WeakSet[Any] = weakref.WeakSet()
SESSIONS_LOCK = threading.Lock()
# loads that passed the cap check but are still building their session
_reserved_sessions = 0


class SessionCapacityError(RuntimeError):
    """Every reachable server is at its session cap."""


def register_session(session: Any) -> None:
    """Count ``session`` as live until it is garbage collected."""
    _SESSIONS.add(session)


def is_session(obj: Any) -> bool:
    """Whether ``obj`` is a live batched session of this process."""
    try:
        return obj in _SESSIONS
    except TypeError:  # not weakly referenceable, so never registered
        return False


def session_count() -> int:
    """Live sessions in this process; sessions the runtime released leave the set on collection."""
    return len(_SESSIONS)


def reserved_sessions() -> int:
    return _reserved_sessions


def try_reserve_session(cap: int) -> bool:
    """Reserve a slot under ``cap`` before a possibly minutes-long model load.

    Racing loads would otherwise all pass the cap check and overfill the server.
    Release the slot with :func:`release_reservation` once the session exists.
    """
    global _reserved_sessions
    with SESSIONS_LOCK:
        if session_count() + _reserved_sessions >= cap:
            return False
        _reserved_sessions += 1
        return True


def release_reservation() -> None:
    global _reserved_sessions
    with SESSIONS_LOCK:
        _reserved_sessions -= 1
