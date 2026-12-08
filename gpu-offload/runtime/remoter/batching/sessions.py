"""One shared model per checkpoint and one session per client, behind a session cap."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any, ClassVar

import torch

from remoter.batching import cascade as _cascade
from remoter.batching._env import get_logger, non_negative_float_env, non_negative_int_env, positive_int_env
from remoter.batching.registry import (
    MAX_SESSIONS_ENV,
    SessionCapacityError,
    register_session,
    release_reservation,
    session_count,
    try_reserve_session,
)
from remoter.batching.scheduler import (
    DEFAULT_LOG_EVERY_S,
    DEFAULT_MAX_BATCH,
    DEFAULT_MAX_WAIT_MS,
    LOG_EVERY_S_ENV,
    MAX_BATCH_ENV,
    MAX_WAIT_MS_ENV,
    BatchScheduler,
)

__all__ = [
    "MAX_SESSIONS_ENV",
    "BatchedSession",
    "SessionCapacityError",
    "SharedPolicy",
    "create_session",
    "session_count",
]

logger = get_logger(__name__)


def _initial_device(policy: Any) -> torch.device:
    for parameter in getattr(policy, "parameters", lambda: [])():
        return parameter.device
    return torch.device("cpu")


class SharedPolicy:
    """One model instance per pretrained policy, shared by every session in the process."""

    _instances: ClassVar[dict[str, SharedPolicy]] = {}
    _instances_lock = threading.Lock()

    def __init__(self, policy: Any, *, max_batch: int, max_wait_s: float, log_every_s: float = 0.0) -> None:
        self.policy = policy
        self._device_lock = threading.Lock()
        self._device = _initial_device(policy)
        self.scheduler = BatchScheduler(
            self._predict_action_chunk, max_batch=max_batch, max_wait_s=max_wait_s, log_every_s=log_every_s
        )

    @classmethod
    def get(cls, key: str, loader: Callable[[], Any]) -> SharedPolicy:
        """Return the shared instance for ``key``, loading it with ``loader`` on first use."""
        with cls._instances_lock:
            shared = cls._instances.get(key)
            if shared is None:
                logger.info("Loading shared policy %s", key)
                policy = loader()
                if hasattr(policy, "eval"):
                    policy.eval()
                shared = cls(
                    policy,
                    max_batch=positive_int_env(MAX_BATCH_ENV, DEFAULT_MAX_BATCH),
                    max_wait_s=non_negative_float_env(MAX_WAIT_MS_ENV, DEFAULT_MAX_WAIT_MS) / 1000.0,
                    log_every_s=non_negative_float_env(LOG_EVERY_S_ENV, DEFAULT_LOG_EVERY_S),
                )
                cls._instances[key] = shared
            return shared

    @classmethod
    def reset_cache(cls) -> None:
        with cls._instances_lock:
            cls._instances.clear()

    @property
    def device(self) -> torch.device:
        return self._device

    def to(self, device: Any) -> None:
        """Place the shared model once; later sessions must agree on the device."""
        target = torch.device(device)
        with self._device_lock:
            if target == self._device:
                return
            if self.scheduler.stats()["requests"] > 0:
                raise RuntimeError(f"shared policy already serving on {self._device}; cannot move it to {target}")
            self.policy.to(target)
            self._device = target

    def _predict_action_chunk(self, observation: dict[str, Any]) -> torch.Tensor:
        device = self._device
        placed = {
            key: value.to(device) if isinstance(value, torch.Tensor) else value for key, value in observation.items()
        }
        config = getattr(self.policy, "config", None)
        use_autocast = device.type == "cuda" and bool(getattr(config, "use_amp", False))
        autocast = torch.autocast(device_type=device.type) if use_autocast else nullcontext()
        with torch.no_grad(), autocast:
            return self.policy.predict_action_chunk(placed)


class BatchedSession:
    """Per-client handle on a :class:`SharedPolicy`.

    A session owns nothing but its identity and a lock; framework adapters
    subclass it to add the per-robot state their policy surface needs, such as
    an action queue. Every call that needs the model goes through ``predict``,
    which batches with the other sessions on this server.
    """

    def __init__(self, shared: SharedPolicy) -> None:
        self._shared = shared
        self._lock = threading.Lock()
        self.session_id = str(uuid.uuid4())
        register_session(self)
        logger.info("Created batched policy session %s (%d live on this server)", self.session_id, session_count())

    @property
    def shared(self) -> SharedPolicy:
        return self._shared

    def predict(self, batch: dict[str, Any]) -> torch.Tensor:
        """Run ``batch`` through the shared model, merged with concurrent requests."""
        return self._shared.scheduler.predict(batch)

    def to(self, *args: Any, **kwargs: Any) -> BatchedSession:
        device = kwargs.get("device")
        if device is None:
            for argument in args:
                if isinstance(argument, (str, torch.device)):
                    device = argument
                    break
        if device is not None:
            self._shared.to(device)
        return self

    def eval(self) -> BatchedSession:
        return self

    def train(self, mode: bool = True) -> BatchedSession:
        if mode:
            raise RuntimeError("shared batched policies are inference-only")
        return self

    def reset(self) -> None:
        """Forget per-session state; adapters extend this."""

    def get_batching_stats(self) -> dict[str, Any]:
        stats = self._shared.scheduler.stats()
        stats["session_id"] = self.session_id
        stats["device"] = str(self._shared.device)
        stats["sessions_on_server"] = session_count()
        stats["server_location"] = _cascade.self_location()
        stats["pressure"] = _cascade.pressure_snapshot()
        return stats

    @property
    def batching_stats(self) -> dict[str, Any]:
        """Attribute form of ``get_batching_stats`` for proxies of classes without that method.

        A remoted upstream policy proxy forwards unknown attribute reads to the
        server object, but it cannot call a method its own class does not define.
        """
        return self.get_batching_stats()


def create_session(
    policy_config: Any,
    cache_key: str,
    loader: Callable[[], Any],
    *,
    session_factory: Callable[[SharedPolicy], Any] = BatchedSession,
    visited: tuple[str, ...] = (),
    siblings: tuple[str, ...] = (),
) -> Any:
    """Create a session on this server, or cascade the load when the server should not take it.

    Two kinds of trigger cascade a load: the session cap, reserved before the
    model load so racing loads cannot overfill a server, and the optional
    pressure triggers (GPU memory, GPU utilization, or a remote metric), which
    describe the whole node and so are read fresh on every load. ``loader``
    builds the shared model on first use and ``session_factory`` wraps it for
    one client. ``visited`` and ``siblings`` arrive with a redirected load: the
    servers already found busy and the candidates the redirecting server had left.
    """
    reason = _cascade.pressure_reason()
    if reason is not None:
        logger.info("Server %s cascading a load: %s", _cascade.self_location(), reason)
        _cascade.cascade(policy_config, tuple(visited), reason=reason, extra=tuple(siblings))
    cap = non_negative_int_env(MAX_SESSIONS_ENV, 0)
    if not cap:
        return session_factory(SharedPolicy.get(cache_key, loader))
    if not try_reserve_session(cap):
        _cascade.cascade(policy_config, tuple(visited), reason=f"session cap {cap} reached", extra=tuple(siblings))
    try:
        return session_factory(SharedPolicy.get(cache_key, loader))
    finally:
        release_reservation()
