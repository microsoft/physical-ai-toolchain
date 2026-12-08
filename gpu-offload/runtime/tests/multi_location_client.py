"""Client for the multi-location test: one object, created on two servers.

Creates an ``Accumulator`` configured with ``instantiateon`` (two servers),
reports which server processes answer a series of calls, then waits for the
test to kill one server and reports again.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from remoter import autoremote

RESULT_PREFIX = "MULTI_LOCATION_RESULT="
_CALLS = 40


def _answering_pids(accumulator) -> list[int]:
    return sorted({accumulator.get_created_by_pid() for _ in range(_CALLS)})


def main() -> None:
    autoremote.start(False)

    from tests import remoter_test_fixture

    accumulator = remoter_test_fixture.Accumulator(10)
    before = _answering_pids(accumulator)
    Path(os.environ["MULTI_LOCATION_READY_FILE"]).write_text("ready")

    killed = Path(os.environ["MULTI_LOCATION_KILLED_FILE"])
    deadline = time.monotonic() + 30
    while not killed.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.5)  # let the client notice the closed connection
    after = _answering_pids(accumulator)
    print(RESULT_PREFIX + json.dumps({"before": before, "after": after}), flush=True)


if __name__ == "__main__":
    main()
