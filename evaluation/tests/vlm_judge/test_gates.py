"""Operator-accuracy rule of the real-model fused RMSNorm gate."""

from __future__ import annotations

import math

import pytest

from evaluation.vlm_judge.benchmarks.gates import NOISE_FLOOR_FACTOR, floor_ratio


def test_given_worst_error_and_floor_from_different_activations_when_paired_then_gate_fails() -> None:
    activations = [(0.006, 0.002), (0.001, 0.004)]

    worst = max(floor_ratio(error, floor) for error, floor in activations)

    assert worst == pytest.approx(3.0)
    assert worst > NOISE_FLOOR_FACTOR
    assert max(error for error, _ in activations) / max(floor for _, floor in activations) <= NOISE_FLOOR_FACTOR


@pytest.mark.parametrize(
    ("error", "floor", "passes"),
    [(0.0, 0.0, True), (1e-6, 0.0, False), (0.003, 0.002, True)],
    ids=["zero-error-zero-floor", "positive-error-zero-floor", "within-floor"],
)
def test_given_floor_edge_cases_when_rated_then_only_bounded_ratios_pass(
    error: float, floor: float, passes: bool
) -> None:
    ratio = floor_ratio(error, floor)

    assert (ratio <= NOISE_FLOOR_FACTOR) is passes
    assert math.isinf(ratio) is (floor == 0.0 and error > 0.0)
