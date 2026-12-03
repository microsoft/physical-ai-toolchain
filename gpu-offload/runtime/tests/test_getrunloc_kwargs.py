"""getrunloc must honor located proxies passed as keyword arguments."""

from __future__ import annotations

import threading

from remoter import remoter


class _LocatedProxy:
    def __init__(self, loc: str) -> None:
        self.rmtloc_rmt0bf = loc
        self.rmtowner_rmt0bf = False


def _runtime() -> remoter.Remoter:
    runtime = remoter.Remoter.__new__(remoter.Remoter)
    runtime.runloc = {"task": {"choices": ["10.0.0.1:30001", "10.0.0.2:30001"], "weights": [1.0, 1.0]}}
    runtime.loclock = threading.Lock()
    runtime.fixedrmtloc = None
    return runtime


def test_keyword_proxy_pins_the_call_to_its_server() -> None:
    runtime = _runtime()
    loc, _ = runtime.getrunloc(
        "task", None, "mod//build_engine", located_kwargs={"policy": _LocatedProxy("tcp://10.0.0.2:30001")}
    )
    assert loc == "tcp://10.0.0.2:30001"


def test_positional_proxy_still_wins() -> None:
    runtime = _runtime()
    loc, _ = runtime.getrunloc(
        "task", None, "mod//build_engine", _LocatedProxy("tcp://10.0.0.1:30001"), located_kwargs={"other": object()}
    )
    assert loc == "tcp://10.0.0.1:30001"


def test_failed_proxy_raises_server_lost_error() -> None:
    import uuid

    class _FailedProxy:
        uuid_rmt0bf = uuid.uuid4()
        failed_rmt0bf = True
        rmtowner_rmt0bf = False

    runtime = _runtime()
    try:
        runtime.getrunloc("task", "mod/Cls", "mod/Cls/method", _FailedProxy())
    except remoter.ServerLostError:
        pass
    else:
        raise AssertionError("a proxy whose server connection was lost must raise ServerLostError")
