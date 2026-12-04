"""Benchmark one in-process judge configuration over a LeRobot episode selection.

Each invocation runs one arm (a combination of inference switches) and one
input variant, excludes the declared warm-ups, resets the Torch seed before
every episode and writes a JSON record per episode. Paths are taken from
arguments; recorded error messages replace them, and any other absolute path,
with placeholders.

Example::

    python evaluation/vlm_judge/benchmarks/benchmark.py \
        --dataset "$DATASET" --model "$MODEL_DIR" --arm votes \
        --selection evaluation/vlm_judge/benchmarks/selection.json \
        --output results/votes-r1.json
"""

from __future__ import annotations

import argparse
import json
import platform
import re
import sys
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ARMS = {
    "baseline": {"vote_batching": False, "fused_decode_rmsnorm": False},
    "votes": {"vote_batching": True, "fused_decode_rmsnorm": False},
    "votes+fused": {"vote_batching": True, "fused_decode_rmsnorm": True},
}
VARIANTS = ("none", "early", "wrong_task")
WRONG_TASK = "Stack the red cube on the green cube"
EARLY_FRACTION = 0.2


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Benchmark one in-process judge configuration.")
    parser.add_argument("--dataset", required=True, help="LeRobot dataset directory")
    parser.add_argument("--model", required=True, help="Local Qwen3-VL model directory")
    parser.add_argument("--arm", choices=sorted(ARMS), required=True)
    parser.add_argument("--variant", choices=VARIANTS, default="none")
    parser.add_argument("--selection", type=Path, help="JSON file with an 'episodes' index list")
    parser.add_argument("--episodes", help="Comma-separated episode indices; overrides --selection")
    parser.add_argument("--warmups", type=int, default=2, help="Excluded warm-up runs of the first episode")
    parser.add_argument("--seed", type=int, default=0, help="Torch seed reset before every episode")
    parser.add_argument("--n-frames", type=int, default=12)
    parser.add_argument("--source-sha", default="unknown", help="Commit under test, recorded in the output")
    parser.add_argument("--output", type=Path, required=True)
    return parser.parse_args(argv)


def episode_indices(args: argparse.Namespace) -> list[int]:
    if args.episodes:
        return [int(token) for token in args.episodes.split(",") if token.strip()]
    if args.selection:
        return [int(index) for index in json.loads(args.selection.read_text())["episodes"]]
    raise SystemExit("Provide --episodes or --selection")


ABSOLUTE_PATH = re.compile(r"(?<![>\w.])(?:[A-Za-z]:)?[/\\][^\s'\"]+")


def redact(message: str, paths: dict[str, Path]) -> str:
    """Replace the dataset and model locations, and any other absolute path, with placeholders."""
    for label, path in paths.items():
        for form in {str(path), str(path.resolve())}:
            message = message.replace(form, f"<{label}>")
    return ABSOLUTE_PATH.sub("<path>", message)[:200]


def variant_inputs(record: Any, variant: str) -> dict[str, Any]:
    """Return ``judge_episode`` keyword arguments for an episode and input variant.

    ``early`` keeps the first 20% of every camera window with the original
    instruction; ``wrong_task`` keeps the full video with an unrelated
    instruction. Both should look like failures but are not labeled.
    """
    instruction = WRONG_TASK if variant == "wrong_task" else record.instruction
    windows = dict(record.video_windows or {})
    start, end = record.from_timestamp, record.to_timestamp
    if variant == "early":
        windows = {view: (lo, lo + EARLY_FRACTION * (hi - lo)) for view, (lo, hi) in windows.items()}
        start = 0.0 if start is None else start
        end = start + EARLY_FRACTION * record.duration_s
    return {
        "episode_id": record.episode_id if variant == "none" else f"{record.episode_id}#{variant}",
        "instruction": instruction,
        "video_paths": record.video_paths,
        "from_s": start,
        "to_s": end,
        "video_windows": windows or None,
        "force": True,
    }


