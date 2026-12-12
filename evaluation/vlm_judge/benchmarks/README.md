---
title: VLM judge eager-mode inference benchmark
description: Measured latency, memory and output effects of batched outcome votes and decode-only fused RMSNorm in the in-process Qwen3-VL judge
ms.date: 2026-12-03
---

This folder holds the GPU benchmark for the two in-process inference optimizations
of the `qwen3-vl` judge backend, and the report of its first run. Vote batching
is on by default and decode-only fused RMSNorm is opt-in; see
[in-process inference optimizations](../README.md#in-process-inference-optimizations)
for what they do and how to switch them.

## 📊 Results at a glance

On an RTX 5090 with Qwen3-VL-4B in bfloat16, over 30 UR10 episodes and two rounds
run in opposite order:

| Configuration                        | Mean episode latency | Median          | p95 (nearest rank) | Peak allocated |
|--------------------------------------|----------------------|-----------------|--------------------|----------------|
| `baseline` (both off)                | 6.484 / 6.489 s      | 6.358 / 6.460 s | 7.170 / 6.980 s    | 9.70 GiB       |
| `votes` (vote batching, the default) | 3.595 / 3.590 s      | 3.484 / 3.512 s | 4.083 / 4.035 s    | 10.52 GiB      |
| `votes+fused` (fused opted in)       | 3.004 / 3.040 s      | 2.901 / 2.967 s | 3.787 / 4.327 s    | 10.52 GiB      |

Values are round 1 / round 2.

Vote batching cut mean latency by 44.6% and 44.7%. All 30 episodes were faster in
both rounds, and every structured judgment matched the baseline exactly.
Single-token model forwards fell from 5,002 to 2,554, and context forwards from 121
to 61. Peak allocated memory rose by 0.82 GiB.

Fused RMSNorm, on top of vote batching, cut a further 16.4% and 15.3%, with 29 of 30
episodes faster in each round. Binary outcomes and vote splits were unchanged. GVL
progress arrays changed on episodes 130 and 188, two of the nine episodes whose
arrays were not all zeros. Memory was unchanged. The fused gain depends on GPU
architecture and memory bandwidth: a reviewer measured about 3% on an A10, with
larger progress drift there (mean absolute deviation up to 57 points).

Together, both optimizations run an episode in about 3.0 s against 6.5 s; the
default, vote batching alone, runs it in about 3.6 s.

These percentages come from this campaign only. Do not combine them with figures
from other campaigns.

## 🔧 What changed

The judge asks for three sampled outcome votes per episode. Before this change,
each vote was a separate `generate` call that repeated input preparation, the
vision encoder and the 4,916-token prefill.

### Vote batching

The scorer now asks the backend for all votes in one `generate_samples` call. The
Qwen backend prepares the inputs once and runs one forward pass over every prompt
token but the last, including vision. It then repeats the KV cache to one row per
vote and decodes all rows together from the last prompt token, each row sampling
independently. Other backends keep looping over `generate`.

### Decode-only fused RMSNorm

During single-token decode steps, the 145 Qwen text RMSNorm modules call PyTorch's
fused `rms_norm`, replacing several small eager kernels with one. Prefill, vision,
weights, epsilon and dtype are unchanged. The decision to fuse is made per thread,
so concurrent judgments cannot route each other's prefill through the fused path.

### Concurrency

Qwen keeps multimodal position state on the model between prefill and decode, so
the backend serializes model calls with a lock.

## 🧪 Method

| Item     | Setting                                                                                                                                           |
|----------|---------------------------------------------------------------------------------------------------------------------------------------------------|
| Hardware | NVIDIA GeForce RTX 5090 (SM120, about 32 GB)                                                                                                      |
| Runtime  | Python 3.12.3, Torch 2.14.1+cu130, Transformers 5.20.2, CUDA 13.0                                                                                 |
| Model    | `Qwen/Qwen3-VL-4B-Instruct` at `ebb281ec70b05090aa6165b016eac8ec08e71b17`, bfloat16, local offline copy                                           |
| Source   | Commit `144bfb9b3ac0e253db217c9d57e5cd227a5215c4` of this branch, in an isolated runtime                                                          |
| Dataset  | 30 episodes of a 246-episode UR10 gear pick-and-place LeRobot v2.1 dataset ([selection.json](selection.json)); two cameras, 12 frames per view    |
| Agent    | Default `AgentConfig`: three outcome votes at temperature 0.6 and top-p 0.95, GVL process scoring, conditional milestones and failure attribution |
| Seeding  | `torch.manual_seed(0)` before every episode in every arm                                                                                          |
| Warm-up  | Two excluded runs of the first episode per arm, then peak-memory counters reset                                                                   |
| Timing   | Complete `JudgeService.judge_episode(force=True)` wall time with CUDA synchronization, including frame extraction                                 |
| Rounds   | Round 1: `baseline`, `votes`, `votes+fused`. Round 2: the reverse order                                                                           |

The dataset checksums (759 files) passed before and after the campaign, and the GPU
had no other processes during it.

The latency campaign ran at commit `144bfb9b`. Later commits moved dispatch
counting out of the fused adapter, simplified the batched-vote path and made fused
RMSNorm opt-in, without changing what either optimization computes. The real-model
checks below last passed on this branch's source after the batched-vote checks were
revised, with the operator check covering all 145 text norms.

### Running it

Run from the repository root in an environment with the `qwen3-vl` extra, with
`PYTHONPATH` set to the repository root. These commands reproduce the full campaign
and write the file names that [summary.json](summary.json) records.

```bash
B=evaluation/vlm_judge/benchmarks
run() {  # name arm variant seed
  python "$B/benchmark.py" --dataset "$DATASET" --model "$MODEL_DIR" --arm "$2" \
    --variant "$3" --seed "$4" --selection "$B/selection.json" --output "results/$1.json"
}
python "$B/gates.py" --dataset "$DATASET" --model "$MODEL_DIR" --output results/gates.json

# Round 1, then round 2 in reverse order
run r1-baseline baseline none 0
run r1-votes votes none 0
run r1-votes-fused votes+fused none 0
run r2-votes-fused votes+fused none 0
run r2-votes votes none 0
run r2-baseline baseline none 0

# Failure variants, with reseeded baselines for the noise tolerance
for variant in early wrong_task; do
  run "v-$variant-baseline" baseline "$variant" 0
  run "v-$variant-votes" votes "$variant" 0
  run "v-$variant-baseline-seed1" baseline "$variant" 1
done
run v-early-baseline-seed2 baseline early 2
run v-early-baseline-seed3 baseline early 3

python "$B/analyze.py" --output results/summary.json \
  --pair votes:baseline results/r1-votes.json results/r1-baseline.json \
  --pair votes:baseline results/r2-votes.json results/r2-baseline.json \
  --pair fused:votes results/r1-votes-fused.json results/r1-votes.json \
  --pair fused:votes results/r2-votes-fused.json results/r2-votes.json \
  --pair votes:baseline results/v-early-votes.json results/v-early-baseline.json \
  --pair noise:baseline results/v-early-baseline-seed1.json results/v-early-baseline.json \
  --pair noise:baseline results/v-early-baseline-seed2.json results/v-early-baseline.json \
  --pair noise:baseline results/v-early-baseline-seed3.json results/v-early-baseline.json \
  --pair votes:baseline results/v-wrong_task-votes.json results/v-wrong_task-baseline.json \
  --pair noise:baseline results/v-wrong_task-baseline-seed1.json results/v-wrong_task-baseline.json
```

The analyzer evaluates noise pairs before the variant comparisons that use them,
whatever their order on the command line. It refuses pairs whose arms do not
match the declared kind, whose seeds break the pairing rules, or whose episode
sets differ. Recorded error messages replace the dataset and model locations, and
any other absolute path, with placeholders.

| File                                       | Purpose                                                                             |
|--------------------------------------------|-------------------------------------------------------------------------------------|
| [benchmark.py](benchmark.py)               | Runs one arm and input variant; records results, latency, forward counts and memory |
| [analyze.py](analyze.py)                   | Pairs arms, computes statistics and applies the gates below                         |
| [gates.py](gates.py)                       | Real-model checks of the shipped classes                                            |
| [episode_batching.py](episode_batching.py) | Diagnostic for batching across episodes                                             |
| [summary.json](summary.json)               | Analyzer output for this run                                                        |

## ✅ Gates

### Real-model checks

Run on episode 0 through the production `Qwen3VLBackend` and
`FusedDecodeRMSNorm`, with no experiment code:

| Check                                                                                                         | Result                        |
|---------------------------------------------------------------------------------------------------------------|-------------------------------|
| Batched rows identical: three greedy rows from one batched call match each other exactly                      | Passed                        |
| Teacher-forced scores: forced along native greedy tokens, top token matches unless native's top-2 gap ≤ 0.5   | Passed (46 steps, max Δ 0.45) |
| Parsed decision: `parse_outcome_response` gives native's decision for every batched row                       | Passed (success, 3 of 3)      |
| No retained state: allocated memory returns to its level before the batched call                              | Passed (0.0 MiB left over)    |
| Row independence: five seeds, each batch with three distinct, parseable rows                                  | Passed (5 of 5)               |
| Fused dispatch: fused calls equal 145 norms × 16 single-token forwards, prefill native                        | Passed (2,320 fused calls)    |
| Operator accuracy: fused against native relative L2 on every text norm, within 2× its bfloat16 rounding floor | Passed (worst paired 1.83×)   |

Batched decode runs bfloat16 kernels with a different batch shape from native
batch-one generation, so greedy tokens can differ at near-ties; exact token equality
with native is hardware dependent. On this RTX 5090, all three rows also matched
native's 46-token answer exactly, and 4 of the 46 steps were near-ties (top-2 logit
gap at most 0.5). A reviewer's A10 (Ampere, CUDA 12.6 build) run diverged from native
at near-ties on 2 of 5 episodes, always with the same parsed answer. The gate
therefore checks scores along native's tokens and the parsed decision rather than
exact tokens. The largest logit difference along native's tokens was 0.45.

