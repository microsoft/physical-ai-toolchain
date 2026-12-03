"""Stateful service wrapper for the VLM-as-judge harness.

``JudgeService`` is the single integration surface used by both the dataviewer
backend (per-episode annotation) and the policy-evaluation pipeline
(rollout-MP4 scoring). It owns:

- a lazily constructed ``JudgeBackend`` and ``JudgeAgent``;
- a disk-backed ``JudgeCache`` for idempotent re-runs;
- frame extraction + multi-view tiling.

Backends are loaded on first use so importing the service costs no GPU
memory and no network — the dataviewer can mount the API even if the
backend is configured but not yet provisioned.
"""

from __future__ import annotations

import hashlib
import logging
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from threading import Lock
from typing import Any

from .agent import AgentConfig, JudgeAgent
from .backend import (
    EchoBackend,
    JudgeBackend,
    OpenAICompatibleBackend,
    Qwen3VLBackend,
    fused_decode_rmsnorm_active,
)
from .cache import JudgeCache
from .frames import FrameWindow, extract_frames, tile_horizontally
from .judge import JudgeResult
from .prompts import PROMPT_VERSION

_LOGGER = logging.getLogger("evaluation.vlm_judge")


@dataclass(frozen=True, slots=True)
class BackendConfig:
    """Backend configuration for ``JudgeService``."""

    kind: str = "qwen3-vl"
    """One of ``qwen3-vl``, ``openai-compat``, ``echo``."""

    model_id: str = "Qwen/Qwen3-VL-4B-Instruct"
    revision: str | None = None
    """Required full HF commit SHA for qwen3-vl Hub models; omit for explicit local directories."""
    base_url: str | None = None
    api_key: str | None = None
    device_map: str = "auto"
    dtype: str = "bfloat16"
    vote_batching: bool = True
    """qwen3-vl: decode all outcome votes as one batch after a single prefill."""
    fused_decode_rmsnorm: bool = False
    """qwen3-vl opt-in: fused RMSNorm for decode steps with bfloat16 on CUDA; part of the cache identity when active."""


@dataclass(frozen=True, slots=True)
class FrameConfig:
    """Frame extraction settings."""

    n_frames: int = 12
    target_size: tuple[int, int] = (448, 448)


