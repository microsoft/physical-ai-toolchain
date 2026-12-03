"""Compare benchmark arms and apply the vote-batching and fused-RMSNorm gates.

Inputs are result files from ``benchmark.py``. Each comparison pairs a
candidate with its control for one round; the gate contract is:

* latency (unmodified episodes): candidate mean below control and at least 90%
  of episodes faster, in every round; failure variants report latency only;
* memory (``votes`` against ``baseline``, unmodified episodes): peak allocated
  increase at most 1.5 GiB;
* vote batching (``votes`` against ``baseline``): every structured judgment
  equal on unmodified episodes; on failure variants, the same structured
  judgment or the same error class per episode, or, when ``noise`` pairs
  (baseline at other seeds against baseline) are supplied for the variant, no
  more mismatches than the largest reseeded baseline shows;
* fused RMSNorm (``votes+fused`` against ``votes``): binary outcome and vote
  tally equal on every episode; every changed informative progress array is
  reported, and a mean absolute deviation above 15 points flags the arm for a
  decision instead of failing it.

Example::

    python evaluation/vlm_judge/benchmarks/analyze.py --output summary.json \
        --pair votes:baseline r1/votes.json r1/baseline.json \
        --pair votes:baseline r2/votes.json r2/baseline.json
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

STRUCTURED = (
    "outcome_success",
    "outcome_confidence",
    "outcome_n_valid_votes",
    "progress_per_frame",
    "voc",
    "milestones",
    "failure_mode",
)
FASTER_SHARE = 0.9
MEMORY_LIMIT_GIB = 1.5
FLAG_MAE = 15.0


def nearest_rank(values: Sequence[float], percentile: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(percentile / 100 * len(ordered)) - 1)]


def arm_stats(run: dict[str, Any]) -> dict[str, Any]:
    latencies = [entry["latency_s"] for entry in run["episodes"]]
    single = sum(entry["counts"].get("single_token_forwards", 0) for entry in run["episodes"])
    return {
        "arm": run["arm"],
        "variant": run["variant"],
        "episodes": len(latencies),
        "errors": sum("error" in entry for entry in run["episodes"]),
        "mean_s": statistics.fmean(latencies),
        "median_s": statistics.median(latencies),
        "p95_s": nearest_rank(latencies, 95),
        "peak_allocated_gib": run["peak_allocated_gib"],
        "peak_reserved_gib": run["peak_reserved_gib"],
        "single_token_forwards": single,
    }


def spearman(left: Sequence[int], right: Sequence[int]) -> float | None:
    def ranks(values: Sequence[int]) -> list[float]:
        order = sorted(range(len(values)), key=lambda index: values[index])
        result = [0.0] * len(values)
        position = 0
        while position < len(order):
            end = position
            while end + 1 < len(order) and values[order[end + 1]] == values[order[position]]:
                end += 1
            for index in order[position : end + 1]:
                result[index] = (position + end) / 2
            position = end + 1
        return result

    a, b = ranks(left), ranks(right)
    if len(set(a)) < 2 or len(set(b)) < 2:
        return None
    return statistics.correlation(a, b)


def structured(entry: dict[str, Any]) -> Any:
    if "error" in entry:
        return {"error": entry["error"]}
    return {key: entry["result"].get(key) for key in STRUCTURED}


def compare(candidate: dict[str, Any], control: dict[str, Any], kind: str) -> dict[str, Any]:
    if candidate["variant"] != control["variant"]:
        raise SystemExit("Paired runs must use the same variant")
    controls = {entry["episode_index"]: entry for entry in control["episodes"]}
    pairs = [(entry, controls[entry["episode_index"]]) for entry in candidate["episodes"]]
    savings = [right["latency_s"] - left["latency_s"] for left, right in pairs]
    candidate_stats, control_stats = arm_stats(candidate), arm_stats(control)
    faster = sum(saving > 0 for saving in savings)
    report: dict[str, Any] = {
        "kind": kind,
        "variant": candidate["variant"],
        "candidate": candidate_stats,
        "control": control_stats,
        "mean_change_pct": 100 * (candidate_stats["mean_s"] - control_stats["mean_s"]) / control_stats["mean_s"],
        "median_paired_saving_s": statistics.median(savings),
        "faster": faster,
        "memory_delta_gib": candidate_stats["peak_allocated_gib"] - control_stats["peak_allocated_gib"],
    }
    gates: dict[str, bool] = {}
    if candidate["variant"] == "none":
        gates["latency"] = candidate_stats["mean_s"] < control_stats["mean_s"] and faster >= math.ceil(
            FASTER_SHARE * len(pairs)
        )
    mismatches = [left["episode_index"] for left, right in pairs if structured(left) != structured(right)]
    report["structured_mismatches"] = mismatches
    if kind == "votes":
        if candidate["variant"] == "none":
            gates["memory"] = report["memory_delta_gib"] <= MEMORY_LIMIT_GIB
        gates["equivalence"] = not mismatches
    if kind == "fused":
        binary = [
            left["episode_index"]
            for left, right in pairs
            if ("error" in left) != ("error" in right)
            or (
                "result" in left
                and (
                    left["result"]["outcome_success"] != right["result"]["outcome_success"]
                    or left["result"]["outcome_n_valid_votes"] != right["result"]["outcome_n_valid_votes"]
                )
            )
        ]
        changed = []
        for left, right in pairs:
            if "result" not in left or "result" not in right:
                continue
            a, b = left["result"]["progress_per_frame"], right["result"]["progress_per_frame"]
            if a != b and (any(a) or any(b)):
                mae = statistics.fmean(abs(x - y) for x, y in zip(a, b, strict=True))
                changed.append({"episode_index": left["episode_index"], "mae": mae, "spearman": spearman(a, b)})
        report["binary_or_tally_mismatches"] = binary
        report["changed_informative_progress"] = changed
        report["informative_progress_arrays"] = sum(
            1 for _, right in pairs if "result" in right and any(right["result"]["progress_per_frame"])
        )
        gates["outcome_and_tally"] = not binary
        report["flag_for_decision"] = any(item["mae"] > FLAG_MAE for item in changed)
    report["gates"] = gates
    report["passed"] = all(gates.values())
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare benchmark arms and apply the gates.")
    parser.add_argument(
        "--pair",
        nargs=3,
        action="append",
        metavar=("KIND", "CANDIDATE", "CONTROL"),
        required=True,
        help="KIND is votes:baseline, fused:votes or noise:baseline (baseline reseeded against baseline)",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    comparisons = []
    for kind, candidate, control in args.pair:
        name = kind.split(":")[0]
        if name not in {"votes", "fused", "noise"}:
            raise SystemExit(f"Unknown comparison kind: {kind}")
        report = compare(json.loads(Path(candidate).read_text()), json.loads(Path(control).read_text()), name)
        report["files"] = [Path(candidate).name, Path(control).name]
        comparisons.append(report)
    noise: dict[str, int] = {}
    for item in comparisons:
        if item["kind"] == "noise":
            noise[item["variant"]] = max(noise.get(item["variant"], 0), len(item["structured_mismatches"]))
    for item in comparisons:
        if item["kind"] == "noise":
            item["gates"], item["passed"] = {}, True
        elif item["kind"] == "votes" and item["variant"] != "none" and item["variant"] in noise:
            # Batched rows draw different samples, so split votes can differ like a reseeded baseline does.
            item["noise_mismatches"] = noise[item["variant"]]
            item["gates"]["equivalence"] = len(item["structured_mismatches"]) <= noise[item["variant"]]
            item["passed"] = all(item["gates"].values())
    summary = {"comparisons": comparisons, "passed": all(item["passed"] for item in comparisons)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(summary, indent=1) + "\n")
    for item in comparisons:
        candidate_stats, control_stats = item["candidate"], item["control"]
        print(
            f"{item['kind']:6} {item['variant']:10} {candidate_stats['mean_s']:.3f} vs {control_stats['mean_s']:.3f} s "
            f"({item['mean_change_pct']:+.1f}%), faster {item['faster']}/{candidate_stats['episodes']}, "
            f"mem {item['memory_delta_gib']:+.2f} GiB, gates {item['gates']}"
        )
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