The operator check covers all 145 text norms over 16 decode steps of three rows.
For each norm, the rounding floor is the relative L2 difference between native
bfloat16 output and an exact float32 computation, 0.23% to 0.47% across norms.
Fused output differed from native by at most 0.534% (median 0.34%). By norm kind,
the worst values were 0.35% for `q_norm`, 0.49% for `k_norm`, 0.50% for
`input_layernorm`, 0.53% for `post_attention_layernorm` and 0.38% for the final
`norm`. Three norms exceed the 0.5% reference the gate used before
(`layers.2.post_attention_layernorm`, `layers.4.post_attention_layernorm` and
`layers.18.input_layernorm`). That reference was set when the check sampled only
the first norm, which measured 0.30%. Because it sits near bfloat16's own rounding,
the check now compares each decode activation's fused error with that same
activation's rounding floor and gates on the worst paired ratio per norm. The worst
was 1.83×, on `layers.6.post_attention_layernorm`. A zero floor passes only with
zero error.

### MoE text norm check

Fused RMSNorm also targets `Qwen3VLMoeTextRMSNorm`, the text norm class of the
Qwen3-VL MoE models. A module-level check ran on the same RTX 5090 in bfloat16,
with 17 real MoE norm modules in the 30B-A3B text layout (hidden size 2048, head
dimension 128) and synthetic heavy-tailed activations. It used the same
measurement and paired floor rule as the operator check above, and ran once with
every norm on the GPU and once with eight norms offloaded through Accelerate.

