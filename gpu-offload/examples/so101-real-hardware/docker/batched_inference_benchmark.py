"""Benchmark several policy sessions sharing one offload server.

Each session stands in for one robot. It loads the policy through the offload
load function (stubbed to ``load_batched_policy`` in batched mode), wraps it in
a remoted ``RawObservationSyncInferenceEngine``, and drives ``get_action`` with
synthetic ``uint8`` camera tensors. ``n_action_steps`` defaults to 1 so every
call needs a model forward pass and the server scheduler has something to batch.

The run has two phases. A single baseline session measures the round trip with
the server otherwise idle. Then ``--sessions`` threads run concurrently for
``--duration-seconds``. Output lines start with ``BATCHED_BENCHMARK`` and carry
JSON so a driver script can aggregate results across pods that share a server.
"""

from __future__ import annotations

import argparse
import json
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import torch

PREFIX = "BATCHED_BENCHMARK"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Benchmark concurrent policy sessions on one offload server")
    parser.add_argument("--policy", required=True)
    parser.add_argument("--sessions", type=int, default=2, help="concurrent sessions after the baseline")
    parser.add_argument("--duration-seconds", type=float, default=30.0)
    parser.add_argument("--baseline-calls", type=int, default=30)
    parser.add_argument(
        "--n-action-steps",
        type=int,
        default=1,
        help="override the policy action horizon; 1 forces a forward pass per call, 0 keeps the checkpoint value",
    )
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--task", default="Batched inference benchmark")
    parser.add_argument("--robot-type", default="so101_follower")
    parser.add_argument("--label", default="", help="free-form label echoed in the metadata line")
    args = parser.parse_args(argv)
    if args.sessions <= 0:
        parser.error("--sessions must be greater than zero")
    if args.duration_seconds <= 0:
        parser.error("--duration-seconds must be greater than zero")
    if args.baseline_calls < 0:
        parser.error("--baseline-calls must be zero or greater")
    if args.n_action_steps < 0:
        parser.error("--n-action-steps must be zero or greater")
    return args


def summarize(values_ms: list[float]) -> dict[str, float | int]:
    """Latency summary for one series of per-call round trips in milliseconds."""
    if not values_ms:
        return {"calls": 0}
    ordered = sorted(values_ms)

    def percentile(fraction: float) -> float:
        index = (len(ordered) - 1) * fraction
        lower = int(index)
        upper = min(lower + 1, len(ordered) - 1)
        return ordered[lower] * (1 - (index - lower)) + ordered[upper] * (index - lower)

    return {
        "calls": len(ordered),
        "mean_ms": round(statistics.fmean(ordered), 3),
        "p50_ms": round(percentile(0.50), 3),
        "p95_ms": round(percentile(0.95), 3),
        "p99_ms": round(percentile(0.99), 3),
        "max_ms": round(ordered[-1], 3),
    }


def phase_batch_sizes(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, int]:
    """Batch-size histogram accumulated between two server stat snapshots."""
    if not after or "batch_sizes" not in after:
        return {}
    earlier = (before or {}).get("batch_sizes", {})
    sizes: dict[str, int] = {}
    for size, count in after["batch_sizes"].items():
        delta = int(count) - int(earlier.get(size, earlier.get(str(size), 0)))
        if delta > 0:
            sizes[str(size)] = delta
    return sizes


