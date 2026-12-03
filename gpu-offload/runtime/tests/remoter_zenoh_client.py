"""Client for the Zenoh end-to-end test: calls reach their server only through Zenoh."""

from __future__ import annotations

import json
import os

from remoter import autoremote

RESULT_PREFIX = "REMOTER_ZENOH_RESULT="


def main() -> None:
    autoremote.start(False)

    from tests import remoter_test_fixture

    accumulator = remoter_test_fixture.Accumulator(10)
    result = {
        "location": str(accumulator.rmtloc_rmt0bf),
        "added": accumulator.add(5),
        "value": accumulator.get_value(),
        "server_pid": accumulator.get_created_by_pid(),
        "client_pid": os.getpid(),
    }
    print(RESULT_PREFIX + json.dumps(result, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
