"""Operator-accuracy rule of the real-model fused RMSNorm gate."""

from __future__ import annotations

import json
import math

import pytest
import torch
from accelerate.hooks import AlignDevicesHook, add_hook_to_module
from transformers.models.qwen3_vl.modeling_qwen3_vl import Qwen3VLTextRMSNorm

from evaluation.vlm_judge.benchmarks.gates import (
    NOISE_FLOOR_FACTOR,
    floor_ratio,
    json_safe,
    observe_inner_forward,
    operator_sample,
)
from evaluation.vlm_judge.fused_rmsnorm import FusedDecodeRMSNorm


class OffloadedNorms(torch.nn.Module):
    def __init__(self) -> None:
        super().__init__()
        self.norms = torch.nn.ModuleList(Qwen3VLTextRMSNorm(8, eps=1e-6) for _ in range(2)).to(torch.bfloat16)
        for norm in self.norms:
            torch.nn.init.uniform_(norm.weight, 0.5, 1.5)
            weights = {"weight": norm.weight.detach().clone()}
            add_hook_to_module(norm, AlignDevicesHook(execution_device="cpu", offload=True, weights_map=weights))

    def forward(self, input_ids: torch.Tensor) -> torch.Tensor:
        hidden = torch.randn(*input_ids.shape, 8, dtype=torch.bfloat16)
        for norm in self.norms:
            hidden = norm(hidden)
        return hidden


def test_given_offloaded_norms_when_measuring_inside_forward_then_samples_use_loaded_weights() -> None:
    model = OffloadedNorms()
    adapter = FusedDecodeRMSNorm(model)
    samples = []
    undo = [
        observe_inner_forward(norm, lambda module, hidden: samples.append(operator_sample(module, hidden)))
        for norm in model.norms
    ]

    model(input_ids=torch.ones(3, 1, dtype=torch.long))
    for step in undo:
        step()
    adapter.remove()

    assert len(samples) == 2
    assert all(math.isfinite(error) and 0.0 < floor < 0.05 for error, floor in samples)
    assert all(norm.weight.device.type == "meta" for norm in model.norms)
    assert all("_old_forward" in norm.__dict__ and "forward" in norm.__dict__ for norm in model.norms)


def test_given_offloaded_norms_when_measuring_in_pre_hook_then_meta_weight_fails() -> None:
    model = OffloadedNorms()
    model.norms[0].register_forward_pre_hook(lambda module, inputs: operator_sample(module, inputs[0]))

    with pytest.raises((RuntimeError, NotImplementedError)):
        model(input_ids=torch.ones(1, 1, dtype=torch.long))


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


def test_given_zero_activation_when_sampled_then_zero_error_over_zero_floor_passes() -> None:
    norm = Qwen3VLTextRMSNorm(8, eps=1e-6).to(torch.bfloat16)

    error, floor = operator_sample(norm, torch.zeros(1, 1, 8, dtype=torch.bfloat16))

    assert (error, floor) == (0.0, 0.0)
    assert floor_ratio(error, floor) == 0.0


def test_given_nan_sample_when_rated_then_worst_ratio_fails_instead_of_being_dropped() -> None:
    worst = max(floor_ratio(error, floor) for error, floor in [(0.001, 0.004), (math.nan, 0.003), (0.002, math.nan)])

    assert math.isinf(worst)
    assert worst > NOISE_FLOOR_FACTOR


def test_given_failure_diagnostics_when_serialized_then_output_is_standard_json() -> None:
    text = json.dumps(json_safe({"worst": math.inf, "rows": [math.nan, 0.5], "floor": -math.inf}), allow_nan=False)

    assert json.loads(text) == {"worst": "inf", "rows": ["nan", 0.5], "floor": "-inf"}
