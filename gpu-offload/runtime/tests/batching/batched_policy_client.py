"""Client process for the batched policy remoter test.

Three threads stand in for three robots. Each loads a policy through the
client-facing stub loader, drives ``select_action`` with a distinct state, and
checks every action. The server executes ``batched_policy.BatchedPolicy`` via
the ``stubs`` mapping in the generated ``remote.yaml``.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import torch

from remoter import autoremote, remoter

RESULT_PREFIX = "BATCHED_POLICY_RESULT="
CALLS_PER_SESSION = 20
SESSIONS = 3


def main() -> None:
    # a site hook may already have started the runtime; a second start would
    # re-decorate classes after the callable policy is frozen
    if remoter.remoter is None:
        autoremote.start(False)

    from tests.batching import fake_policy

    config = fake_policy.FakePolicyConfig(n_action_steps=1, chunk_size=2, predict_delay_s=0.005)
    barrier = threading.Barrier(SESSIONS)

    def drive(index: int) -> dict[str, object]:
        policy = fake_policy.load_fake_policy_stub(config)
        policy = policy.to("cpu")
        policy.eval()
        state = torch.full((1, 2), float(index + 1))
        barrier.wait()
        correct = True
        for call in range(CALLS_PER_SESSION):
            action = policy.select_action({fake_policy.STATE_KEY: state.clone(), "task": "stack"})
            expected = fake_policy.expected_action(state, call, config.n_action_steps)
            correct = correct and torch.equal(action.cpu(), expected)
        policy.reset()
        return {
            "proxy_type": type(policy).__name__,
            "session_id": policy.get_batching_stats()["session_id"],
            "correct": correct,
            "policy": policy,
        }

    with ThreadPoolExecutor(max_workers=SESSIONS) as executor:
        outcomes = list(executor.map(drive, range(SESSIONS)))

    # every session has returned, so the shared scheduler has seen all requests
    stats = outcomes[0]["policy"].get_batching_stats()
    result = {
        "proxy_types": sorted({outcome["proxy_type"] for outcome in outcomes}),
        "session_ids": sorted(outcome["session_id"] for outcome in outcomes),
        "all_correct": all(outcome["correct"] for outcome in outcomes),
        "requests": stats["requests"],
        "batch_sizes": stats["batch_sizes"],
        "max_batch_seen": max(int(size) for size in stats["batch_sizes"]),
    }
    print(f"{RESULT_PREFIX}{json.dumps(result, sort_keys=True)}", flush=True)


if __name__ == "__main__":
    main()
