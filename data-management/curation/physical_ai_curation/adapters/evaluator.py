"""Translate saved curation inputs into optional evaluator execution."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from physical_ai_dataset_io.lerobot import EpisodeRecord

from evaluation.vlm_judge.agent import AgentConfig
from evaluation.vlm_judge.judge import VOTING_POLICIES, JudgeResult
from evaluation.vlm_judge.prompts import PROMPT_VERSION
from evaluation.vlm_judge.service import FrameConfig, JudgeService
from physical_ai_curation.evidence import EvidenceRecord, bind_evidence
from physical_ai_curation.judge_port import ExecutionOptions, JudgeInvocation, ResolvedView
from physical_ai_curation.saved_input import SavedInputSnapshot


class EvaluatorJudge:
    """Implement the curation port using only the evaluator's inference API."""

    def __init__(self, service: JudgeService) -> None:
        self.service = service

    def identity(
        self,
        process_method: str,
        *,
        agent_config: AgentConfig | None = None,
        frame_config: FrameConfig | None = None,
    ) -> dict[str, Any]:
        effective_agent = replace(agent_config or self.service.config.agent, process_method=process_method)
        return json.loads(
            json.dumps(
                {
                    "model_id": "echo" if self.service.config.backend.kind == "echo" else self.service.model_id,
                    "prompt_version": PROMPT_VERSION,
                    "execution": self.service.execution_config_for(frame_config),
                    "agent": effective_agent.to_identity_dict(),
                }
            )
        )

    async def evaluate(self, invocation: JudgeInvocation) -> EvidenceRecord:
        agent_override = (
            AgentConfig(**invocation.options.agent)  # type: ignore[arg-type]
            if invocation.options.agent is not None
            else None
        )
        frame_override = None
        if invocation.options.frames is not None:
            raw_target = invocation.options.frames["target_size"]
            target_size = (
                (int(raw_target[0]), int(raw_target[1]))  # type: ignore[index,arg-type]
                if isinstance(raw_target, list)
                else self.service.config.frames.target_size
            )
            frame_override = FrameConfig(
                n_frames=int(invocation.options.frames["n_frames"]),  # type: ignore[arg-type]
                target_size=target_size,
            )
        if invocation.declared_identity != self.identity(
            invocation.options.process_method,
            agent_config=agent_override,
            frame_config=frame_override,
        ):
            raise ValueError("Saved judge runtime configuration is unavailable")
        if len({view.name for view in invocation.views}) != len(invocation.views):
            raise ValueError("Duplicate selected view")
        judge_kwargs: dict[str, Any] = {
            "episode_id": invocation.episode_id,
            "instruction": invocation.instruction,
            "video_paths": {view.name: view.path for view in invocation.views},
            "from_s": invocation.options.from_s,
            "to_s": invocation.options.to_s,
            "video_windows": {view.name: view.window for view in invocation.views if view.window is not None},
            "media_identity": {
                view.name: view.media_identity for view in invocation.views if view.media_identity is not None
            },
            "snapshot_id": invocation.input_id,
            "process_method": invocation.options.process_method,
            "force": invocation.options.force,
            "cache_dir": invocation.options.cache_dir,
        }
        if agent_override is not None:
            judge_kwargs["agent_config"] = agent_override
        if frame_override is not None:
            judge_kwargs["frame_config"] = frame_override
        execution = asyncio.create_task(
            asyncio.to_thread(
                self.service.judge_episode,
                **judge_kwargs,
            )
        )
        try:
            result = await asyncio.shield(execution)
        except asyncio.CancelledError:
            _ = await execution
            raise
        return bind_evidence(invocation, result.to_dict())