class Recorder:
    """Count model forwards and capture outcome texts without changing behavior."""

    def __init__(self, backend: Any) -> None:
        self.counts: Counter[str] = Counter()
        self.outcome_texts: list[str] = []
        backend._model.register_forward_pre_hook(self._forward, with_kwargs=True)
        native_samples = backend.generate_samples
        native_generate = backend.generate

        def generate_samples(**kwargs: Any) -> list[str]:
            self.counts["sample_calls"] += 1
            texts = native_samples(**kwargs)
            self.outcome_texts.extend(texts)
            return texts

        def generate(**kwargs: Any) -> str:
            self.counts["generate_calls"] += 1
            return native_generate(**kwargs)

        backend.generate_samples = generate_samples
        backend.generate = generate

    def _forward(self, module: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        tokens = kwargs.get("input_ids")
        single = tokens is not None and tokens.shape[1] == 1
        self.counts["single_token_forwards" if single else "context_forwards"] += 1
        if kwargs.get("pixel_values") is not None:
            self.counts["vision_forwards"] += 1

    def reset(self) -> None:
        self.counts.clear()
        self.outcome_texts = []


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    import torch
    import transformers
    from physical_ai_dataset_io.lerobot import iter_episodes

    from evaluation.vlm_judge.service import BackendConfig, FrameConfig, JudgeService, ServiceConfig

    indices = episode_indices(args)
    records = {record.episode_index: record for record in iter_episodes(Path(args.dataset), indices=indices)}
    missing = sorted(set(indices) - set(records))
    if missing:
        raise SystemExit(f"Episodes not found: {missing}")
    private_paths = {"dataset": Path(args.dataset), "model": Path(args.model)}
    service = JudgeService(
        ServiceConfig(
            backend=BackendConfig(kind="qwen3-vl", model_id=str(Path(args.model).resolve()), **ARMS[args.arm]),
            frames=FrameConfig(n_frames=args.n_frames),
        )
    )
    started = time.perf_counter()
    service.warmup()
    load_seconds = time.perf_counter() - started
    backend = service._backend
    recorder = Recorder(backend)

    def run(index: int) -> dict[str, Any]:
        torch.manual_seed(args.seed)
        recorder.reset()
        torch.cuda.synchronize()
        begin = time.perf_counter()
        entry = {"episode_index": index}
        try:
            result = service.judge_episode(**variant_inputs(records[index], args.variant))
            entry["result"] = {key: value for key, value in result.to_dict().items() if key != "judge_model"}
        except Exception as error:
            entry["error"] = type(error).__name__
            entry["error_message"] = redact(str(error), private_paths)
        torch.cuda.synchronize()
        entry["latency_s"] = time.perf_counter() - begin
        entry["counts"] = dict(recorder.counts)
        entry["outcome_texts"] = list(recorder.outcome_texts)
        return entry

    for _ in range(args.warmups):
        run(indices[0])
    torch.cuda.reset_peak_memory_stats()
    episodes = [run(index) for index in indices]
    output = {
        "arm": args.arm,
        "switches": ARMS[args.arm],
        "variant": args.variant,
        "seed": args.seed,
        "warmups": args.warmups,
        "n_frames": args.n_frames,
        "source_sha": args.source_sha,
        "runtime": {
            "python": platform.python_version(),
            "torch": torch.__version__,
            "transformers": transformers.__version__,
            "cuda": torch.version.cuda,
            "gpu": torch.cuda.get_device_name(0),
        },
        "model_load_s": load_seconds,
        "peak_allocated_gib": torch.cuda.max_memory_allocated() / 2**30,
        "peak_reserved_gib": torch.cuda.max_memory_reserved() / 2**30,
        "fused_rmsnorm_active": backend.fused_rmsnorm is not None,
        "episodes": episodes,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, indent=1) + "\n")
    errors = sum("error" in entry for entry in episodes)
    mean = sum(entry["latency_s"] for entry in episodes) / len(episodes)
    print(f"{args.arm} {args.variant}: {len(episodes)} episodes, {errors} errors, mean {mean:.3f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
