"""Assess episode-level batching for the in-process judge (diagnostic, no production change).

Two measurements on a CUDA GPU:

* ``gvl``: the GVL process-scoring request of ``k`` episodes decoded as one
  left-padded batch against ``k`` sequential batch-one calls (greedy), with
  per-episode output agreement;
* ``capacity``: complete judgments from two threads sharing one service, the
  way viewer jobs run at ``VLM_JUDGE_CAPACITY=2``, against the same episodes
  judged sequentially, with per-episode structured agreement.

The structured agreement is RNG-sensitive: both threads reset the process-global
Torch seed and then sample their outcome votes without a lock around seeding, so
one thread's reset can land between the other's samples. Disagreement there can
come from RNG interleaving rather than from sharing the service; treat it as a
smoke check, not a determinism result.

Example::

    python evaluation/vlm_judge/benchmarks/episode_batching.py --dataset "$DATASET" \
        --model "$MODEL_DIR" --episodes 0,1,2,25,46,51,63,72 --output results/episode-batching.json
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Assess episode-level batching.")
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--episodes", required=True, help="Comma-separated indices; a multiple of 4 works best")
    parser.add_argument("--batch-sizes", default="1,2,4")
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    import torch
    from physical_ai_dataset_io.lerobot import iter_episodes

    from evaluation.vlm_judge.prompts import PROCESS_SYSTEM_PROMPT, render_process_prompt, shuffle_with_anchor
    from evaluation.vlm_judge.service import BackendConfig, JudgeService, ServiceConfig

    indices = [int(token) for token in args.episodes.split(",")]
    records = {record.episode_index: record for record in iter_episodes(Path(args.dataset), indices=indices)}
    service = JudgeService(
        ServiceConfig(backend=BackendConfig(kind="qwen3-vl", model_id=str(Path(args.model).resolve())))
    )
    service.warmup()
    backend = service._backend
    model, processor = backend._model, backend._processor

    def gvl_request(index: int) -> tuple[str, list[Any]]:
        record = records[index]
        frames = service._extract(
            video_paths=record.video_paths,
            from_s=record.from_timestamp,
            to_s=record.to_timestamp,
            video_windows=record.video_windows,
        )
        order = shuffle_with_anchor(len(frames), rng=random.Random(0))
        messages = [
            {"role": "system", "content": [{"type": "text", "text": PROCESS_SYSTEM_PROMPT}]},
            {
                "role": "user",
                "content": [
                    *[{"type": "image", "image": frames[i]} for i in order],
                    {
                        "type": "text",
                        "text": render_process_prompt(instruction=record.instruction, n_frames=len(frames)),
                    },
                ],
            },
        ]
        text = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        return text, [frames[i] for i in order]

    requests = {index: gvl_request(index) for index in indices}
    processor.tokenizer.padding_side = "left"

    def decode_batch(batch: list[int]) -> tuple[float, list[str], int]:
        inputs = processor(
            text=[requests[i][0] for i in batch],
            images=[image for i in batch for image in requests[i][1]],
            return_tensors="pt",
            padding=True,
        )
        inputs = {key: value.to(model.device) for key, value in inputs.items()}
        torch.cuda.synchronize()
        begin = time.perf_counter()
        with torch.inference_mode():
            output = model.generate(**inputs, max_new_tokens=512, do_sample=False)
        torch.cuda.synchronize()
        elapsed = time.perf_counter() - begin
        texts = processor.batch_decode(output[:, inputs["input_ids"].shape[1] :], skip_special_tokens=True)
        return (
            elapsed,
            texts,
            int((output[:, inputs["input_ids"].shape[1] :] != processor.tokenizer.pad_token_id).sum()),
        )

    decode_batch(indices[:1])
    reference = {index: decode_batch([index])[1][0] for index in indices}
    gvl = []
    for size in [int(token) for token in args.batch_sizes.split(",")]:
        groups = [indices[i : i + size] for i in range(0, len(indices) - size + 1, size)]
        for repeat in range(args.repeats):
            seconds, agree, tokens = 0.0, 0, 0
            for group in groups:
                elapsed, texts, generated = decode_batch(group)
                seconds += elapsed
                tokens += generated
                agree += sum(text == reference[index] for index, text in zip(group, texts, strict=True))
            episodes = size * len(groups)
            gvl.append(
                {
                    "batch_size": size,
                    "repeat": repeat,
                    "episodes": episodes,
                    "seconds_per_episode": seconds / episodes,
                    "generated_tokens": tokens,
                    "outputs_equal_to_batch_one": agree,
                }
            )

    def judge(index: int) -> tuple[float, dict[str, Any]]:
        record = records[index]
        torch.manual_seed(0)
        begin = time.perf_counter()
        result = service.judge_episode(
            episode_id=record.episode_id,
            instruction=record.instruction,
            video_paths=record.video_paths,
            from_s=record.from_timestamp,
            to_s=record.to_timestamp,
            video_windows=record.video_windows,
            force=True,
        )
        return time.perf_counter() - begin, result.to_dict()

    begin = time.perf_counter()
    sequential = {index: judge(index)[1] for index in indices}
    sequential_seconds = time.perf_counter() - begin
    begin = time.perf_counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        concurrent = dict(zip(indices, (result for _, result in pool.map(judge, indices)), strict=True))
    concurrent_seconds = time.perf_counter() - begin
    keys = ("outcome_success", "outcome_n_valid_votes", "outcome_confidence", "progress_per_frame", "milestones")
    agreement = sum(all(sequential[index][key] == concurrent[index][key] for key in keys) for index in indices)
    summary = {
        "episodes": indices,
        "gpu": torch.cuda.get_device_name(0),
        "gvl_batching": gvl,
        "capacity": {
            "sequential_s_per_episode": sequential_seconds / len(indices),
            "two_threads_s_per_episode": concurrent_seconds / len(indices),
            "structured_agreement": agreement,
            "note": "Threads share one model; model calls are serialized per backend, so only host work overlaps.",
        },
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(summary, indent=1) + "\n")
    print(json.dumps({"gvl": gvl, "capacity": summary["capacity"]}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