def concurrent_summary(
    sessions: list[dict[str, Any]],
    duration_s: float,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> dict[str, Any]:
    """Aggregate the concurrent phase: throughput, per-call latency, and batching seen by the server."""
    calls = sum(int(session["latency"].get("calls", 0)) for session in sessions)
    all_ms = [value for session in sessions for value in session["latency_ms"]]
    sizes = phase_batch_sizes(before, after)
    return {
        "sessions": len(sessions),
        "duration_s": duration_s,
        "calls": calls,
        "throughput_hz": round(calls / duration_s, 3) if duration_s else 0.0,
        "latency": summarize(all_ms),
        "batch_sizes": sizes,
        "max_batch_seen": max((int(size) for size in sizes), default=0),
        "distinct_session_ids": len({session["session_id"] for session in sessions if session["session_id"]}),
    }


def _emit(name: str, payload: Any) -> None:
    print(f"{PREFIX} {name}={json.dumps(payload, sort_keys=True)}", flush=True)


def _build_config(policy_path: str, n_action_steps: int) -> Any:
    from lerobot.configs import PreTrainedConfig

    config = PreTrainedConfig.from_pretrained(policy_path)
    config.pretrained_path = Path(policy_path)
    if n_action_steps > 0:
        config.n_action_steps = n_action_steps
    return config


def _build_observation(config: Any, seed: int) -> dict[str, torch.Tensor]:
    from lerobot.configs import FeatureType

    generator = torch.Generator().manual_seed(seed)
    observation = {}
    for name, feature in config.input_features.items():
        shape = tuple(feature.shape)
        if feature.type == FeatureType.VISUAL:
            channels, height, width = shape
            observation[name] = torch.randint(0, 256, (height, width, channels), dtype=torch.uint8, generator=generator)
        else:
            observation[name] = torch.rand(shape, dtype=torch.float32, generator=generator).mul_(2).sub_(1)
    return observation


class _Session:
    """One robot: a policy proxy plus the remoted raw-observation engine around it."""

    def __init__(self, index: int, config: Any, task: str, robot_type: str) -> None:
        from remoter.adapters.lerobot_raw_observation import RawObservationSyncInferenceEngine, load_pretrained_policy

        self.index = index
        started_at = time.perf_counter()
        self.policy = load_pretrained_policy(config)
        action_dimension = config.output_features["action"].shape[0]
        action_keys = getattr(config, "action_feature_names", None) or [f"action_{i}" for i in range(action_dimension)]
        self.engine = RawObservationSyncInferenceEngine(
            policy=self.policy,
            dataset_features={"action": {"names": action_keys}},
            ordered_action_keys=action_keys,
            task=task,
            device=config.device,
            robot_type=robot_type,
        )
        self.engine.start()
        self.engine.reset()
        self.load_s = round(time.perf_counter() - started_at, 3)
        self.action_dimension = action_dimension

    def call(self, observation: dict[str, torch.Tensor]) -> float:
        started_at = time.perf_counter()
        action = self.engine.get_action(observation.copy())
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        if action is None or tuple(action.shape) != (self.action_dimension,) or not torch.isfinite(action).all():
            raise RuntimeError(f"session {self.index} returned an invalid action")
        return elapsed_ms

    def server_stats(self) -> dict[str, Any] | None:
        """Scheduler counters from the server, or None outside batched mode."""
        try:
            return dict(self.policy.batching_stats)
        except Exception:  # noqa: BLE001 - a plain policy proxy has no batching_stats attribute
            return None

    def stop(self) -> None:
        self.engine.stop()


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    torch.manual_seed(args.seed)
    config = _build_config(args.policy, args.n_action_steps)
    observation = _build_observation(config, args.seed)

    _emit(
        "metadata",
        {
            "label": args.label,
            "policy_type": config.type,
            "sessions": args.sessions,
            "duration_s": args.duration_seconds,
            "baseline_calls": args.baseline_calls,
            "n_action_steps": int(getattr(config, "n_action_steps", 1)),
            "synthetic_payload_bytes": sum(value.numel() * value.element_size() for value in observation.values()),
        },
    )

    # --baseline-calls 0 skips the baseline session entirely so a session-cap test is
    # not over-subscribed by one extra session per pod
    baseline = None
    stats_before = None
    if args.baseline_calls > 0:
        baseline = _Session(0, config, args.task, args.robot_type)
        baseline.call(observation)  # warm-up and first server contact
        baseline_ms = [baseline.call(observation) for _ in range(args.baseline_calls)]
        stats_before = baseline.server_stats()
        _emit("baseline", {"load_s": baseline.load_s, "latency": summarize(baseline_ms), "server": stats_before})
    else:
        _emit("baseline", {"load_s": 0.0, "latency": summarize([]), "server": None})

    barrier = threading.Barrier(args.sessions)

    def drive(index: int) -> dict[str, Any]:
        session = _Session(index, config, args.task, args.robot_type)
        session.call(observation)  # warm-up
        barrier.wait()
        latency_ms: list[float] = []
        deadline = time.monotonic() + args.duration_seconds
        while time.monotonic() < deadline:
            latency_ms.append(session.call(observation))
        stats = session.server_stats()
        session.stop()
        return {
            "index": index,
            "load_s": session.load_s,
            "session_id": (stats or {}).get("session_id"),
            "latency": summarize(latency_ms),
            "latency_ms": latency_ms,
            "server": stats,
        }

    with ThreadPoolExecutor(max_workers=args.sessions) as pool:
        sessions = list(pool.map(drive, range(1, args.sessions + 1)))

    stats_after = baseline.server_stats() if baseline is not None else sessions[0]["server"]
    if baseline is not None:
        baseline.stop()
    for session in sessions:
        _emit(f"session_{session['index']}", {key: value for key, value in session.items() if key != "latency_ms"})
    _emit("server", stats_after)
    _emit("concurrent", concurrent_summary(sessions, args.duration_seconds, stats_before, stats_after))


if __name__ == "__main__":
    main()
