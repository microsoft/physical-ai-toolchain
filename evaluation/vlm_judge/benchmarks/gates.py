"""Real-model gates for batched outcome votes and decode-only fused RMSNorm.

Runs on a CUDA GPU against the production classes only:

* batched rows identical: the three greedy rows from ``generate_samples`` match
  each other exactly, which catches a broken cache repeat;
* teacher-forced scores: the batched path is forced along native batch-one greedy
  tokens; at every step each row's top token must equal native's unless native's
  top-two logit gap is at most 0.5, and the largest logit difference is reported.
  bfloat16 kernels differ with batch shape, so exact token equality with native is
  recorded but not required;
* parsed decision: ``parse_outcome_response`` returns the same decision for the
  native output and every batched row;
* row independence: sampled batches contain distinct, individually parseable rows;
* no retained state: batched calls release their cache rows;
* fused dispatch: fused RMSNorm runs only in single-token forwards, once per
  target norm per decode step;
* operator accuracy: for every text norm and every decode activation, the fused
  output's relative L2 difference from native stays within twice that same
  activation's bfloat16 rounding floor (native against an exact float32
  computation); the worst paired ratio per norm decides the gate.
  Results are reported per module and per norm kind, with the 0.5% reference.

Example::

    python evaluation/vlm_judge/benchmarks/gates.py --dataset "$DATASET" \
        --model "$MODEL_DIR" --episode 0 --output results/gates.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

NOISE_FLOOR_FACTOR = 2.0
REFERENCE_L2 = 0.005
NEAR_TIE_GAP = 0.5


def floor_ratio(error: float, floor: float) -> float:
    """Ratio of one activation's fused error to its own bfloat16 rounding floor.

    A zero floor passes only with zero error; positive error over a zero floor is
    unbounded so the gate fails. A non-finite error or floor also fails.
    """
    if not (math.isfinite(error) and math.isfinite(floor)):
        return math.inf
    if floor > 0.0:
        return error / floor
    return 0.0 if error == 0.0 else math.inf


def relative_l2(difference: Any, base: Any) -> float:
    """``||difference|| / ||base||``, with 0 for 0/0 and infinity for a positive difference over 0."""
    import torch

    numerator = float(torch.linalg.vector_norm(difference))
    denominator = float(torch.linalg.vector_norm(base))
    if denominator == 0.0:
        return 0.0 if numerator == 0.0 else math.inf
    return numerator / denominator


def json_safe(value: Any) -> Any:
    """Replace non-finite floats with ``"inf"``, ``"-inf"`` or ``"nan"`` so output stays standard JSON."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe(item) for item in value]
    return value


def operator_sample(module: Any, hidden: Any, rms_norm: Callable[..., Any] | None = None) -> tuple[float, float]:
    """Fused error and bfloat16 rounding floor, both relative L2, for one norm input.

    The error compares fused ``rms_norm`` with the module's native forward; the
    floor compares native with an exact float32 computation. Call it only where
    the module's weight is materialized.
    """
    import torch

    fused_kernel = rms_norm or torch.nn.functional.rms_norm
    reference = type(module).forward(module, hidden).float()
    fused = fused_kernel(hidden, (module.weight.numel(),), module.weight, module.variance_epsilon).float()
    values = hidden.float()
    exact = module.weight.float() * values * torch.rsqrt(values.pow(2).mean(-1, keepdim=True) + module.variance_epsilon)
    error = relative_l2(fused - reference, reference)
    floor = relative_l2(reference - exact, exact)
    return error, floor


