"""Client processes for the session-cap cascade test.

Two roles share this script, selected with ``CASCADE_ROLE``:

* ``holder`` loads one policy, which lands on the first server and fills its
  cap of one session, then keeps the session alive until ``CASCADE_STOP_FILE``
  appears.
* ``prober`` loads a policy after the first server is full. The load must
  cascade to the second server and come back as a proxy that points there. The
  prober drives it, confirms that a further load fails with a capacity error
  once every server is full, reports through ``CASCADE_READY_FILE``, waits for
  ``CASCADE_GO_FILE`` (the test kills the first server in between), and then
  drives the session again to prove it never depended on the first server.
"""

# cspell:ignore rmtloc

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import torch

from remoter import autoremote, remoter

RESULT_PREFIX = "CASCADE_RESULT="
CALLS = 6


def _wait_for(path: Path, timeout_s: float = 60.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not path.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"{path} did not appear")
        time.sleep(0.05)


def _drive(policy, state: torch.Tensor, config, start: int) -> bool:
    from tests.batching import fake_policy

    correct = True
    for call in range(start, start + CALLS):
        action = policy.select_action({fake_policy.STATE_KEY: state.clone(), "task": "cascade"})
        correct = correct and torch.equal(action.cpu(), fake_policy.expected_action(state, call, config.n_action_steps))
    return correct


def _describe(policy) -> dict[str, object]:
    stats = policy.get_batching_stats()
    return {
        "proxy_location": str(policy.rmtloc_rmt0bf),
        "server_location": stats["server_location"],
        "session_id": stats["session_id"],
        "sessions_on_server": stats["sessions_on_server"],
    }


def main() -> None:
    if remoter.remoter is None:
        autoremote.start(False)

    from tests.batching import fake_policy

    role = os.environ["CASCADE_ROLE"]
    config = fake_policy.FakePolicyConfig(n_action_steps=1, chunk_size=2)
    state = torch.full((1, 2), 2.0 if role == "holder" else 5.0)

    policy = fake_policy.load_fake_policy_stub(config)
    policy = policy.to("cpu")
    policy.eval()
    result: dict[str, object] = {"role": role, **_describe(policy)}
    result["correct"] = _drive(policy, state, config, 0)

    if role == "holder":
        Path(os.environ["CASCADE_LOADED_FILE"]).write_text(json.dumps(result), encoding="utf-8")
        _wait_for(Path(os.environ["CASCADE_STOP_FILE"]), timeout_s=300.0)
        print(f"{RESULT_PREFIX}{json.dumps(result, sort_keys=True)}", flush=True)
        return

    # every server now holds one session, so one more load must fail everywhere
    try:
        fake_policy.load_fake_policy_stub(config)
        result["third_load_error"] = None
    except remoter.RemoteExecutionError as error:
        result["third_load_error"] = type(error).__name__ + ": " + str(error).splitlines()[0]

    Path(os.environ["CASCADE_READY_FILE"]).write_text(json.dumps(result), encoding="utf-8")
    _wait_for(Path(os.environ["CASCADE_GO_FILE"]), timeout_s=300.0)

    # the test has stopped the first server; the cascaded session lives on the second
    result["after_first_server_stopped"] = _drive(policy, state, config, CALLS)
    result["stats_after"] = _describe(policy)
    print(f"{RESULT_PREFIX}{json.dumps(result, sort_keys=True)}", flush=True)


if __name__ == "__main__":
    main()
