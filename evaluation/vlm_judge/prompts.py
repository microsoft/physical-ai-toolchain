"""Prompt templates and parsers for VLM-as-judge evaluation.

Two prompt patterns:

* ``OUTCOME_MCQ`` — two-pass multiple-choice for binary task success with
  N-sample self-consistency voting (Cosmos-Reason1 protocol, arXiv:2503.15558).
* ``PROCESS_GVL`` — shuffle-and-rank dense per-frame progress (GVL,
  arXiv:2411.04549). Frame 0 is anchored; the remaining frames are presented
  in random order; the resulting Value-Order Correlation (VOC) is the
  process-reward signal and a low-cost trajectory-quality metric.
"""

from __future__ import annotations

import json
import random
import re

PROMPT_VERSION = "outcome-mcq-v1+gvl-process-v3+milestones-v1+failuremode-v1"


# -------------------------------------------------------------------------
# Outcome MCQ
# -------------------------------------------------------------------------


OUTCOME_SYSTEM_PROMPT = (
    "You are a strict evaluator of robot manipulation task videos. "
    "You answer in the exact format requested and never add commentary."
)


OUTCOME_USER_TEMPLATE = """\
Watch the {n_frames} frames presented in chronological order.

TASK INSTRUCTION: {instruction}

Decide whether the robot SUCCESSFULLY completed the stated task by the final frame.

Reasoning rules:
- "SUCCESS" requires that the desired terminal state is clearly visible in the last few frames.
- "FAILURE" if the task is incomplete, the robot drops or misses the target, or the final state is wrong.
- A partial attempt without the final goal state is FAILURE.

Reason briefly inside <think>...</think> (max 200 tokens), then output exactly one of:

  <answer>A</answer>   - SUCCESS
  <answer>B</answer>   - FAILURE

Do not output anything after </answer>."""


_ANSWER_RE = re.compile(r"<answer>\s*([AB])\s*</answer>", re.IGNORECASE)
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CLOSE_THINK_RE = re.compile(r"</think>", re.IGNORECASE)
_OPEN_THINK_RE = re.compile(r"<think>", re.IGNORECASE)


def _strip_reasoning(text: str) -> str:
    """Remove completed, echoed-then-closed, and truncated ``<think>`` blocks."""
    cleaned = _THINK_RE.sub("", text)
    closing = list(_CLOSE_THINK_RE.finditer(cleaned))
    if closing:
        cleaned = cleaned[closing[-1].end() :]
    opening = _OPEN_THINK_RE.search(cleaned)
    if opening:
        cleaned = cleaned[: opening.start()]
    return cleaned


def render_outcome_prompt(*, instruction: str, n_frames: int) -> str:
    return OUTCOME_USER_TEMPLATE.format(instruction=instruction, n_frames=n_frames)


def parse_outcome_response(text: str) -> bool | None:
    """Return ``True`` (SUCCESS), ``False`` (FAILURE), or ``None`` on format violation."""
    cleaned = _strip_reasoning(text or "")
    answers = {match.group(1).upper() for match in _ANSWER_RE.finditer(cleaned)}
    if len(answers) != 1:
        return None
    return next(iter(answers)) == "A"


# -------------------------------------------------------------------------
# Process — GVL shuffle-and-rank
# -------------------------------------------------------------------------


PROCESS_SYSTEM_PROMPT = (
    "You estimate task-completion progress at each frame of a robot manipulation video. "
    "You always output a strict JSON array and nothing else."
)


PROCESS_USER_TEMPLATE = """\
You will see {n_frames} frames sampled from a robot manipulation episode.

The first frame shown is the FIRST frame of the trajectory (anchored at progress 0). \
The remaining {n_shuffled} frames are presented in RANDOM ORDER (NOT chronological).

TASK INSTRUCTION: {instruction}

For each frame index i = 1..{n_frames} in the order shown, output an integer 0-100 \
estimating how much of the task is completed in that frame:
  - 0 = nothing of the task is yet started.
  - 100 = the task is fully complete and the goal state is achieved.
  - Intermediate values reflect the visible progress (approach, grasp, transport, place).

Output ONLY a single JSON array of {n_frames} integers and nothing else. Example:

    {example}
"""


