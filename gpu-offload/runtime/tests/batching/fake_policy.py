"""Deterministic chunk policy and remoter stubs used by the batched policy tests."""

# cspell:ignore popleft coeff

from __future__ import annotations

import collections
import threading
import time
from dataclasses import dataclass
from typing import Any

import torch

from remoter import remoter

STATE_KEY = "observation.state"


@dataclass
class FakePolicyConfig:
    n_action_steps: int = 3
    chunk_size: int = 4
    temporal_ensemble_coeff: float | None = None
    use_amp: bool = False
    pretrained_path: str = "fake/policy"
    type: str = "fake"
    predict_delay_s: float = 0.0


# Call arguments of a custom class must be registered on the receiving side. Servers
# import this module at startup, before they accept calls.
remoter.register_class2dict_type(FakePolicyConfig)


def expected_chunk(state: torch.Tensor, chunk_size: int) -> torch.Tensor:
    """Chunk ``i`` for a row equals ``state + 0.01 * i``, so every action is checkable."""
    steps = torch.arange(chunk_size, dtype=state.dtype, device=state.device)
    return state[:, None, :] + steps[None, :, None] * 0.01


def expected_action(state: torch.Tensor, call_index: int, n_action_steps: int) -> torch.Tensor:
    return state + (call_index % n_action_steps) * 0.01


class FakeChunkPolicy(torch.nn.Module):
    """Stands in for ``ACTPolicy``: batched ``predict_action_chunk`` plus ACT queue semantics."""

    def __init__(self, config: FakePolicyConfig) -> None:
        super().__init__()
        self.config = config
        self.bias = torch.nn.Parameter(torch.zeros(1))
        self.batch_sizes: list[int] = []
        self.fail_next = False
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        self._action_queue: collections.deque[torch.Tensor] = collections.deque(maxlen=self.config.n_action_steps)

    def predict_action_chunk(self, batch: dict[str, Any]) -> torch.Tensor:
        state = batch[STATE_KEY]
        with self._lock:
            self.batch_sizes.append(int(state.shape[0]))
            fail = self.fail_next
            self.fail_next = False
        if fail:
            raise RuntimeError("fake policy failure")
        if self.config.predict_delay_s > 0:
            time.sleep(self.config.predict_delay_s)
        return expected_chunk(state, self.config.chunk_size)

    def select_action(self, batch: dict[str, Any]) -> torch.Tensor:
        if len(self._action_queue) == 0:
            actions = self.predict_action_chunk(batch)[:, : self.config.n_action_steps]
            self._action_queue.extend(actions.transpose(0, 1))
        return self._action_queue.popleft()


class FakeModuleStub:
    """Base class standing in for ``torch.nn.Module``: ``to`` and ``eval`` are inherited, not defined on the stub."""

    def to(self, device: Any) -> FakeModuleStub:
        raise NotImplementedError("client-facing stub")

    def eval(self) -> FakeModuleStub:
        raise NotImplementedError("client-facing stub")


class FakePolicyStub(FakeModuleStub):
    """Client-facing surface; ``stubs`` maps it to ``remoter.adapters.lerobot/BatchedPolicy`` on the server."""

    def __init__(self, shared: Any) -> None:
        raise NotImplementedError("client-facing stub")

    def select_action(self, batch: dict[str, Any]) -> torch.Tensor:
        raise NotImplementedError("client-facing stub")

    def reset(self) -> None:
        raise NotImplementedError("client-facing stub")

    def get_batching_stats(self) -> dict[str, Any]:
        raise NotImplementedError("client-facing stub")


def load_fake_policy_stub(config: FakePolicyConfig) -> FakePolicyStub:
    raise NotImplementedError("client-facing stub; the server runs load_fake_batched_policy")


def load_fake_batched_policy(
    config: FakePolicyConfig, _visited: tuple[str, ...] = (), _siblings: tuple[str, ...] = ()
) -> Any:
    from remoter.adapters.lerobot import BatchedPolicy
    from remoter.batching.sessions import create_session

    key = f"{config.type}|{config.pretrained_path}|{config.n_action_steps}|{config.chunk_size}"
    return create_session(
        config,
        key,
        lambda: FakeChunkPolicy(config),
        session_factory=BatchedPolicy,
        visited=tuple(_visited),
        siblings=tuple(_siblings),
    )
