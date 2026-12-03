"""Pure-function coverage for the concurrent batching benchmark reporter."""

from __future__ import annotations

import pytest
from batched_inference_benchmark import _parse_args, concurrent_summary, phase_batch_sizes, summarize


def test_summarize_reports_percentiles_and_call_count() -> None:
    summary = summarize([10.0, 20.0, 30.0, 40.0, 50.0])
    assert summary["calls"] == 5
    assert summary["mean_ms"] == 30.0
    assert summary["p50_ms"] == 30.0
    assert summary["p95_ms"] == pytest.approx(48.0)
    assert summary["max_ms"] == 50.0


def test_summarize_handles_empty_series() -> None:
    assert summarize([]) == {"calls": 0}


def test_phase_batch_sizes_subtracts_baseline_counts() -> None:
    before = {"batch_sizes": {"1": 30}}
    after = {"batch_sizes": {"1": 45, "2": 12, "3": 4}}
    assert phase_batch_sizes(before, after) == {"1": 15, "2": 12, "3": 4}


def test_phase_batch_sizes_tolerates_missing_server_stats() -> None:
    assert phase_batch_sizes(None, None) == {}
    assert phase_batch_sizes({"batch_sizes": {"1": 3}}, {"batch_sizes": {"1": 3}}) == {}


def test_concurrent_summary_aggregates_sessions() -> None:
    sessions = [
        {"session_id": "a", "latency": summarize([40.0, 60.0]), "latency_ms": [40.0, 60.0]},
        {"session_id": "b", "latency": summarize([50.0, 50.0]), "latency_ms": [50.0, 50.0]},
    ]
    result = concurrent_summary(
        sessions,
        duration_s=2.0,
        before={"batch_sizes": {"1": 5}},
        after={"batch_sizes": {"1": 5, "2": 2}},
    )
    assert result["sessions"] == 2
    assert result["calls"] == 4
    assert result["throughput_hz"] == 2.0
    assert result["latency"]["mean_ms"] == 50.0
    assert result["batch_sizes"] == {"2": 2}
    assert result["max_batch_seen"] == 2
    assert result["distinct_session_ids"] == 2


def test_concurrent_summary_without_batching_stats() -> None:
    sessions = [{"session_id": None, "latency": summarize([10.0]), "latency_ms": [10.0]}]
    result = concurrent_summary(sessions, duration_s=1.0, before=None, after=None)
    assert result["batch_sizes"] == {}
    assert result["max_batch_seen"] == 0
    assert result["distinct_session_ids"] == 0


def test_parse_args_rejects_invalid_values() -> None:
    args = _parse_args(["--policy", "/p", "--sessions", "3", "--duration-seconds", "5", "--n-action-steps", "0"])
    assert (args.sessions, args.duration_seconds, args.n_action_steps) == (3, 5.0, 0)
    for bad in (
        ["--sessions", "0"],
        ["--duration-seconds", "0"],
        ["--baseline-calls", "-1"],
        ["--n-action-steps", "-1"],
    ):
        with pytest.raises(SystemExit):
            _parse_args(["--policy", "/p", *bad])
