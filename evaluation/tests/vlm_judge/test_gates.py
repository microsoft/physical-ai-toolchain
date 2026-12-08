"""CPU coverage for benchmark scoring, diagnostics and instrumentation."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from typing import TYPE_CHECKING

import pytest
import torch
from accelerate.hooks import AlignDevicesHook, add_hook_to_module
from transformers.models.qwen3_vl.modeling_qwen3_vl import Qwen3VLTextRMSNorm

from evaluation.vlm_judge.benchmarks import gates
from evaluation.vlm_judge.benchmarks.gates import (
    NOISE_FLOOR_FACTOR,
    floor_ratio,
    observe_inner_forward,
    operator_sample,
)
from evaluation.vlm_judge.fused_rmsnorm import FusedDecodeRMSNorm

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture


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


@pytest.mark.parametrize("all_pass", [True, False], ids=["all-pass", "mixed"])
def test_given_gate_results_when_writing_summary_then_preserves_diagnostics_and_exit_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], all_pass: bool
) -> None:
    output = tmp_path / "results" / "gates.json"
    teacher_scores = {
        "passed": all_pass,
        "worst": 0.5 if all_pass else math.inf,
        "rows": [] if all_pass else [math.nan],
    }
    results = {"parsed_decision": {"passed": True, "native": True}, "teacher_forced_scores": teacher_scores}

    exit_code = gates._write_summary(output, episode_index=2, gpu="test-device", gates=results)

    expected_scores = teacher_scores if all_pass else {"passed": False, "worst": "inf", "rows": ["nan"]}
    assert exit_code == (0 if all_pass else 1)
    assert json.loads(capsys.readouterr().out) == {"parsed_decision": True, "teacher_forced_scores": all_pass}
    assert json.loads(output.read_text()) == {
        "episode_index": 2,
        "gpu": "test-device",
        "gates": {"parsed_decision": results["parsed_decision"], "teacher_forced_scores": expected_scores},
        "passed": all_pass,
    }


@pytest.mark.parametrize(
    ("native", "rows", "identical", "decision"),
    [
        ("unknown", ["unknown"] * 3, True, None),
        (
            "<answer>A</answer>",
            ["Picked it. <answer>A</answer>", "Placed it. <answer>A</answer>", "<answer>A</answer>"],
            False,
            True,
        ),
    ],
    ids=["identical-unparseable", "different-wording-same-decision"],
)
def test_given_greedy_rows_when_scoring_then_checks_text_and_decision_independently(
    native: str, rows: list[str], identical: bool, decision: bool | None
) -> None:
    result = gates._greedy_row_gates(native, rows)

    assert result["batched_rows_identical"]["passed"] is identical
    assert result["parsed_decision"] == {"passed": decision is not None, "native": decision, "batched": [decision] * 3}


@pytest.mark.parametrize(
    ("last_batch", "distinct", "parsed", "passed"),
    [
        (["<answer>A</answer>"] * 3, 1, [True, True, True], False),
        (["<answer>A</answer>", "unknown", "<answer>B</answer>"], 3, [True, False, True], False),
        (["<answer>A</answer>", "<answer>B</answer>", "<answer>B</answer>"], 2, [True, True, True], True),
    ],
    ids=["duplicate-only", "unparseable-row", "distinct-and-parseable"],
)
def test_given_sampled_batches_when_scoring_then_requires_variety_and_valid_decisions_in_each_batch(
    last_batch: list[str], distinct: int, parsed: list[bool], passed: bool
) -> None:
    good_batch = ["<answer>A</answer>", "Done. <answer>A</answer>", "<answer>B</answer>"]

    assert gates._row_independence([good_batch, last_batch]) == {
        "passed": passed,
        "batches": [{"distinct": 3, "parsed": [True] * 3}, {"distinct": distinct, "parsed": parsed}],
    }


@pytest.mark.parametrize(("gap", "passed"), [(0.5, True), (0.75, False)], ids=["at-boundary", "clear-winner"])
def test_given_teacher_forced_top_flip_when_scoring_then_reports_affected_row(gap: float, passed: bool) -> None:
    native = (torch.tensor([[gap, 0.0]]),)
    forced = (torch.tensor([[gap, 0.0], [0.0, 1.0], [gap, 0.0]]),)

    result = gates._teacher_forced_scores(native, forced, torch.tensor([0]))

    assert result["passed"] is passed
    expected = [{"step": 0, "gap": gap, "top_matches": [True, False, True], "max_abs_logit_difference": 1.0}]
    assert result["tolerated_top_flips"] == (expected if passed else [])
    assert result["disagreements"] == ([] if passed else expected)


@pytest.mark.parametrize("steps", [2, 0], ids=["missing-native-token", "empty-run"])
def test_given_incomplete_teacher_forcing_when_scoring_then_reports_lengths(steps: int) -> None:
    logits = (torch.tensor([[1.0, 0.0]]),) * steps
    native_tokens = torch.zeros(steps // 2, dtype=torch.long)

    result = gates._teacher_forced_scores(logits, logits, native_tokens)

    assert not result["passed"]
    assert result["steps"] == {"native": steps, "forced": steps, "tokens": len(native_tokens)}
    assert result["max_abs_logit_difference"] == (0.0 if steps else None)


@pytest.mark.parametrize("decode", [True, False], ids=["nonfinite-samples", "no-samples"])
def test_given_unusable_norm_samples_when_scoring_then_fails_and_names_the_norms(
    mocker: MockerFixture, decode: bool
) -> None:
    model = OffloadedNorms()
    measure = mocker.patch.object(gates, "operator_sample", return_value=(math.inf, 0.004))
    tokens = torch.ones(1, 1 if decode else 3, dtype=torch.long)

    with torch.inference_mode():
        results = gates._fused_gates(model, lambda: model(input_ids=tokens))
    accuracy = results["operator_relative_l2"]

    assert accuracy["passed"] is False
    assert measure.call_count == (2 if decode else 0)
    assert accuracy["norms_without_samples"] == ([] if decode else ["norms.0", "norms.1"])
    assert accuracy["non_finite_samples"] == ({"norms.0": 1, "norms.1": 1} if decode else {})
    assert accuracy["worst_ratio_to_floor"] == (math.inf if decode else 0.0)


@pytest.mark.parametrize("fail_during_setup", [True, False], ids=["observer-setup", "generation"])
def test_given_benchmark_error_when_collecting_norm_samples_then_restores_instrumentation(
    mocker: MockerFixture, fail_during_setup: bool
) -> None:
    model = OffloadedNorms()
    original_forwards = [(norm.forward, norm._old_forward) for norm in model.norms]
    original_rms_norm = torch.nn.functional.rms_norm
    observe = gates.observe_inner_forward

    def fail_on_second_norm(
        module: torch.nn.Module, observer: Callable[[torch.nn.Module, torch.Tensor], None]
    ) -> Callable[[], None]:
        if module is model.norms[1]:
            raise RuntimeError("observer setup failed")
        return observe(module, observer)

    if fail_during_setup:
        mocker.patch.object(gates, "observe_inner_forward", side_effect=fail_on_second_norm)
    generate = mocker.Mock(side_effect=RuntimeError("generation failed"))
    expected = "observer setup failed" if fail_during_setup else "generation failed"

    with pytest.raises(RuntimeError, match=expected):
        gates._fused_gates(model, generate)

    assert generate.call_count == (0 if fail_during_setup else 1)
    assert torch.nn.functional.rms_norm is original_rms_norm
    assert not model._forward_pre_hooks and not model._forward_hooks
    assert [(norm.forward, norm._old_forward) for norm in model.norms] == original_forwards
