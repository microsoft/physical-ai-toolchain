"""Client for the session-move test.

Loads a policy (a factory call) and a holder built around it (a constructor
taking the policy), drives both, reports through ``MOVE_LOADED_FILE``, waits for
``MOVE_GO_FILE`` (the test marks this client's connection to move in between),
then drives them again: the first call meets ``SessionMoved`` and the runtime
recreates the objects on the other server (in the background by default) and
waits for the move to settle before describing them.
"""

# cspell:ignore rmtloc

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import torch

from remoter import autoremote, remoter

RESULT_PREFIX = "MOVE_RESULT="


def _wait_for(path: Path, timeout_s: float = 120.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not path.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"{path} did not appear")
        time.sleep(0.05)


def _describe(policy, holder, child) -> dict[str, object]:
    stats = policy.get_batching_stats()
    return {
        "child_location": str(child.rmtloc_rmt0bf),
        "child_session_id": child.policy_session(),
        "child_label": child.label(),
        "policy_location": str(policy.rmtloc_rmt0bf),
        "holder_location": str(holder.rmtloc_rmt0bf),
        "server_location": stats["server_location"],
        "session_id": stats["session_id"],
        "holder_session_id": holder.policy_session(),
        "holder_label": holder.label(),
    }


def main() -> None:
    if remoter.remoter is None:
        autoremote.start(False)

    from tests.batching import fake_policy, move_fixtures

    config = fake_policy.FakePolicyConfig(n_action_steps=1, chunk_size=2)
    state = torch.full((1, 2), 3.0)
    policy = fake_policy.load_fake_policy_stub(config)
    holder = move_fixtures.HolderStub(policy=policy, label="arm-0")
    child = holder.child("arm-0b")
    policy.select_action({fake_policy.STATE_KEY: state.clone(), "task": "move"})
    before = _describe(policy, holder, child)
    Path(os.environ["MOVE_LOADED_FILE"]).write_text(json.dumps(before), encoding="utf-8")
    _wait_for(Path(os.environ["MOVE_GO_FILE"]))

    # the first call after the mark meets SessionMoved: by default the old server serves
    # it and the objects move in the background; with REMOTER_MOVE_IN_BACKGROUND=0 they
    # move first and the call is repeated on the new server
    action = policy.select_action({fake_policy.STATE_KEY: state.clone(), "task": "move"})
    deadline = time.monotonic() + 60
    while remoter.remoter.backgroundMoves:
        if time.monotonic() > deadline:
            raise TimeoutError("the background move did not finish")
        time.sleep(0.05)
    after = _describe(policy, holder, child)
    result = {"before": before, "after": after, "action_shape": list(action.shape)}
    Path(os.environ["MOVE_DONE_FILE"]).write_text(json.dumps(result), encoding="utf-8")
    _wait_for(Path(os.environ["MOVE_STOP_FILE"]))
    print(f"{RESULT_PREFIX}{json.dumps(result, sort_keys=True)}", flush=True)


if __name__ == "__main__":
    main()