Both runs passed. Prefill stayed native, decode made all 272 expected fused calls
(17 norms over 16 steps), and the worst paired error was 1.67× its rounding floor,
within the 2× limit. After teardown, outputs were bitwise equal to native.

This covers dispatch, teardown and operator accuracy only. Full-model
Qwen3-VL-30B-A3B accuracy and speedup were not tested.

### Campaign gates

| Gate                                      | Condition                                                                                           | Result                                                                                                |
|-------------------------------------------|-----------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------|
| Latency, `votes` and `votes+fused`        | Mean lower than the paired control and at least 27 of 30 episodes faster, in both rounds            | Passed: 30/30 and 30/30; 29/30 and 29/30                                                              |
| Memory, `votes`                           | Peak allocated increase at most 1.5 GiB                                                             | Passed: +0.82 GiB                                                                                     |
| Equivalence, `votes`, unmodified episodes | Every structured judgment equal to `baseline`                                                       | Passed: 30/30 in both rounds                                                                          |
| Outcomes, `votes+fused`                   | Binary outcome, valid-vote count and vote split equal to `votes`                                    | Passed: 30/30 in both rounds                                                                          |
| Progress drift, `votes+fused`             | Report every changed informative GVL array; flag for review if any mean deviation exceeds 15 points | Reported, not flagged (see below)                                                                     |
| Equivalence, `votes`, failure variants    | No more mismatches against `baseline` than a reseeded `baseline` shows                              | Passed: `early` 6 mismatches against 4 to 8 across three reseeded baselines; `wrong_task` 0 against 0 |

## 🔍 Output effects

### Fused RMSNorm progress drift

The fused kernel rounds differently from the native float32 path, which can flip
close greedy tokens in the GVL response. Both rounds changed the same two arrays:

| Episode | Mean absolute deviation | Spearman correlation with `votes` |
|---------|-------------------------|-----------------------------------|
| 130     | 3.3 points              | 0.99                              |
| 188     | 14.0 points             | 0.66                              |

Twenty-one of the 30 progress arrays are all zeros in every arm, so only 9 can show
drift. The same two episodes changed in an earlier campaign with the same kernel.