def observe_inner_forward(module: Any, observer: Callable[[Any, Any], None]) -> Callable[[], None]:
    """Call ``observer(module, hidden)`` inside the norm's forward and return an undo.

    Accelerate-hooked norms are observed in ``_old_forward``, after the hook has
    loaded offloaded weights; others in ``forward``. Install after the fused
    adapter and undo before removing it.
    """
    attribute = "_old_forward" if hasattr(module, "_hf_hook") and hasattr(module, "_old_forward") else "forward"
    inner = getattr(module, attribute)
    previous = module.__dict__.get(attribute)

    def observed(hidden: Any, *args: Any, **kwargs: Any) -> Any:
        observer(module, hidden)
        return inner(hidden, *args, **kwargs)

    setattr(module, attribute, observed)

    def undo() -> None:
        if previous is None:
            delattr(module, attribute)
        else:
            setattr(module, attribute, previous)

    return undo


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real-model gates for batching and fused RMSNorm.")
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--episode", type=int, default=0)
    parser.add_argument("--greedy-tokens", type=int, default=384)
    parser.add_argument("--seeds", type=int, default=5)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    import gc

    import torch
    from physical_ai_dataset_io.lerobot import iter_episodes
    from transformers import LogitsProcessor, LogitsProcessorList

    from evaluation.vlm_judge.backend import GenerationConfig, _batched_sample_generate
    from evaluation.vlm_judge.fused_rmsnorm import FusedDecodeRMSNorm, text_norm_classes
    from evaluation.vlm_judge.prompts import OUTCOME_SYSTEM_PROMPT, parse_outcome_response, render_outcome_prompt
    from evaluation.vlm_judge.service import BackendConfig, JudgeService, ServiceConfig

    (record,) = list(iter_episodes(Path(args.dataset), indices=[args.episode]))
    service = JudgeService(
        ServiceConfig(
            backend=BackendConfig(
                kind="qwen3-vl",
                model_id=str(Path(args.model).resolve()),
                vote_batching=True,
                fused_decode_rmsnorm=False,
            )
        )
    )
    service.warmup()
    backend = service._backend
    frames = service._extract(
        video_paths=record.video_paths,
        from_s=record.from_timestamp,
        to_s=record.to_timestamp,
        video_windows=record.video_windows,
    )
    prompt = {
        "system_prompt": OUTCOME_SYSTEM_PROMPT,
        "user_prompt": render_outcome_prompt(instruction=record.instruction, n_frames=len(frames)),
        "images": frames,
    }
    gates = {}

    greedy = GenerationConfig(max_new_tokens=args.greedy_tokens, temperature=0.0)
    native = backend.generate(**prompt, config=greedy)
    torch.cuda.synchronize()
    gc.collect()
    resident = torch.cuda.memory_allocated()
    rows = backend.generate_samples(**prompt, config=greedy, n=3)
    gc.collect()
    torch.cuda.synchronize()
    gates["batched_rows_identical"] = {
        "passed": len(set(rows)) == 1,
        "rows": len(rows),
        "equal_to_native": [row == native for row in rows],
    }
    leftover = torch.cuda.memory_allocated() - resident
    gates["no_retained_state"] = {"passed": leftover < 64 * 2**20, "leftover_mib": leftover / 2**20}
    native_decision = parse_outcome_response(native)
    decisions = [parse_outcome_response(row) for row in rows]
    gates["parsed_decision"] = {
        "passed": native_decision is not None and all(decision == native_decision for decision in decisions),
        "native": native_decision,
        "batched": decisions,
    }

    class ForceTokens(LogitsProcessor):
        def __init__(self, tokens: Any, start: int) -> None:
            self.tokens = tokens
            self.start = start

        def __call__(self, input_ids: Any, scores: Any) -> Any:
            step = min(input_ids.shape[1] - self.start, len(self.tokens) - 1)
            forced = torch.full_like(scores, float("-inf"))
            forced[:, self.tokens[step]] = 0.0
            return forced

    inputs = backend._prepare_inputs(**prompt)
    length = inputs["input_ids"].shape[1]
    scored = {**backend._generation_kwargs(greedy), "output_logits": True, "return_dict_in_generate": True}
    with backend._model_lock, torch.inference_mode():
        reference = backend._model.generate(**inputs, **scored)
        native_tokens = reference.sequences[0, length:]
        forced = _batched_sample_generate(
            backend._model,
            inputs,
            {**scored, "logits_processor": LogitsProcessorList([ForceTokens(native_tokens, length)])},
            3,
        )
    steps = []
    for step, (native_logits, batched_logits) in enumerate(zip(reference.logits, forced.logits, strict=False)):
        native_scores = native_logits[0].float()
        batched_scores = batched_logits.float()
        top_two = torch.topk(native_scores, 2).values
        steps.append(
            {
                "step": step,
                "gap": float(top_two[0] - top_two[1]),
                "top_matches": [int(token) == int(native_tokens[step]) for token in batched_scores.argmax(-1)],
                "max_abs_logit_difference": float((batched_scores - native_scores).abs().max()),
            }
        )
    disagreements = [item for item in steps if not all(item["top_matches"]) and item["gap"] > NEAR_TIE_GAP]
    lengths = {"native": len(reference.logits), "forced": len(forced.logits), "tokens": len(native_tokens)}
    gates["teacher_forced_scores"] = {
        "passed": len(set(lengths.values())) == 1 and not disagreements,
        "steps": lengths,
        "near_tie_gap": NEAR_TIE_GAP,
        "max_abs_logit_difference": max(item["max_abs_logit_difference"] for item in steps),
        "near_tie_steps": sum(item["gap"] <= NEAR_TIE_GAP for item in steps),
        "tolerated_top_flips": [item for item in steps if not all(item["top_matches"]) and item not in disagreements],
        "disagreements": disagreements,
    }
    del reference, forced, inputs
    gc.collect()

    sampled = GenerationConfig(max_new_tokens=384, temperature=0.6, top_p=0.95)
    batches = []
    for seed in range(args.seeds):
        torch.manual_seed(seed)
        texts = backend.generate_samples(**prompt, config=sampled, n=3)
        batches.append({"distinct": len(set(texts)), "parsed": [parse_outcome_response(t) is not None for t in texts]})
    gates["row_independence"] = {
        "passed": all(batch["distinct"] >= 2 and all(batch["parsed"]) for batch in batches),
        "batches": batches,
    }

    model = backend._model
    names = {module: name for name, module in model.named_modules() if isinstance(module, text_norm_classes())}
    adapter = FusedDecodeRMSNorm(model)
    counts = {"fused": 0, "single_token_forwards": 0, "other_forwards": 0}
    worst_by_module = dict.fromkeys(names.values(), 0.0)
    samples_by_module = dict.fromkeys(names.values(), 0)
    floor_by_module = dict.fromkeys(names.values(), 0.0)
    ratio_by_module = dict.fromkeys(names.values(), 0.0)
    nonfinite_by_module = dict.fromkeys(names.values(), 0)
    native_rms_norm = torch.nn.functional.rms_norm

    def counting_rms_norm(*args: Any, **kwargs: Any) -> Any:
        counts["fused"] += 1
        return native_rms_norm(*args, **kwargs)

    def count_forward(module: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        tokens = kwargs.get("input_ids")
        single = tokens is not None and tokens.shape[1] == 1
        counts["single_token_forwards" if single else "other_forwards"] += 1

    def measure(module: Any, hidden: Any) -> None:
        if hidden.shape[1] != 1:
            return
        error, floor = operator_sample(module, hidden, native_rms_norm)
        if not (math.isfinite(error) and math.isfinite(floor)):
            nonfinite_by_module[names[module]] += 1
        worst_by_module[names[module]] = max(worst_by_module[names[module]], error)
        floor_by_module[names[module]] = max(floor_by_module[names[module]], floor)
        ratio_by_module[names[module]] = max(ratio_by_module[names[module]], floor_ratio(error, floor))
        samples_by_module[names[module]] += 1

    undo_observers = [observe_inner_forward(module, measure) for module in names]
    handles = [model.register_forward_pre_hook(count_forward, with_kwargs=True)]
    torch.nn.functional.rms_norm = counting_rms_norm
    try:
        backend.generate_samples(**prompt, config=GenerationConfig(max_new_tokens=16, temperature=0.0), n=3)
    finally:
        torch.nn.functional.rms_norm = native_rms_norm
        for handle in handles:
            handle.remove()
        for undo in undo_observers:
            undo()
        adapter.remove()
    gates["fused_dispatch"] = {
        "passed": counts["fused"] == len(names) * counts["single_token_forwards"] and counts["other_forwards"] >= 1,
        "counts": counts,
        "targets": len(names),
    }
    worst_by_kind = {}
    for name, error in worst_by_module.items():
        kind = name.rsplit(".", 1)[-1]
        worst_by_kind[kind] = max(worst_by_kind.get(kind, 0.0), error)
    measured = all(samples > 0 for samples in samples_by_module.values())
    nonfinite = sorted(name for name, count in nonfinite_by_module.items() if count)
    gates["operator_relative_l2"] = {
        "passed": measured and not nonfinite and max(ratio_by_module.values()) <= NOISE_FLOOR_FACTOR,
        "non_finite_samples": {name: nonfinite_by_module[name] for name in nonfinite},
        "worst": max(worst_by_module.values()),
        "worst_ratio_to_floor": max(ratio_by_module.values()),
        "floor_range": [min(floor_by_module.values()), max(floor_by_module.values())],
        "over_reference_l2": sorted(name for name, error in worst_by_module.items() if error > REFERENCE_L2),
        "norms_measured": len(worst_by_module),
        "worst_by_kind": worst_by_kind,
        "worst_by_module": worst_by_module,
        "floor_by_module": floor_by_module,
        "worst_ratio_by_module": ratio_by_module,
    }

    summary = {
        "episode_index": args.episode,
        "gpu": torch.cuda.get_device_name(0),
        "gates": gates,
        "passed": all(item["passed"] for item in gates.values()),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(json_safe(summary), indent=1, allow_nan=False) + "\n")
    print(json.dumps({name: item["passed"] for name, item in gates.items()}))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
