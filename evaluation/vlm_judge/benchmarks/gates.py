"""Real-model gates for batched outcome votes and decode-only fused RMSNorm.

Runs on a CUDA GPU against the production classes only:

* greedy parity: every batched row equals native batch-one generation;
* row independence: sampled batches contain distinct, individually parseable rows;
* no retained state: batched calls release their cache rows;
* fused dispatch: fused RMSNorm runs only in single-token forwards, once per
  target norm per decode step;
* operator accuracy: fused against native relative L2 at most 0.5% per norm on
  real decode activations.

Example::

    python evaluation/vlm_judge/benchmarks/gates.py --dataset "$DATASET" \
        --model "$MODEL_DIR" --episode 0 --output results/gates.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

RELATIVE_L2_LIMIT = 0.005


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real-model gates for batching and fused RMSNorm.")
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--episode", type=int, default=0)
    parser.add_argument("--greedy-tokens", type=int, default=48)
    parser.add_argument("--seeds", type=int, default=5)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    import gc

    import torch
    from physical_ai_dataset_io.lerobot import iter_episodes

    from evaluation.vlm_judge.backend import GenerationConfig
    from evaluation.vlm_judge.fused_rmsnorm import FusedDecodeRMSNorm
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
    gates: dict[str, Any] = {}

    greedy = GenerationConfig(max_new_tokens=args.greedy_tokens, temperature=0.0)
    native = backend.generate(**prompt, config=greedy)
    torch.cuda.synchronize()
    gc.collect()
    resident = torch.cuda.memory_allocated()
    rows = backend.generate_samples(**prompt, config=greedy, n=3)
    gc.collect()
    torch.cuda.synchronize()
    gates["greedy_parity"] = {"passed": all(row == native for row in rows), "rows": len(rows)}
    leftover = torch.cuda.memory_allocated() - resident
    gates["no_retained_state"] = {"passed": leftover < 64 * 2**20, "leftover_mib": leftover / 2**20}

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
    targets = [module for module in model.modules() if type(module).__name__ == "Qwen3VLTextRMSNorm"]
    adapter = FusedDecodeRMSNorm(model)
    captured: list[tuple[Any, Any]] = []
    counts = {"fused": 0, "single_token_forwards": 0, "other_forwards": 0}
    native_rms_norm = torch.nn.functional.rms_norm

    def counting_rms_norm(*args: Any, **kwargs: Any) -> Any:
        counts["fused"] += 1
        return native_rms_norm(*args, **kwargs)

    def count_forward(module: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        tokens = kwargs.get("input_ids")
        single = tokens is not None and tokens.shape[1] == 1
        counts["single_token_forwards" if single else "other_forwards"] += 1

    handles = [
        targets[0].register_forward_pre_hook(lambda module, inputs: captured.append((module, inputs[0].detach()))),
        model.register_forward_pre_hook(count_forward, with_kwargs=True),
    ]
    torch.nn.functional.rms_norm = counting_rms_norm
    try:
        backend.generate_samples(**prompt, config=GenerationConfig(max_new_tokens=16, temperature=0.0), n=3)
    finally:
        torch.nn.functional.rms_norm = native_rms_norm
        for handle in handles:
            handle.remove()
    gates["fused_dispatch"] = {
        "passed": counts["fused"] == len(targets) * counts["single_token_forwards"] and counts["other_forwards"] >= 1,
        "counts": counts,
        "targets": len(targets),
    }
    worst = 0.0
    adapter.remove()
    with torch.inference_mode():
        for module, hidden in captured:
            if hidden.shape[1] != 1:
                continue
            reference = module(hidden).float()
            fused = torch.nn.functional.rms_norm(
                hidden, (module.weight.numel(),), module.weight, module.variance_epsilon
            ).float()
            worst = max(worst, float(torch.linalg.vector_norm(fused - reference) / torch.linalg.vector_norm(reference)))
    gates["operator_relative_l2"] = {
        "passed": bool(captured) and worst <= RELATIVE_L2_LIMIT,
        "worst": worst,
        "decode_samples": sum(hidden.shape[1] == 1 for _, hidden in captured),
    }

    summary = {
        "episode_index": args.episode,
        "gpu": torch.cuda.get_device_name(0),
        "gates": gates,
        "passed": all(item["passed"] for item in gates.values()),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(summary, indent=1) + "\n")
    print(json.dumps({name: item["passed"] for name, item in gates.items()}))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