def _process_example(n_frames: int, *, shuffled: bool = False) -> str:
    scores = [round(index * 100 / max(1, n_frames - 1)) for index in range(n_frames)]
    if shuffled:
        remaining = scores[1:]
        random.Random(0).shuffle(remaining)
        scores[1:] = remaining
    return json.dumps(scores)


def render_process_prompt(*, instruction: str, n_frames: int) -> str:
    return PROCESS_USER_TEMPLATE.format(
        instruction=instruction,
        n_frames=n_frames,
        n_shuffled=max(0, n_frames - 1),
        example=_process_example(n_frames, shuffled=True),
    )


CHRONOLOGICAL_PROCESS_USER_TEMPLATE = """\
You will see {n_frames} frames sampled from a robot manipulation episode, in \
CHRONOLOGICAL order (frame 1 first, frame {n_frames} last).

TASK INSTRUCTION: {instruction}

For each frame index i = 1..{n_frames} in the order shown, output an integer 0-100 \
estimating how much of the task is completed in that frame:
  - 0 = nothing of the task is yet started.
  - 100 = the task is fully complete and the goal state is achieved.
  - Intermediate values reflect the visible progress (approach, grasp, transport, place).

Output ONLY a single JSON array of {n_frames} integers and nothing else. Example:

    {example}
"""


def render_chronological_process_prompt(*, instruction: str, n_frames: int) -> str:
    return CHRONOLOGICAL_PROCESS_USER_TEMPLATE.format(
        instruction=instruction, n_frames=n_frames, example=_process_example(n_frames)
    )


def render_process_repair_prompt(*, original_prompt: str, n_frames: int) -> str:
    """Request one complete replacement response without repeating untrusted model text."""
    positions = ", ".join(str(index) for index in range(1, n_frames + 1))
    return (
        f"{original_prompt}\nThe previous response did not satisfy the required format. "
        f"Re-evaluate every displayed frame and return exactly {n_frames} integers in a single JSON array. "
        f"Required frame positions, in the unchanged display order: {positions}. "
        "Include the first frame; do not omit or combine frames, even when their progress is identical. "
        "Every value must be an integer from 0 to 100. Count the entries before responding. "
        "Output the complete replacement array only, with no explanation."
    )


_JSON_ARRAY_RE = re.compile(r"\[[^\[\]]*\]", re.DOTALL)


def parse_process_response(text: str, *, n_frames: int) -> list[int] | None:
    """Extract exactly the requested integer scores without inventing or coercing values."""
    if not text:
        return None
    cleaned = _strip_reasoning(text)
    match = _JSON_ARRAY_RE.search(cleaned)
    if match is None:
        return None
    try:
        values = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(values, list) or len(values) != n_frames:
        return None
    if any(type(value) is not int or not 0 <= value <= 100 for value in values):
        return None
    return values


def shuffle_with_anchor(
    n_frames: int,
    *,
    rng: random.Random | None = None,
) -> list[int]:
    """Return an ordering with index 0 fixed first and the rest randomly permuted."""
    if n_frames <= 0:
        raise ValueError(f"n_frames must be positive, got {n_frames}")
    rng = rng or random.Random(0)
    tail = list(range(1, n_frames))
    rng.shuffle(tail)
    return [0, *tail]


# -------------------------------------------------------------------------
# Milestone decomposition
# -------------------------------------------------------------------------


MILESTONE_SYSTEM_PROMPT = (
    "You decompose robot manipulation videos into 3-5 atomic milestones "
    "and judge each one as completed or not. You always emit strict JSON."
)