class TaskExecutor:
    """Bind task-findings inference to caller-owned saved input and runtime identity."""

    def __init__(self, config: dict[str, Any]) -> None:
        from evaluation.vlm_judge.task_findings import TaskFindingsService

        self.config = deepcopy(config)
        self.service = TaskFindingsService(deepcopy(config))

    async def __call__(
        self, record: EpisodeRecord, snapshot: SavedInputSnapshot, config: dict[str, Any]
    ) -> dict[str, Any]:
        declared = {key: value for key, value in config.items() if key != "force"}
        if any(
            declared != {key: value for key, value in runtime.items() if key != "force"}
            for runtime in (self.config, self.service.config)
        ):
            raise ValueError("Saved task-finding runtime configuration is unavailable")
        invocation = JudgeInvocation(
            invocation_id=snapshot.snapshot_id,
            input_id=snapshot.snapshot_id,
            episode_id=record.episode_id,
            instruction=snapshot.instruction,
            views=tuple(
                ResolvedView(
                    name=name,
                    path=record.video_paths[name],
                    window=record.video_windows.get(name),
                    media_identity=(record.media_identity or {}).get(name),
                )
                for name in declared["views"]
            ),
            options=ExecutionOptions(
                from_s=record.from_timestamp, to_s=record.to_timestamp, force=bool(config.get("force", False))
            ),
            declared_identity={
                "model_id": declared["model_id"],
                "prompt_version": declared["prompt_version"],
                "execution": declared,
                "agent": {},
            },
        )
        execution = asyncio.create_task(
            asyncio.to_thread(self.service.evaluate, record, instruction=invocation.instruction)
        )
        try:
            result = await asyncio.shield(execution)
        except asyncio.CancelledError:
            _ = await execution
            raise
        return bind_evidence(invocation, result, kind="task-findings").payload