@dataclass(frozen=True, slots=True)
class ServiceConfig:
    """Top-level service configuration."""

    backend: BackendConfig = field(default_factory=BackendConfig)
    frames: FrameConfig = field(default_factory=FrameConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    cache_dir: Path | None = None


class JudgeService:
    """Stateful judge service shared across the dataviewer and policy eval."""

    def __init__(self, config: ServiceConfig | None = None) -> None:
        self._config = config or ServiceConfig()
        self._backend: JudgeBackend | None = None
        self._agent: JudgeAgent | None = None
        self._initialization_lock = Lock()
        self._cache = JudgeCache(self._config.cache_dir, execution_config=self.execution_config)

    @property
    def execution_config(self) -> dict[str, object]:
        """Credential-free identity of the declared inference and frame settings."""
        backend = self._config.backend
        model_locator = backend.model_id
        if backend.kind == "qwen3-vl" and (
            Path(model_locator).is_absolute() or model_locator.startswith(("./", "../"))
        ):
            model_locator = str(Path(model_locator).resolve())
        identity: dict[str, object] = {
            "backend": backend.kind,
            "model_id": model_locator,
            "revision": backend.revision.lower() if backend.revision else None,
            "deployment": hashlib.sha256((backend.base_url or "").encode("utf-8")).hexdigest(),
            "device_map": backend.device_map,
            "dtype": backend.dtype,
            "frames": asdict(self._config.frames),
        }
        if backend.kind == "qwen3-vl" and fused_decode_rmsnorm_active(
            enabled=backend.fused_decode_rmsnorm, dtype=backend.dtype, device_map=backend.device_map
        ):
            identity["fused_decode_rmsnorm"] = True
        return identity

    @property
    def config(self) -> ServiceConfig:
        return self._config

    @property
    def model_id(self) -> str:
        return self._config.backend.model_id

    def warmup(self) -> None:
        """Eagerly build the backend so the first request does not pay the load cost."""
        self._ensure_agent()

    def judge_episode(
        self,
        *,
        episode_id: str,
        instruction: str,
        video_paths: Mapping[str, Path | str],
        from_s: float | None = None,
        to_s: float | None = None,
        force: bool = False,
        cache_dir: Path | None = None,
        process_method: str | None = None,
        media_identity: Mapping[str, str] | None = None,
        video_windows: Mapping[str, tuple[float, float]] | None = None,
        snapshot_id: str | None = None,
    ) -> JudgeResult:
        """Score a single episode given one or more view MP4 paths.

        ``from_s`` / ``to_s`` slice an episode out of a chunked v3.0 video.
        When ``force`` is ``False`` and a cache entry exists, returns the
        cached result without invoking the backend. ``cache_dir`` overrides the
        service-level cache for this call so the dataviewer can store judgments
        beside the dataset being evaluated. ``process_method`` overrides the
        configured process-reward method ('gvl' or 'chronological') for this
        call and is reflected in the cache key.
        """
        effective_method = process_method or self._config.agent.process_method
        agent_config = replace(self._config.agent, process_method=effective_method)
        cache = self.cache_for(cache_dir)
        cache_key = cache.key(
            episode_id=episode_id,
            snapshot_id=snapshot_id,
            video_paths=video_paths,
            instruction=instruction,
            judge_model=self.model_id,
            prompt_version=PROMPT_VERSION,
            from_s=from_s,
            to_s=to_s,
            agent_config=agent_config,
            media_identity=media_identity,
            video_windows=video_windows,
        )
        if not force and cache.enabled:
            cached = cache.get(cache_key)
            if cached is not None:
                _LOGGER.info("Judge cache hit key=%s", cache_key[:12])
                return _result_from_dict(cached)

        frames = self._extract(video_paths=video_paths, from_s=from_s, to_s=to_s, video_windows=video_windows)
        agent = self._ensure_agent()
        result = agent.judge(
            episode_id=episode_id,
            instruction=instruction,
            frames=frames,
            process_method=effective_method,
        )
        result = JudgeResult.from_dict(result.to_dict())
        if result.episode_id != episode_id or result.instruction != instruction:
            raise ValueError("Judge result does not match the requested saved input")
        cache.put(cache_key, result.to_dict())
        return result

    def cache_for(self, cache_dir: Path | None = None) -> JudgeCache:
        """Return a cache rooted at ``cache_dir`` or the service-level default.

        The dataviewer passes a per-dataset directory so judgments live beside
        the episodes they describe; the CLI and policy-eval pipeline pass
        ``None`` and reuse the shared ``cache_dir`` from config.
        """
        if cache_dir is None:
            return self._cache
        return JudgeCache(cache_dir, execution_config=self.execution_config)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _ensure_agent(self) -> JudgeAgent:
        with self._initialization_lock:
            if self._agent is None:
                backend = self._build_backend(self._config.backend)
                self._backend = backend
                self._agent = JudgeAgent(backend, config=self._config.agent)
            return self._agent

    def _extract(
        self,
        *,
        video_paths: Mapping[str, Path | str],
        from_s: float | None,
        to_s: float | None,
        video_windows: Mapping[str, tuple[float, float]] | None = None,
    ) -> list[Any]:
        if not video_paths:
            raise ValueError("video_paths must contain at least one entry")
        frame_cfg = self._config.frames
        per_view = []
        for view in sorted(video_paths):
            start, end = (video_windows or {}).get(view, (from_s, to_s))
            if (
                start is not None
                and end is not None
                and (not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start)
            ):
                raise ValueError("Invalid per-camera video window")
            window = FrameWindow(
                path=Path(video_paths[view]),
                from_s=start,
                to_s=end,
            )
            per_view.append(
                extract_frames(
                    window,
                    n_frames=frame_cfg.n_frames,
                    target_size=frame_cfg.target_size,
                ),
            )
        return per_view[0] if len(per_view) == 1 else tile_horizontally(per_view)

    @staticmethod
    def _build_backend(cfg: BackendConfig) -> JudgeBackend:
        if cfg.kind == "qwen3-vl":
            return Qwen3VLBackend(
                model_id=cfg.model_id,
                revision=cfg.revision,
                device_map=cfg.device_map,
                dtype=cfg.dtype,
                vote_batching=cfg.vote_batching,
                fused_decode_rmsnorm=cfg.fused_decode_rmsnorm,
            )
        if cfg.kind == "openai-compat":
            if not cfg.base_url:
                raise ValueError("BackendConfig.base_url is required for openai-compat")
            return OpenAICompatibleBackend(
                model=cfg.model_id,
                base_url=cfg.base_url,
                api_key=cfg.api_key,
            )
        if cfg.kind == "echo":
            return EchoBackend()
        raise ValueError(f"Unknown backend kind: {cfg.kind}")


def _result_from_dict(payload: dict[str, Any]) -> JudgeResult:
    """Validate and load canonical result fields, tolerating future metadata."""
    return JudgeResult.from_dict(payload)


__all__ = [
    "BackendConfig",
    "FrameConfig",
    "JudgeService",
    "ServiceConfig",
    "_result_from_dict",
]
