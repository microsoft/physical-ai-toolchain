"""Coalesce concurrent policy requests into batched forward passes."""

# cspell:ignore popleft

from __future__ import annotations

import collections
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any

import torch

from remoter import serverstats
from remoter.batching._env import get_logger

logger = get_logger(__name__)

MAX_BATCH_ENV = "BATCHED_POLICY_MAX_BATCH"
MAX_WAIT_MS_ENV = "BATCHED_POLICY_MAX_WAIT_MS"
LOG_EVERY_S_ENV = "BATCHED_POLICY_LOG_EVERY_S"
DEFAULT_MAX_BATCH = 8
DEFAULT_MAX_WAIT_MS = 2.0
DEFAULT_LOG_EVERY_S = 30.0


@dataclass
class _Request:
    observation: dict[str, Any]
    rows: int
    signature: tuple[Any, ...]
    future: Future


STATE_KEY = "observation.state"


def _inspect_observation(observation: dict[str, Any]) -> tuple[int, tuple[Any, ...]]:
    """Return the leading batch dimension and a grouping key for ``observation``.

    Requests are only merged when every key, tensor dtype, per-row shape, device,
    and non-tensor value (task or robot type strings) match. The row count is the
    leading dimension of ``observation.state`` when present, else of the first
    tensor. A tensor whose leading dimension is not the row count (GR00T's
    flattened image patches, for instance) cannot be concatenated with another
    request's, so such an observation runs in a forward pass of its own.
    """
    if not isinstance(observation, dict):
        raise TypeError("observation must be a dict")
    rows: int | None = None
    if isinstance(observation.get(STATE_KEY), torch.Tensor) and observation[STATE_KEY].ndim > 0:
        rows = int(observation[STATE_KEY].shape[0])
    parts: list[tuple[Any, ...]] = []
    alone = False
    for key in sorted(observation):
        value = observation[key]
        if isinstance(value, torch.Tensor):
            if value.ndim == 0:
                raise ValueError(f"observation {key!r} must have a batch dimension")
            if rows is None:
                rows = int(value.shape[0])
            elif rows != value.shape[0]:
                alone = True
            parts.append((key, "tensor", str(value.dtype), tuple(value.shape[1:]), str(value.device)))
        else:
            parts.append((key, "value", type(value).__name__, repr(value)))
    if rows is None:
        raise ValueError("observation contains no tensors")
    if alone:
        parts.append(("__alone__", id(observation)))
    return rows, tuple(parts)


def _merge_observations(observations: list[dict[str, Any]]) -> dict[str, Any]:
    if len(observations) == 1:
        return observations[0]
    first = observations[0]
    merged: dict[str, Any] = {}
    for key, value in first.items():
        if isinstance(value, torch.Tensor):
            merged[key] = torch.cat([observation[key] for observation in observations], dim=0)
        else:
            merged[key] = value
    return merged


class BatchScheduler:
    """Coalesce concurrent chunk predictions into batched forward passes.

    ``predict`` blocks the calling thread until its rows are available. The
    worker takes the first pending request, waits up to ``max_wait_s`` for more
    (or until ``max_batch`` requests are queued), groups compatible requests,
    and runs each group through ``run_batch`` once.
    """

    def __init__(
        self,
        run_batch: Callable[[dict[str, Any]], torch.Tensor],
        *,
        max_batch: int,
        max_wait_s: float,
        log_every_s: float = 0.0,
    ) -> None:
        if max_batch < 1:
            raise ValueError("max_batch must be at least 1")
        if max_wait_s < 0:
            raise ValueError("max_wait_s must not be negative")
        self._run_batch = run_batch
        self._max_batch = max_batch
        self._max_wait_s = max_wait_s
        self._log_every_s = log_every_s
        self._next_log = time.monotonic() + log_every_s
        self._pending: collections.deque[_Request] = collections.deque()
        self._condition = threading.Condition()
        self._stats_lock = threading.Lock()
        self._batch_sizes: collections.Counter[int] = collections.Counter()
        self._forward_s = 0.0
        self._thread = threading.Thread(target=self._run, name="batched-policy-scheduler", daemon=True)
        self._thread.start()

    @property
    def max_batch(self) -> int:
        return self._max_batch

    @property
    def max_wait_s(self) -> float:
        return self._max_wait_s

    def predict(self, observation: dict[str, Any]) -> torch.Tensor:
        rows, signature = _inspect_observation(observation)
        request = _Request(observation, rows, signature, Future())
        started = time.monotonic()
        with self._condition:
            self._pending.append(request)
            self._condition.notify()
        result = request.future.result()
        # what a robot waits for on this server: queue, batching window, and forward pass
        serverstats.observe_chunk(time.monotonic() - started)
        return result

    def stats(self) -> dict[str, Any]:
        with self._stats_lock:
            batch_sizes = {size: count for size, count in sorted(self._batch_sizes.items())}
            forward_s = self._forward_s
        batches = sum(batch_sizes.values())
        return {
            "batches": batches,
            "requests": sum(size * count for size, count in batch_sizes.items()),
            "batch_sizes": batch_sizes,
            "forward_ms_total": round(forward_s * 1000.0, 1),
            "forward_ms_per_batch": round(forward_s * 1000.0 / batches, 2) if batches else 0.0,
            "max_batch": self._max_batch,
            "max_wait_ms": self._max_wait_s * 1000.0,
        }

    def _collect(self) -> list[_Request]:
        with self._condition:
            while not self._pending:
                self._condition.wait()
            deadline = time.monotonic() + self._max_wait_s
            while len(self._pending) < self._max_batch:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(timeout=remaining)
            batch: list[_Request] = []
            while self._pending and len(batch) < self._max_batch:
                batch.append(self._pending.popleft())
            return batch

    def _run(self) -> None:
        while True:
            batch = self._collect()
            groups: dict[tuple[Any, ...], list[_Request]] = {}
            for request in batch:
                groups.setdefault(request.signature, []).append(request)
            for group in groups.values():
                self._execute(group)

    def _log_stats(self) -> None:
        """Log the cumulative batch histogram at most once per ``log_every_s``."""
        if self._log_every_s <= 0 or time.monotonic() < self._next_log:
            return
        self._next_log = time.monotonic() + self._log_every_s
        stats = self.stats()
        logger.info(
            "Batched policy: %d requests in %d batches, sizes %s, %.2f ms forward per batch",
            stats["requests"],
            stats["batches"],
            stats["batch_sizes"],
            stats["forward_ms_per_batch"],
        )

    def _execute(self, group: list[_Request]) -> None:
        with self._stats_lock:
            self._batch_sizes[len(group)] += 1
        self._log_stats()
        try:
            started = time.monotonic()
            output = self._run_batch(_merge_observations([request.observation for request in group]))
            with self._stats_lock:
                self._forward_s += time.monotonic() - started
            if not isinstance(output, torch.Tensor):
                raise TypeError("predict_action_chunk must return a tensor")
            expected_rows = sum(request.rows for request in group)
            if output.ndim == 0 or output.shape[0] != expected_rows:
                raise RuntimeError(
                    f"predict_action_chunk returned {tuple(output.shape)} for a batch of {expected_rows} rows"
                )
        except Exception as error:
            logger.exception("Batched prediction failed for %d request(s)", len(group))
            for request in group:
                request.future.set_exception(error)
            return
        offset = 0
        for request in group:
            request.future.set_result(output[offset : offset + request.rows])
            offset += request.rows