class ServiceExecutor:
    """Bind persisted runtime identity and keep blocking inference off the event loop."""

    def __init__(
        self,
        service: JudgeService,
        *,
        prepare_media: Callable[[EpisodeRecord, SavedInputSnapshot], Awaitable[EpisodeRecord]] | None = None,
        cache_directory: Callable[[SavedInputSnapshot], Path] | None = None,
    ) -> None:
        self.service = service
        self.prepare_media = prepare_media
        self.cache_directory = cache_directory

    def _resolve_runtime(self, options: Mapping[str, Any]) -> tuple[AgentConfig, FrameConfig]:
        saved_agent = options.get("agent") if isinstance(options.get("agent"), Mapping) else {}
        saved_exec = options.get("execution") if isinstance(options.get("execution"), Mapping) else {}
        saved_frames = saved_exec.get("frames") if isinstance(saved_exec.get("frames"), Mapping) else {}
        base_agent = self.service.config.agent
        base_frames = self.service.config.frames

        method = options.get("process_method") or saved_agent.get("process_method") or base_agent.process_method
        if method not in {"gvl", "chronological"}:
            raise ValueError("Invalid process method")

        voting_policy = options.get("voting_policy") or saved_agent.get("voting_policy") or base_agent.voting_policy
        if voting_policy not in VOTING_POLICIES:
            raise ValueError("Invalid voting policy")

        n_frames = int(
            options["n_frames"]
            if options.get("n_frames") is not None
            else saved_frames.get("n_frames", base_frames.n_frames)
        )
        if not 2 <= n_frames <= 24:
            raise ValueError("n_frames must be between 2 and 24")

        if options.get("frame_size") is not None:
            size = int(options["frame_size"])
            target_size = (size, size)
        elif isinstance(saved_frames.get("target_size"), (list, tuple)) and len(saved_frames["target_size"]) == 2:
            target_size = (int(saved_frames["target_size"][0]), int(saved_frames["target_size"][1]))
        else:
            target_size = base_frames.target_size
        if any(dim < 64 or dim > 2048 for dim in target_size):
            raise ValueError("Invalid target_size")

        n_outcome_samples = int(
            options["n_outcome_samples"]
            if options.get("n_outcome_samples") is not None
            else saved_agent.get("n_outcome_samples", base_agent.n_outcome_samples)
        )
        if not 1 <= n_outcome_samples <= 9:
            raise ValueError("n_outcome_samples must be between 1 and 9")

        outcome_temperature = float(
            options["outcome_temperature"]
            if options.get("outcome_temperature") is not None
            else saved_agent.get("outcome_temperature", base_agent.outcome_temperature)
        )
        if not math.isfinite(outcome_temperature) or not 0.0 <= outcome_temperature <= 2.0:
            raise ValueError("outcome_temperature must be between 0.0 and 2.0")

        outcome_top_p = float(
            options["outcome_top_p"]
            if options.get("outcome_top_p") is not None
            else saved_agent.get("outcome_top_p", base_agent.outcome_top_p)
        )
        if not math.isfinite(outcome_top_p) or not 0.05 <= outcome_top_p <= 1.0:
            raise ValueError("outcome_top_p must be between 0.05 and 1.0")

        milestone_threshold = float(
            options["milestone_threshold"]
            if options.get("milestone_threshold") is not None
            else saved_agent.get("milestone_threshold", base_agent.milestone_threshold)
        )
        if not math.isfinite(milestone_threshold) or not 0.0 <= milestone_threshold <= 1.0:
            raise ValueError("milestone_threshold must be between 0.0 and 1.0")

        process_seed = int(saved_agent.get("process_seed", base_agent.process_seed))
        milestone_max_tokens = int(saved_agent.get("milestone_max_tokens", base_agent.milestone_max_tokens))
        failure_max_tokens = int(saved_agent.get("failure_max_tokens", base_agent.failure_max_tokens))
        if (
            process_seed,
            milestone_max_tokens,
            failure_max_tokens,
        ) != (
            base_agent.process_seed,
            base_agent.milestone_max_tokens,
            base_agent.failure_max_tokens,
        ):
            raise ValueError("Saved judge runtime configuration is unavailable")

        agent_cfg = replace(
            base_agent,
            n_outcome_samples=n_outcome_samples,
            outcome_temperature=outcome_temperature,
            outcome_top_p=outcome_top_p,
            voting_policy=voting_policy,
            process_method=method,
            milestone_threshold=milestone_threshold,
        )
        frame_cfg = FrameConfig(n_frames=n_frames, target_size=target_size)
        return agent_cfg, frame_cfg

    def configuration(self, options: dict[str, Any]) -> dict[str, Any]:
        agent_cfg, frame_cfg = self._resolve_runtime(options)
        return json.loads(
            json.dumps(
                {
                    "execution": self.service.execution_config_for(frame_cfg),
                    "agent": agent_cfg.to_identity_dict(),
                    "prompt_version": PROMPT_VERSION,
                    "process_method": agent_cfg.process_method,
                    "views": sorted(set(options.get("views") or [])),
                    "annotation_author_id": options.get("annotation_author_id"),
                    "force": bool(options.get("force", False)),
                    **(
                        {"instruction_override": options["instruction_override"]}
                        if options.get("instruction_override")
                        else {}
                    ),
                }
            )
        )

    async def __call__(
        self,
        record: EpisodeRecord,
        snapshot: SavedInputSnapshot,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        if config != self.configuration(config):
            raise ValueError("Saved judge runtime configuration is unavailable")
        agent_cfg, frame_cfg = self._resolve_runtime(config)
        cache_dir = self.cache_directory(snapshot) if self.cache_directory else None
        cache = self.service.cache_for(cache_dir, frame_config=frame_cfg)
        cache_key = cache.key(
            episode_id=record.episode_id,
            snapshot_id=snapshot.snapshot_id,
            video_paths=record.video_paths,
            instruction=snapshot.instruction,
            judge_model=self.service.model_id,
            prompt_version=PROMPT_VERSION,
            from_s=record.from_timestamp,
            to_s=record.to_timestamp,
            video_windows=record.video_windows,
            media_identity=record.media_identity,
            agent_config=agent_cfg,
        )
        cached = await asyncio.to_thread(cache.get, cache_key) if not config["force"] else None
        if cached is not None:
            result = JudgeResult.from_dict(cached)
            evidence = bind_evidence(
                self._invocation(record, snapshot, config, cache_dir, agent_cfg, frame_cfg),
                result.to_dict(),
            )
            return {**evidence.payload, "_cache_hit": True}
        if self.prepare_media is not None:
            record = await self.prepare_media(record, snapshot)
        adapter = EvaluatorJudge(self.service)
        return (
            await adapter.evaluate(self._invocation(record, snapshot, config, cache_dir, agent_cfg, frame_cfg))
        ).payload

    def _invocation(
        self,
        record: EpisodeRecord,
        snapshot: SavedInputSnapshot,
        config: dict[str, Any],
        cache_dir: Path | None,
        agent_cfg: AgentConfig,
        frame_cfg: FrameConfig,
    ) -> JudgeInvocation:
        return JudgeInvocation(
            invocation_id=snapshot.snapshot_id,
            input_id=snapshot.snapshot_id,
            episode_id=record.episode_id,
            instruction=snapshot.instruction,
            views=tuple(
                ResolvedView(
                    name=name,
                    path=path,
                    window=(record.video_windows or {}).get(name),
                    media_identity=(record.media_identity or {}).get(name),
                )
                for name, path in record.video_paths.items()
            ),
            options=ExecutionOptions(
                process_method=config["process_method"],
                force=config["force"],
                from_s=record.from_timestamp,
                to_s=record.to_timestamp,
                cache_dir=cache_dir,
                agent=json.loads(json.dumps(agent_cfg.to_identity_dict())),
                frames=json.loads(json.dumps(asdict(frame_cfg))),
            ),
            declared_identity=EvaluatorJudge(self.service).identity(
                config["process_method"],
                agent_config=agent_cfg,
                frame_config=frame_cfg,
            ),
        )
