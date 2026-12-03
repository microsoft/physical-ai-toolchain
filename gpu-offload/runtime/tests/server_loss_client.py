"""Client for the server-loss test: a call is in flight when its server dies.

Creates a remote ``Session``, reports through ``SERVER_LOSS_LOADED_FILE`` that it
exists, then calls ``Session.wait``, which the server holds for a minute. The
test kills the server meanwhile. That call must end with ``ServerLostError``
quickly, and the next call on the same object must fail at once.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from remoter import autoremote

RESULT_PREFIX = "SERVER_LOSS_RESULT="


def _attempt(call) -> dict[str, object]:
    started = time.monotonic()
    try:
        value = call()
    except Exception as exc:
        return {
            "type": type(exc).__name__,
            "message": str(exc).splitlines()[0][:200],
            "seconds": round(time.monotonic() - started, 3),
        }
    return {"type": None, "value": value, "seconds": round(time.monotonic() - started, 3)}


def main() -> None:
    autoremote.start(False)

    from tests import server_loss_fixture

    session = server_loss_fixture.Session(1)
    session.add(1)
    Path(os.environ["SERVER_LOSS_LOADED_FILE"]).write_text(json.dumps({"location": str(session.rmtloc_rmt0bf)}))

    in_flight = _attempt(lambda: session.wait(60))
    next_call = _attempt(lambda: session.add(1))
    print(RESULT_PREFIX + json.dumps({"in_flight": in_flight, "next_call": next_call}, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
