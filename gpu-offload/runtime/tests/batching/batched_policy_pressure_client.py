"""Client for the pressure-cascade test: load one session and report where it landed."""

# cspell:ignore rmtloc

from __future__ import annotations

import json

import torch

from remoter import autoremote, remoter

RESULT_PREFIX = "PRESSURE_RESULT="


def main() -> None:
    if remoter.remoter is None:
        autoremote.start(False)

    from tests.batching import fake_policy

    config = fake_policy.FakePolicyConfig(n_action_steps=1, chunk_size=2)
    policy = fake_policy.load_fake_policy_stub(config)
    policy = policy.to("cpu")
    policy.eval()
    state = torch.full((1, 2), 4.0)
    action = policy.select_action({fake_policy.STATE_KEY: state.clone(), "task": "pressure"})
    stats = policy.get_batching_stats()
    print(
        RESULT_PREFIX
        + json.dumps(
            {
                "proxy_location": str(policy.rmtloc_rmt0bf),
                "server_location": stats["server_location"],
                "sessions_on_server": stats["sessions_on_server"],
                "pressure": stats.get("pressure"),
                "correct": bool(
                    torch.equal(action.cpu(), fake_policy.expected_action(state, 0, config.n_action_steps))
                ),
            },
            sort_keys=True,
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