MILESTONE_USER_TEMPLATE = """\
A robot manipulation episode was just judged: {outcome_label}.

TASK INSTRUCTION: {instruction}

The {n_frames} frames are presented in chronological order, indexed 0..{last_idx}.

Decompose the task into 3-5 atomic milestones (e.g., "approach_object", "grasp_object",
"lift_clear", "transport", "place_in_target"). For each milestone, output:
  - "name": short snake_case verb phrase
  - "completed": true if the milestone is visibly achieved in the video, else false
  - "frame_range": "<start>-<end>" using frame indices that bracket the observation
  - "evidence": one short sentence citing what is visible in those frames

To minimise hallucination, only mark "completed": true when you can cite a specific
frame range showing the achievement. If you are unsure, mark it false.

Output ONLY a JSON object of the form:

  {{
    "milestones": [
      {{"name": "approach_object", "completed": true, "frame_range": "0-3", "evidence": "..."}},
      ...
    ]
  }}

Do not output anything else."""


_MILESTONE_OBJECT_RE = re.compile(r"\{[^{}]*?\"milestones\"\s*:\s*\[.*?\]\s*\}", re.DOTALL)


def render_milestone_prompt(
    *,
    instruction: str,
    n_frames: int,
    outcome_success: bool | None,
) -> str:
    if outcome_success is True:
        outcome_label = "SUCCESS"
    elif outcome_success is False:
        outcome_label = "FAILURE"
    else:
        outcome_label = "UNKNOWN (verify each step)"
    return MILESTONE_USER_TEMPLATE.format(
        instruction=instruction,
        n_frames=n_frames,
        last_idx=max(0, n_frames - 1),
        outcome_label=outcome_label,
    )


def parse_milestone_response(text: str) -> list[dict[str, object]] | None:
    """Extract the milestones list from a JSON object response, or ``None``."""
    if not text:
        return None
    cleaned = _strip_reasoning(text)
    match = _MILESTONE_OBJECT_RE.search(cleaned)
    candidate = match.group(0) if match else cleaned.strip()
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    milestones = payload.get("milestones")
    if not isinstance(milestones, list) or not milestones:
        return None
    cleaned: list[dict[str, object]] = []
    for entry in milestones:
        if not isinstance(entry, dict):
            return None
        name = entry.get("name")
        completed = entry.get("completed")
        frame_range = entry.get("frame_range")
        if not isinstance(name, str) or not isinstance(completed, bool):
            return None
        cleaned.append(
            {
                "name": name,
                "completed": completed,
                "frame_range": str(frame_range) if frame_range is not None else "",
                "evidence": str(entry.get("evidence", "")),
            },
        )
    return cleaned


# -------------------------------------------------------------------------
# Failure-mode classification
# -------------------------------------------------------------------------


FAILURE_MODES: tuple[tuple[str, str], ...] = (
    ("A", "missed_grasp"),
    ("B", "wrong_object"),
    ("C", "dropped"),
    ("D", "target_not_reached"),
    ("E", "collision_or_unsafe"),
    ("F", "early_termination"),
    ("G", "other"),
)


FAILURE_SYSTEM_PROMPT = (
    "You attribute robot manipulation failures to a single failure mode "
    "from a fixed list. You always answer in the requested format."
)


_FAILURE_LIST_TEXT = "\n".join(f"  {letter}) {label}" for letter, label in FAILURE_MODES)


FAILURE_USER_TEMPLATE = f"""\
The robot did NOT complete the task. Choose ONE failure mode that best explains why.

TASK INSTRUCTION: {{instruction}}

Failure modes (pick exactly one letter):
{_FAILURE_LIST_TEXT}

Reason briefly inside <think>...</think> (max 120 tokens), then output exactly:

  <answer>X</answer>

where X is one of A B C D E F G. Do not output anything after </answer>."""


_FAILURE_LETTER_RE = re.compile(r"<answer>\s*([A-Ga-g])\s*</answer>")
_FAILURE_LABEL_BY_LETTER = {letter: label for letter, label in FAILURE_MODES}


def render_failure_prompt(*, instruction: str) -> str:
    return FAILURE_USER_TEMPLATE.format(instruction=instruction)


def parse_failure_response(text: str) -> str | None:
    """Return the snake_case failure-mode label, or ``None`` on format violation."""
    cleaned = _strip_reasoning(text or "")
    letters = {match.group(1).upper() for match in _FAILURE_LETTER_RE.finditer(cleaned)}
    if len(letters) != 1:
        return None
    return _FAILURE_LABEL_BY_LETTER.get(next(iter(letters)))