### Failure variants

The sample episodes all succeed and have no human labels, so failure paths were
exercised with constructed variants of every episode. They are meant to look like
failures, but they are not ground truth.

* `early`: the first 20% of each camera window, with the original instruction.
* `wrong_task`: the full video with an unrelated instruction.

`early` produces close outcome votes, which sampling can flip. Rerunning the plain
baseline with seeds 1, 2 and 3 changed 5, 8 and 4 of the 30 structured judgments
against seed 0. Vote batching changed 6, inside that range, so the gate measures
vote batching against how much the baseline already varies between seeds. All six
differences are close votes moving between 2-1 and 3-0. On one episode a 2-1 vote
went the other way, which a reseeded baseline also does on other episodes. The
distributions match:

| Arm                      | Success | Failure  | Error | Split votes |
|--------------------------|---------|----------|-------|-------------|
| `baseline`, seeds 0 to 3 | 9 to 12 | 17 to 20 | 1     | 4 to 5      |
| `votes`, seed 0          | 9       | 20       | 1     | 5           |

The single `early` error is the same empty-milestone failure described next, in
both arms.

The original gate required per-episode parity with `baseline` on the variants, and
`early` failed it. The seed-noise rule was adopted after that and accepted as a
deliberate change. It rests on four baseline seeds, so its tolerance is a
small-sample estimate.

On `wrong_task`, every judgment ended in the same error in both arms. The outcome
votes are unanimous failures; the milestone step then returns an empty list, which
the judge rejects. This is pre-existing behavior, unchanged here. Because milestone
and failure-attribution calls are still batch one, the latency gain on failure
paths is smaller where those calls run: `early` fell 18.4% (12.53 to 10.22 s) and
`wrong_task` fell 43.0% (8.36 to 4.76 s).

## 📦 Episode-level batching assessment

This part measures whether batching across episodes would help further. No
production code batches across episodes.

### GVL decode across episodes

The GVL request of 12 episodes, run greedily as left-padded batches:

| Batch size | Seconds per episode | Outputs equal to batch one |
|------------|---------------------|----------------------------|
| 1          | 0.871               | 12 of 12                   |
| 2          | 0.664               | 11 of 12                   |
| 4          | 0.551               | 12 of 12                   |

Batching four GVL requests saves about 0.32 s per episode, about 11% of the 3.0 s
with both optimizations. Prefill is compute-bound and does not batch, so the gain
comes from decode. One output at batch size 2 differed from batch one, which padding and
numerics can cause.

### Two judgments at once

Judging the same 12 episodes from two threads on one service, as viewer jobs do at
`VLM_JUDGE_CAPACITY=2`, took 2.15 s per episode against 2.99 s sequentially, and all
12 structured judgments matched. Model calls stay serialized, so the gain comes from
overlapping frame extraction and input preparation with GPU work. The agreement
figure is RNG-sensitive: both threads reset the process-global Torch seed without
a lock around sampling, so it is a smoke check, not a determinism result.

### Recommendation

Setting `VLM_JUDGE_CAPACITY=2` already gives about 28% more
throughput with no code change, at the cost of a second set of decoded frames in
host memory. A production cross-episode batcher would add roughly another 0.3 s per
episode. It would need a scheduler that collects requests across job threads,
left-padded multimodal batching and a drift check, so it is left as a follow-up.

## ⚠️ Limits

* One GPU, one model and one dataset. Other GPUs, larger models or longer videos can
  change the gains.
* The reference outputs are model-derived and the success episodes all succeed.
  Agreement with the baseline is not accuracy.
* Batched votes draw a different random stream, so raw vote explanations differ
  from sequential sampling even when the structured judgment matches.
* Two rounds per comparison; p95 is the noisiest statistic (the fused arm's p95 rose
  in round 2 while its mean and median fell).
* Memory figures are for three votes and one judgment at a time. Each concurrent
  judgment needs its own vote rows.

## 🎯 Recommended defaults

Keep vote batching on by default for the `qwen3-vl` backend: it nearly halves episode
latency without changing any structured judgment. Keep decode-only fused RMSNorm
opt-in. It was about 15% faster on top of vote batching on the RTX 5090 but about 3%
on an A10, and it shifts some GVL progress arrays, by up to 57 points on the A10.
Opting in also recomputes cached judgments once and requires
resubmitting saved jobs. Opt in on CUDA hosts with bfloat16 where the measured gain
justifies that drift; on CPU-only hosts or with `device_map=cpu`, an opt-in falls back to
native RMSNorm with a warning.
