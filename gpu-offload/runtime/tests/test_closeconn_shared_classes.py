"""Closing a connection must not deallocate objects another live connection still uses."""

from __future__ import annotations

import threading
import uuid

from remoter import remoter


def _conn(classes: set[uuid.UUID]) -> dict:
    return {
        "key": "k",
        "conn": None,
        "fns": {},
        "classes": set(classes),
        "server": True,
        "lock": threading.Lock(),
        "alive": True,
    }


def _runtime(connections: dict[str, dict]) -> tuple[remoter.Remoter, list[uuid.UUID]]:
    runtime = remoter.Remoter.__new__(remoter.Remoter)
    runtime.connlock = threading.Lock()
    runtime.recvconn = connections
    runtime.moveMarks, runtime.moveMarksLock = {}, threading.Lock()
    cleaned: list[uuid.UUID] = []
    runtime.addClassForCleanup = cleaned.append
    runtime.stopfn = lambda *args: None
    return runtime, cleaned


def test_shared_object_survives_closing_the_creating_connection() -> None:
    shared, private = uuid.uuid4(), uuid.uuid4()
    creator = _conn({shared, private})
    user = _conn({shared})
    runtime, cleaned = _runtime({"creator": creator, "user": user})

    runtime.closeconn(None, "creator")

    assert cleaned == [private]
    assert creator["alive"] is False
    assert "creator" not in runtime.recvconn


def test_last_connection_releases_everything() -> None:
    shared = uuid.uuid4()
    runtime, cleaned = _runtime({"only": _conn({shared})})

    runtime.closeconn(None, "only")

    assert cleaned == [shared]
