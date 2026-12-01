"""Behavioral tests for prompt parsers."""

from __future__ import annotations

import pytest

from evaluation.vlm_judge.prompts import (
    FAILURE_MODES,
    PROMPT_VERSION,
    parse_failure_response,
    parse_milestone_response,
    parse_outcome_response,
    parse_process_response,
    render_chronological_process_prompt,
    render_failure_prompt,
    render_milestone_prompt,
    render_outcome_prompt,
    render_process_prompt,
    shuffle_with_anchor,
)


class TestOutcomeParser:
    def test_parses_success(self) -> None:
        assert parse_outcome_response("<think>ok</think><answer>A</answer>") is True

    def test_parses_failure(self) -> None:
        assert parse_outcome_response("<answer>B</answer> trailing text") is False

    def test_returns_none_on_format_violation(self) -> None:
        assert parse_outcome_response("just some prose") is None
        assert parse_outcome_response("") is None
        assert parse_outcome_response("<answer>Z</answer>") is None

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("<think>compare <answer>A</answer> and <answer>B</answer></think><answer>B</answer>", False),
            (
                "<think>...</think>\nReasoning:\n<answer>A</answer> - SUCCESS\n"
                "<answer>B</answer> - FAILURE\n</think>\n<answer>B</answer>",
                False,
            ),
            ("<think>maybe <answer>A</answer> because the gripper", None),
            ("<answer>A</answer> or <answer>B</answer>", None),
        ],
        ids=[
            "think-discusses-both",
            "echoed-think-then-closing-tag",
            "truncated-unclosed-think",
            "conflicting-answers",
        ],
    )
    def test_ignores_reasoning_tags_and_rejects_ambiguous_answers(self, text: str, expected: bool | None) -> None:
        assert parse_outcome_response(text) is expected


class TestProcessParser:
    def test_given_malformed_array_when_parsing_then_rejects_without_coercion(self) -> None:
        assert parse_process_response("[0,]", n_frames=1) is None

    def test_parses_array(self) -> None:
        out = parse_process_response("[0, 25, 50, 75, 100]", n_frames=5)
        assert out == [0, 25, 50, 75, 100]

    def test_extracts_array_from_prose(self) -> None:
        text = "Some thinking [10, 20, 30, 40] and trailing text"
        assert parse_process_response(text, n_frames=4) == [10, 20, 30, 40]

    def test_rejects_short_array(self) -> None:
        assert parse_process_response("[0, 50, 100]", n_frames=5) is None

    def test_rejects_long_array(self) -> None:
        assert parse_process_response("[0, 10, 20, 30, 40]", n_frames=3) is None

    def test_strips_think_block(self) -> None:
        text = "<think>frame 8 looks done, 12 total</think>[0, 0, 50, 100]"
        assert parse_process_response(text, n_frames=4) == [0, 0, 50, 100]

    def test_recovers_from_code_fence(self) -> None:
        assert parse_process_response("```json\n[0, 33, 66, 100]\n```", n_frames=4) == [0, 33, 66, 100]

    def test_rejects_bare_integers(self) -> None:
        assert parse_process_response("progress: 0, 50, 100", n_frames=3) is None

    def test_rejects_out_of_range(self) -> None:
        assert parse_process_response("[-10, 50, 250]", n_frames=3) is None

    def test_rejects_floats(self) -> None:
        assert parse_process_response("[0.0, 49.4, 100.0]", n_frames=3) is None

    def test_returns_none_without_numbers(self) -> None:
        assert parse_process_response('["a", "b"]', n_frames=2) is None
        assert parse_process_response("no numbers here", n_frames=3) is None
        assert parse_process_response("", n_frames=3) is None


