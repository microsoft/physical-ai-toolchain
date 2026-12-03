"""Client-facing surface for driving a LeRobot policy from a process that has no LeRobot.

A simulator, a test rig, or any controller written against another stack can
offload to a LeRobot server without installing LeRobot: it imports these
stand-ins, and the ``stubs`` section of ``remote.yaml`` maps each to the
implementation the server runs::

    remoteclasses:
      - "remoter.adapters.lerobot_stubs/PolicyStub":
          remoteloc: gpu
          servercallablemethods: [select_action, predict_action_chunk, reset, to, eval, get_batching_stats]
      - "remoter.adapters.lerobot_stubs/RawObservationEngineStub":
          remoteloc: gpu
          servercallablemethods: [__init__, start, reset, get_action, get_action_chunk, stop]
          noremotefuncs: [notify_observation]
    remotefuncs:
      - "remoter.adapters.lerobot_stubs//load_pretrained_policy_from_path": {remoteloc: gpu}
      - "remoter.adapters.lerobot_stubs//action_feature_names": {remoteloc: gpu}
    stubs:
      "remoter.adapters.lerobot_stubs/PolicyStub":
        "remoter.adapters.lerobot/BatchedPolicy"
      "remoter.adapters.lerobot_stubs/RawObservationEngineStub":
        "remoter.adapters.lerobot_raw_observation/RawObservationSyncInferenceEngine"
      "remoter.adapters.lerobot_stubs//load_pretrained_policy_from_path":
        "remoter.adapters.lerobot//load_batched_policy_from_path"
      "remoter.adapters.lerobot_stubs//action_feature_names":
        "remoter.adapters.lerobot_raw_observation//action_feature_names"

The client names the checkpoint by path; the server reads its config, so the
two sides need not share a LeRobot version. Observations are plain tensors:
``observation.state`` as float32 and ``observation.images.<camera>`` as uint8
height by width by channel frames, which the server-side engine prepares,
runs through the policy, and post-processes into an action tensor.

The stubs execute nothing locally; every body raises so a misconfigured client
fails at the first call instead of silently doing nothing. ``QueuedActionEngine``
is the one piece that runs on the client: it wraps the engine proxy and pops the
actions of a chunk locally, so observations cross the wire once per chunk.
"""

from __future__ import annotations

import collections
from typing import Any

import torch

_MESSAGE = "client-facing stub; remote.yaml must map it to a server implementation through `stubs`"


class PolicyStub:
    """Stands in for the policy session the server hands back from a load."""

    def __init__(self, shared: Any = None) -> None:  # the runtime requires a constructor to decorate
        raise NotImplementedError(_MESSAGE)

    def select_action(self, batch: dict[str, Any], **kwargs: Any) -> Any:
        raise NotImplementedError(_MESSAGE)

    def predict_action_chunk(self, batch: dict[str, Any], **kwargs: Any) -> Any:
        raise NotImplementedError(_MESSAGE)

    def reset(self) -> None:
        raise NotImplementedError(_MESSAGE)

    def to(self, *args: Any, **kwargs: Any) -> PolicyStub:
        raise NotImplementedError(_MESSAGE)

    def eval(self) -> PolicyStub:
        raise NotImplementedError(_MESSAGE)

    def get_batching_stats(self) -> dict[str, Any]:
        raise NotImplementedError(_MESSAGE)


class RawObservationEngineStub:
    """Stands in for ``RawObservationSyncInferenceEngine``: preparation, policy, and post-processing on the server."""

    def __init__(
        self,
        policy: Any,
        dataset_features: dict[str, dict[str, Any]],
        ordered_action_keys: list[str],
        task: str,
        device: str | None,
        robot_type: str,
    ) -> None:
        raise NotImplementedError(_MESSAGE)

    def start(self) -> None:
        raise NotImplementedError(_MESSAGE)

    def reset(self) -> None:
        raise NotImplementedError(_MESSAGE)

    def notify_observation(self, observation: dict[str, Any]) -> None:
        raise NotImplementedError(_MESSAGE)

    def get_action(self, obs_frame: dict[str, Any] | None) -> Any:
        raise NotImplementedError(_MESSAGE)

    def get_action_chunk(self, obs_frame: dict[str, Any] | None) -> Any:
        raise NotImplementedError(_MESSAGE)

    def stop(self) -> None:
        raise NotImplementedError(_MESSAGE)


class QueuedActionEngine:
    """Client-side queue in front of a (usually remote) raw observation engine.

    ``get_action`` keeps LeRobot's one-action-per-call contract, but only calls
    the engine when the queue is empty, through ``get_action_chunk``, which
    returns every executable action of one prediction. A chunked policy thus
    ships its camera frames once per chunk instead of once per tick; a per-step
    policy behaves exactly as before, one call per action. ``pending`` tells a
    caller how many actions are queued, so it can skip preparing frames it will
    not send. Everything else is delegated to the wrapped engine.
    """

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.chunks = 0  # calls that reached the engine
        self._queue: collections.deque[torch.Tensor] = collections.deque()

    @property
    def pending(self) -> int:
        return len(self._queue)

    def get_action(self, obs_frame: dict[str, Any] | None) -> torch.Tensor | None:
        if obs_frame is None:
            return None
        if not self._queue:
            chunk = torch.as_tensor(self.engine.get_action_chunk(obs_frame))
            self.chunks += 1
            self._queue.extend(chunk.reshape(-1, chunk.shape[-1]))
        return self._queue.popleft()

    def reset(self) -> None:
        self._queue.clear()
        self.engine.reset()

    def __getattr__(self, name: str) -> Any:  # start, stop, notify_observation, ...
        return getattr(self.engine, name)


def load_pretrained_policy_from_path(pretrained_path: str, device: str | None = None) -> PolicyStub:
    """Load a checkpoint on the server by path and return a policy session proxy."""
    raise NotImplementedError(_MESSAGE)


def action_feature_names(pretrained_path: str) -> list[str]:
    """Ordered action names of a checkpoint, read on the server."""
    raise NotImplementedError(_MESSAGE)
