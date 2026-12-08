"""LeRobot adapter: a batched session that mirrors the ``PreTrainedPolicy`` inference surface.

Point the remoter ``stubs`` at this module and every client keeps loading and
calling the upstream policy class while the server runs a shared, batched copy:

    stubs:
      "lerobot.policies.act.modeling_act/ACTPolicy": "remoter.adapters.lerobot/BatchedPolicy"
      "lerobot.rollout.context//_load_pretrained_policy": "remoter.adapters.lerobot//load_batched_policy"

``BatchedPolicy`` owns the action queue or temporal ensembler that
``select_action`` and ``reset`` mutate, so robots never see each other's state,
and ``load_batched_policy`` applies the session cap and pressure cascade.
"""

# cspell:ignore ensembler coeff popleft

from __future__ import annotations

import collections
from typing import Any

import torch

from remoter.batching.sessions import BatchedSession, SharedPolicy, create_session

__all__ = ["BatchedPolicy", "load_batched_policy", "load_batched_policy_from_path", "policy_cache_key"]


def _make_temporal_ensembler(coefficient: float, chunk_size: int) -> Any:
    from lerobot.policies.act.modeling_act import ACTTemporalEnsembler

    return ACTTemporalEnsembler(coefficient, chunk_size)


class BatchedPolicy(BatchedSession):
    """Per-client policy session that mirrors the ``ACTPolicy`` inference surface."""

    def __init__(self, shared: SharedPolicy) -> None:
        config = shared.policy.config
        self._n_action_steps = int(getattr(config, "n_action_steps", 1))
        self._action_queue: collections.deque[torch.Tensor] = collections.deque(maxlen=self._n_action_steps)
        self._temporal_ensembler = None
        coefficient = getattr(config, "temporal_ensemble_coeff", None)
        if coefficient is not None:
            self._temporal_ensembler = _make_temporal_ensembler(coefficient, int(config.chunk_size))
        super().__init__(shared)

    @property
    def config(self) -> Any:
        return self._shared.policy.config

    @property
    def type(self) -> Any:
        return getattr(self._shared.policy, "type", None)

    @property
    def name(self) -> Any:
        return getattr(self._shared.policy, "name", None)

    def supports_rtc(self) -> bool:
        return False

    def reset(self) -> None:
        with self._lock:
            if self._temporal_ensembler is not None:
                self._temporal_ensembler.reset()
            self._action_queue.clear()

    def predict_action_chunk(self, batch: dict[str, Any], **kwargs: Any) -> torch.Tensor:
        if kwargs:
            raise TypeError(f"batched policies do not accept predict_action_chunk options {sorted(kwargs)}")
        return self.predict(batch)

    def select_action(self, batch: dict[str, Any], **kwargs: Any) -> torch.Tensor:
        if kwargs:
            raise TypeError(f"batched policies do not accept select_action options {sorted(kwargs)}")
        with self._lock:
            if self._temporal_ensembler is not None:
                actions = self.predict(batch)
                return self._temporal_ensembler.update(actions)
            if len(self._action_queue) == 0:
                actions = self.predict(batch)[:, : self._n_action_steps]
                self._action_queue.extend(actions.transpose(0, 1))
            return self._action_queue.popleft()


def policy_cache_key(policy_config: Any) -> str:
    """One shared model per checkpoint: type, path, and revision identify it."""
    return "|".join(
        str(getattr(policy_config, attribute, None)) for attribute in ("type", "pretrained_path", "pretrained_revision")
    )


def load_batched_policy(
    policy_config: Any, _visited: tuple[str, ...] = (), _siblings: tuple[str, ...] = ()
) -> BatchedPolicy:
    """Server-side replacement for ``lerobot.rollout.context._load_pretrained_policy``.

    ``_visited`` and ``_siblings`` are only set on a load the client repeats
    after a redirect: the servers already found busy, so a saturated fleet
    fails fast instead of looping, and the candidates the redirecting server
    still had.
    """
    from remoter.adapters.lerobot_raw_observation import apply_server_policy_settings, load_policy_for_server

    apply_server_policy_settings(policy_config)
    return create_session(
        policy_config,
        policy_cache_key(policy_config),
        lambda: load_policy_for_server(policy_config),
        session_factory=BatchedPolicy,
        visited=tuple(_visited),
        siblings=tuple(_siblings),
    )


def load_batched_policy_from_path(
    pretrained_path: str,
    device: str | None = None,
    _visited: tuple[str, ...] = (),
    _siblings: tuple[str, ...] = (),
) -> BatchedPolicy:
    """Server-side replacement for ``lerobot_raw_observation.load_pretrained_policy_from_path``.

    Clients that carry no LeRobot, such as a simulator, name the checkpoint by
    path; the config is built here and the session joins the shared model like
    any other load, including the session cap and pressure cascade. This calls
    ``create_session`` directly rather than ``load_batched_policy``: on a server
    that function is itself a remoted stub target, and calling it would route
    the load back through the runtime instead of running it here.
    """
    from remoter.adapters.lerobot_raw_observation import load_policy_for_server, policy_config_from_path

    policy_config = policy_config_from_path(pretrained_path, device)
    return create_session(
        policy_config,
        policy_cache_key(policy_config),
        lambda: load_policy_for_server(policy_config),
        session_factory=BatchedPolicy,
        visited=tuple(_visited),
        siblings=tuple(_siblings),
    )