class TestMilestoneParser:
    @pytest.mark.parametrize(
        "text",
        [
            "",
            "[]",
            '{"milestones": []}',
            '{"milestones": [false]}',
            '{"milestones": [{"name": 1, "completed": true}]}',
            '{"milestones": [{"name": "pick", "completed": "true"}]}',
        ],
    )
    def test_given_invalid_milestone_shape_when_parsing_then_rejects_response(self, text: str) -> None:
        assert parse_milestone_response(text) is None

    def test_parses_typical_payload(self) -> None:
        text = (
            '{"milestones": ['
            '{"name": "approach", "completed": true, "frame_range": "0-3", "evidence": "moves toward object"},'
            '{"name": "grasp", "completed": false, "frame_range": "3-5", "evidence": "fingers close on air"}'
            "]}"
        )
        out = parse_milestone_response(text)
        assert out is not None
        assert len(out) == 2
        assert out[0]["completed"] is True
        assert out[1]["frame_range"] == "3-5"

    def test_rejects_invalid_json(self) -> None:
        assert parse_milestone_response("not json") is None

    def test_rejects_missing_milestones(self) -> None:
        assert parse_milestone_response('{"steps": []}') is None

    def test_ignores_json_inside_think_block(self) -> None:
        text = (
            '<think>draft: {"milestones": [{"name": "draft", "completed": false}]}</think>'
            '{"milestones": [{"name": "approach", "completed": true, "frame_range": "0-2", "evidence": "moves"}]}'
        )
        out = parse_milestone_response(text)
        assert out is not None
        assert [m["name"] for m in out] == ["approach"]


class TestFailureParser:
    def test_parses_letter(self) -> None:
        assert parse_failure_response("<answer>A</answer>") == "missed_grasp"
        assert parse_failure_response("<answer>g</answer>") == "other"

    def test_invalid_letter(self) -> None:
        assert parse_failure_response("<answer>Z</answer>") is None
        assert parse_failure_response("nothing here") is None

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("<think>could be <answer>A</answer> or <answer>C</answer></think><answer>C</answer>", "dropped"),
            ("<think>maybe <answer>A</answer> truncated", None),
            ("<answer>A</answer> or <answer>C</answer>", None),
        ],
        ids=["think-discusses-options", "truncated-unclosed-think", "conflicting-answers"],
    )
    def test_ignores_reasoning_tags_and_rejects_ambiguous_failure_modes(self, text: str, expected: str | None) -> None:
        assert parse_failure_response(text) is expected


class TestShuffleAnchor:
    @pytest.mark.parametrize("count", [0, -1])
    def test_given_nonpositive_frames_when_shuffling_then_rejects_count(self, count: int) -> None:
        with pytest.raises(ValueError, match="n_frames must be positive"):
            shuffle_with_anchor(count)

    def test_first_index_is_anchored(self) -> None:
        order = shuffle_with_anchor(10)
        assert order[0] == 0
        assert sorted(order) == list(range(10))

    def test_deterministic_with_seed(self) -> None:
        import random

        a = shuffle_with_anchor(8, rng=random.Random(7))
        b = shuffle_with_anchor(8, rng=random.Random(7))
        assert a == b


class TestPromptRendering:
    @pytest.mark.parametrize("n_frames", [1, 2, 8, 12, 16])
    @pytest.mark.parametrize("chronological", [False, True])
    def test_given_frame_count_when_rendering_then_example_matches_strict_parser(
        self, n_frames: int, chronological: bool
    ) -> None:
        renderer = render_chronological_process_prompt if chronological else render_process_prompt

        text = renderer(instruction="task", n_frames=n_frames)
        example = text.split("Example:", 1)[1].strip()
        scores = parse_process_response(example, n_frames=n_frames)

        assert scores is not None
        assert scores[0] == 0
        assert "gvl-process-v3" in PROMPT_VERSION

    def test_outcome_prompt_includes_instruction(self) -> None:
        text = render_outcome_prompt(instruction="Pick up cube", n_frames=5)
        assert "Pick up cube" in text
        assert "5 frames" in text

    def test_process_prompt_mentions_random_order(self) -> None:
        text = render_process_prompt(instruction="task", n_frames=10)
        assert "RANDOM ORDER" in text
        assert "0-100" in text

    def test_chronological_process_prompt_is_in_order(self) -> None:
        text = render_chronological_process_prompt(instruction="task", n_frames=10)
        assert "CHRONOLOGICAL" in text
        assert "0-100" in text
        assert "RANDOM ORDER" not in text

    def test_milestone_prompt_passes_outcome_label(self) -> None:
        success = render_milestone_prompt(
            instruction="t",
            n_frames=5,
            outcome_success=True,
        )
        failure = render_milestone_prompt(
            instruction="t",
            n_frames=5,
            outcome_success=False,
        )
        assert "SUCCESS" in success
        assert "FAILURE" in failure

    def test_failure_prompt_lists_modes(self) -> None:
        text = render_failure_prompt(instruction="t")
        for letter, label in FAILURE_MODES:
            assert f"{letter}) {label}" in text
