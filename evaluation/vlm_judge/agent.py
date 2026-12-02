"""Agentic VLM-as-judge harness.

``JudgeAgent`` orchestrates a multi-step judgment chain over a single episode:

1. **Outcome MCQ** with N-sample self-consistency (always runs).
2. **GVL process reward** (always runs, independent of outcome).
3. **Milestone decomposition** with frame-range citations — runs when the
   outcome is uncertain (low confidence) or on failure, mitigating the
   visual-grounding hallucination biases reported in Behavior Critic
   (arXiv:2402.04210).
4. **Failure-mode attribution** — only when the outcome is FAILURE.

The agent reuses ``score_episode`` for steps 1-2 and adds dedicated
backend calls for steps 3-4. All steps target the same backend so the
harness migrates from local Qwen3-VL to vLLM/NIM/Azure OpenAI without
prompt or schema changes.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from .backend import GenerationConfig, JudgeBackend
from .judge import VOTING_POLICIES, JudgeResult, score_episode
from .prompts import (
    FAILURE_SYSTEM_PROMPT,
    MILESTONE_SYSTEM_PROMPT,
    PROMPT_VERSION,
    parse_failure_response,
    parse_milestone_response,
    render_failure_prompt,
    render_milestone_prompt,
)

if TYPE_CHECKING:
    from PIL.Image import Image

_LOGGER = logging.getLogger("evaluation.vlm_judge")


@dataclass(frozen=True, slots=True)
class AgentConfig:
    """Tuning knobs for ``JudgeAgent``."""

    n_outcome_samples: int = 3
    outcome_temperature: float = 0.6
    outcome_top_p: float = 0.95
    voting_policy: str = "majority"
    """Voting quorum rule: 'majority', 'supermajority', or 'unanimous'."""
    process_seed: int = 0
    process_method: str = "gvl"
    """Process-reward method: 'gvl' (shuffle-and-rank) or 'chronological'."""
    milestone_max_tokens: int = 768
    failure_max_tokens: int = 256
    milestone_threshold: float = 0.85
    """Run milestone decomposition when outcome confidence is below this."""

    def __post_init__(self) -> None:
        if self.voting_policy not in VOTING_POLICIES:
            raise ValueError(f"voting_policy must be one of {list(VOTING_POLICIES)}")

    def to_identity_dict(self) -> dict[str, Any]:
        """Serialize config while preserving legacy hash stability for default majority voting."""
        return {
            "n_outcome_samples": self.n_outcome_samples,
            "outcome_temperature": self.outcome_temperature,
            "outcome_top_p": self.outcome_top_p,
            **({"voting_policy": self.voting_policy} if self.voting_policy != "majority" else {}),
            "process_seed": self.process_seed,
            "process_method": self.process_method,
            "milestone_max_tokens": self.milestone_max_tokens,
            "failure_max_tokens": self.failure_max_tokens,
            "milestone_threshold": self.milestone_threshold,
        }


class JudgeAgent:
    """Multi-step judgment agent built on top of a single ``JudgeBackend``."""

    def __init__(self, backend: JudgeBackend, *, config: AgentConfig | None = None) -> None:
        self._backend = backend
        self._config = config or AgentConfig()

    @property
    def backend(self) -> JudgeBackend:
        return self._backend

    @property
    def config(self) -> AgentConfig:
        return self._config

    def judge(
        self,
        *,
        episode_id: str,
        instruction: str,
        frames: Sequence[Image],
        process_method: str | None = None,
        agent_config: AgentConfig | None = None,
    ) -> JudgeResult:
        """Run the full multi-step judgment chain on ``frames``."""
        cfg = agent_config or self._config
        if process_method is not None and process_method != cfg.process_method:
            cfg = replace(cfg, process_method=process_method)
        result = score_episode(
            backend=self._backend,
            episode_id=episode_id,
            instruction=instruction,
            frames=frames,
            n_outcome_samples=cfg.n_outcome_samples,
            outcome_temperature=cfg.outcome_temperature,
            outcome_top_p=cfg.outcome_top_p,
            voting_policy=cfg.voting_policy,
            process_seed=cfg.process_seed,
            process_method=cfg.process_method,
        )
        result.prompt_version = PROMPT_VERSION

        if self._should_run_milestones(result, cfg):
            milestones = self._run_milestones(
                instruction=instruction,
                frames=frames,
                outcome_success=result.outcome_success,
                config=cfg,
            )
            result.milestones = milestones

        if result.outcome_success is False:
            failure_mode = self._run_failure_attribution(instruction=instruction, frames=frames, config=cfg)
            result.failure_mode = failure_mode

        return result

    # ------------------------------------------------------------------
    # Step controllers
    # ------------------------------------------------------------------

    def _should_run_milestones(self, result: JudgeResult, cfg: AgentConfig | None = None) -> bool:
        effective = cfg or self._config
        if result.outcome_success is None:
            return True
        if result.outcome_success is False:
            return True
        return result.outcome_confidence < effective.milestone_threshold

    def _run_milestones(
        self,
        *,
        instruction: str,
        frames: Sequence[Image],
        outcome_success: bool | None,
        config: AgentConfig | None = None,
    ) -> list[dict[str, Any]]:
        effective = config or self._config
        prompt = render_milestone_prompt(
            instruction=instruction,
            n_frames=len(frames),
            outcome_success=outcome_success,
        )
        text = self._backend.generate(
            system_prompt=MILESTONE_SYSTEM_PROMPT,
            user_prompt=prompt,
            images=frames,
            config=GenerationConfig(
                max_new_tokens=effective.milestone_max_tokens,
                temperature=0.0,
            ),
        )
        milestones = parse_milestone_response(text)
        if milestones is None:
            _LOGGER.warning("Judge milestone format violation")
            raise ValueError("Invalid judge milestone result")
        return milestones

    def _run_failure_attribution(
        self,
        *,
        instruction: str,
        frames: Sequence[Image],
        config: AgentConfig | None = None,
    ) -> str | None:
        effective = config or self._config
        prompt = render_failure_prompt(instruction=instruction)
        text = self._backend.generate(
            system_prompt=FAILURE_SYSTEM_PROMPT,
            user_prompt=prompt,
            images=frames,
            config=GenerationConfig(
                max_new_tokens=effective.failure_max_tokens,
                temperature=0.0,
            ),
        )
        label = parse_failure_response(text)
        if label is None:
            _LOGGER.warning("Judge failure-mode format violation")
            raise ValueError("Invalid judge failure-mode result")
        return label
