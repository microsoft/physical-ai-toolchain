"""Client for the server-loss test: drive a session until its server disappears.

Loads one policy session, reports that it is running through
``SERVER_LOSS_LOADED_FILE``, then calls ``select_action`` in a loop. The test
kills the server meanwhile. The loop must end with an exception, quickly, and
the exception must identify a lost server rather than a policy error.
"""

# cspell:ignore rmtloc

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import torch

from remoter import autoremote, remoter

RESULT_PREFIX = "SERVER_LOSS_RESULT="


def main() -> None:
    if remoter.remoter is None:
        autoremote.start(False)

    from tests.batching import fake_policy

    config = fake_policy.FakePolicyConfig(n_action_steps=1, chunk_size=2)
    state = torch.full((1, 2), 3.0)
    policy = fake_policy.load_fake_policy_stub(config)
    policy = policy.to("cpu")
    policy.eval()

    calls = 0
    observation = {fake_policy.STATE_KEY: state.clone(), "task": "server-loss"}
    policy.select_action(observation)
    calls += 1
    Path(os.environ["SERVER_LOSS_LOADED_FILE"]).write_text(json.dumps({"location": str(policy.rmtloc_rmt0bf)}))

    deadline = time.monotonic() + float(os.environ.get("SERVER_LOSS_MAX_SECONDS", "60"))
    error: dict[str, object] | None = None
    first_failure_at = None
    while time.monotonic() < deadline:
        try:
            policy.select_action(observation)
            calls += 1
        except Exception as exc:
            first_failure_at = time.monotonic()
            error = {"type": type(exc).__name__, "message": str(exc).splitlines()[0][:200]}
            break
        time.sleep(0.05)

    # a second call must fail immediately too, not hang or silently succeed
    second: dict[str, object] | None = None
    if error is not None:
        started = time.monotonic()
        try:
            policy.select_action(observation)
        except Exception as exc:
            second = {"type": type(exc).__name__, "seconds": round(time.monotonic() - started, 3)}

    print(
        RESULT_PREFIX
        + json.dumps(
            {
                "calls_before_failure": calls,
                "error": error,
                "second_call": second,
                "failed_at": first_failure_at,
            },
            sort_keys=True,
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
