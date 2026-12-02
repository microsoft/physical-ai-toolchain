"""VLM-as-judge endpoints for the dataviewer.

Resolves a dataset + episode pair to view-aligned MP4 paths via the same
``physical_ai_dataset_io.lerobot.iter_episodes`` walker that drives the CLI,
then delegates to a singleton :class:`evaluation.vlm_judge.JudgeService`.

Endpoints (all under ``/api/datasets``, mounted with auth):

- ``GET    /{dataset_id}/episodes/{episode_idx}/judge`` — return cached judgment if any.
- ``POST   /{dataset_id}/episodes/{episode_idx}/judge`` — run the judge (cached or fresh).

The cache is keyed on (video paths + size + mtime, instruction, judge_model,
prompt_version, agent_config) so re-running over the same episode is free.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi import Path as PathParam
from physical_ai_curation.models import JudgeProviderId, JudgeVotingPolicy, validate_json_integer
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StrictFloat, field_validator

from ..auth import PrincipalContext, require_principal_context
from ..services.annotation_service import AnnotationService, get_annotation_service
from ..services.saved_input_service import SavedInputError, SavedInputSnapshot, resolve_saved_input
from ..storage import StorageError

if TYPE_CHECKING:
    from physical_ai_dataset_io.lerobot import EpisodeRecord

from ..config import AppConfig, get_app_config
from ..csrf import require_csrf_token
from ..models.errors import ErrorResponse, ValidationErrorResponse, error_responses
from ..services.dataset_service import DatasetService, get_dataset_service
from ..services.vlm_judge_service import get_judge_jobs, get_vlm_judge_service, prepare_job_configuration
from ..validation import (
    CAMERA_NAME_INPUT_PATTERN,
    DATASET_ID_INPUT_PATTERN,
    SAFE_CAMERA_NAME_PATTERN,
    SAFE_DATASET_ID_PATTERN,
    SanitizedModel,
    path_int_param,
    sanitize_user_string,
    validate_path_containment,
    validate_safe_string,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    responses={**error_responses(400, 404, 409, 503), 422: {"model": ErrorResponse | ValidationErrorResponse}}
)


def _judge_dataset_id(
    dataset_id: str = PathParam(
        ...,
        json_schema_extra={
            "pattern": DATASET_ID_INPUT_PATTERN,
            "not": {"pattern": r"-[\r\n]*-[\r\n]*(?:$|-[\r\n]*-|\.[\r\n]*(?:\.[\r\n]*)?(?:-[\r\n]*-|$))"},
        },
    ),
) -> str:
    """Describe identifiers without empty, dot, or parent components after splitting on ``--``."""
    return validate_safe_string(dataset_id, pattern=SAFE_DATASET_ID_PATTERN, label="dataset_id")


def _job_actor(principal: PrincipalContext = Depends(require_principal_context)) -> str:
    return principal.scope_id


class JudgeProviderItem(BaseModel):
    """Credential-free metadata for a selectable judge provider."""

    id: str
    model_id: str
    backend: str
    revision: str | None = None


class JudgeDefaultSettings(BaseModel):
    """Server defaults for Tier 1 per-job judge settings."""

    provider: str = "default"
    process_method: str
    n_frames: int
    frame_size: int
    n_outcome_samples: int
    voting_policy: JudgeVotingPolicy
    outcome_temperature: float
    outcome_top_p: float
    milestone_threshold: float


class JudgeProvidersCatalog(BaseModel):
    """Registered judge providers and bounded Tier 1 setting defaults."""

    providers: list[str]
    items: list[JudgeProviderItem]
    defaults: JudgeDefaultSettings
    voting_policies: list[str]
    process_methods: list[str]


def build_optional_job_router() -> APIRouter:
    """Build curation routes independently of the optional evaluator runtime."""
    from physical_ai_curation.api import build_job_router

    router = APIRouter(responses=error_responses(400, 404, 409, 503))

    @router.get("/providers", response_model=JudgeProvidersCatalog)
    def list_providers(config: AppConfig = Depends(get_app_config)) -> JudgeProvidersCatalog:
        default_model = "echo" if config.vlm_judge_backend == "echo" else config.vlm_judge_model_id
        items = [
            JudgeProviderItem(
                id="default",
                model_id=default_model,
                backend=config.vlm_judge_backend,
                revision=config.vlm_judge_model_revision.lower() if config.vlm_judge_model_revision else None,
            ),
            *[
                JudgeProviderItem(
                    id=name,
                    model_id=endpoint.model_id,
                    backend="openai-compat",
                    revision=endpoint.revision.lower() if endpoint.revision else None,
                )
                for name, endpoint in sorted(config.vlm_judge_providers.items())
            ],
        ]
        method = config.vlm_judge_process_method if config.vlm_judge_process_method in PROCESS_METHODS else "gvl"
        return JudgeProvidersCatalog(
            providers=[item.id for item in items],
            items=items,
            defaults=JudgeDefaultSettings(
                provider="default",
                process_method=method,
                n_frames=config.vlm_judge_n_frames,
                frame_size=config.vlm_judge_frame_size,
                n_outcome_samples=config.vlm_judge_n_outcome_samples,
                voting_policy=config.vlm_judge_voting_policy,  # type: ignore[arg-type]
                outcome_temperature=config.vlm_judge_outcome_temperature,
                outcome_top_p=config.vlm_judge_outcome_top_p,
                milestone_threshold=config.vlm_judge_milestone_threshold,
            ),
            voting_policies=list(VOTING_POLICIES),
            process_methods=list(PROCESS_METHODS),
        )

    router.include_router(
        build_job_router(
            get_judge_jobs,
            actor_dependency=_job_actor,
            prepare_config=prepare_job_configuration,
            mutation_dependencies=[Depends(require_csrf_token)],
        )
    )
    return router


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


PROCESS_METHODS = ("gvl", "chronological")
VOTING_POLICIES = ("majority", "supermajority", "unanimous")
_PROCESS_METHOD_ALTERNATIVES = "|".join(
    r"[\r\n]*".join(re.escape(character) for character in method) for method in PROCESS_METHODS
)
_VIEW_NAME_RE = re.compile(SAFE_CAMERA_NAME_PATTERN)


class JudgeRequest(SanitizedModel):
    """Optional overrides on a per-call basis."""

    model_config = ConfigDict(extra="forbid")
    provider: JudgeProviderId = "default"
    snapshot_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    annotation_author_id: str | None = Field(default=None, min_length=1, max_length=256)

    instruction: str | None = Field(
        default=None,
        description="Use the saved instruction. Request-body instruction overrides are not supported.",
        max_length=1024,
        json_schema_extra={"type": "null"},
    )
    views: list[Annotated[str, Field(json_schema_extra={"pattern": CAMERA_NAME_INPUT_PATTERN})]] | None = Field(
        default=None,
        description="Subset of view names to evaluate (default: all video features)",
        max_length=16,
    )
    process_method: str | None = Field(
        default=None,
        description="Process-reward scoring technique: 'gvl' or 'chronological'. CR/LF characters are removed.",
        json_schema_extra={"pattern": rf"^[\r\n]*(?:{_PROCESS_METHOD_ALTERNATIVES})[\r\n]*$(?![\s\S])"},
    )
    n_frames: Annotated[int, Field(ge=2, le=24), BeforeValidator(validate_json_integer)] | None = Field(
        default=None,
        description="Frames sampled across the episode window (2-24).",
    )
    frame_size: Annotated[int, Field(ge=128, le=1024), BeforeValidator(validate_json_integer)] | None = Field(
        default=None,
        description="Square letterbox resolution in pixels for sampled frames (128-1024).",
    )
    n_outcome_samples: Annotated[int, Field(ge=1, le=9), BeforeValidator(validate_json_integer)] | None = Field(
        default=None,
        description="Outcome MCQ self-consistency sample count (1-9).",
    )
    voting_policy: JudgeVotingPolicy | None = Field(
        default=None,
        description="Outcome vote aggregation rule: 'majority', 'supermajority', or 'unanimous'.",
    )
    outcome_temperature: Annotated[StrictFloat, Field(ge=0.0, le=2.0, allow_inf_nan=False)] | None = Field(
        default=None,
        description="Outcome sampling temperature (0.0-2.0).",
    )
    outcome_top_p: Annotated[StrictFloat, Field(ge=0.05, le=1.0, allow_inf_nan=False)] | None = Field(
        default=None,
        description="Outcome nucleus sampling top_p (0.05-1.0).",
    )
    milestone_threshold: Annotated[StrictFloat, Field(ge=0.0, le=1.0, allow_inf_nan=False)] | None = Field(
        default=None,
        description="Confidence threshold below which milestone decomposition runs (0.0-1.0).",
    )
    force: StrictBool = Field(default=False, description="Bypass the cache and re-run")

    @field_validator("views")
    @classmethod
    def validate_views(cls, views: list[str] | None) -> list[str] | None:
        if views is None:
            return None
        return [_validate_view_name(view) for view in views]


class MilestoneOut(BaseModel):
    name: str
    completed: bool
    frame_range: str
    evidence: str = ""


class JudgeStatus(BaseModel):
    """``GET`` response — describes what would run + any cached result."""

    enabled: bool
    cached: bool
    judge_model: str | None = None
    prompt_version: str | None = None
    cache_key: str | None = None
    backend: str | None = None
    process_method: str | None = None
    process_methods: list[str] = []
    n_frames: int | None = None
    result: dict[str, Any] | None = None


class JudgeResponse(BaseModel):
    snapshot_id: str | None = None
    episode_id: str
    instruction: str
    judge_model: str
    prompt_version: str
    n_frames: int
    outcome_success: bool | None
    outcome_confidence: float
    outcome_n_valid_votes: int
    progress_per_frame: list[int]
    voc: float
    milestones: list[MilestoneOut] = []
    failure_mode: str | None = None
    process_method: str | None = None
    cached: bool = False


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/{dataset_id}/episodes/{episode_idx}/judge/snapshot", response_model=SavedInputSnapshot)
async def get_saved_input_snapshot(
    dataset_id: str = Depends(_judge_dataset_id),
    episode_idx: int = Depends(path_int_param("episode_idx", ge=0)),
    annotation_author_id: str | None = None,
    principal: PrincipalContext = Depends(require_principal_context),
    service: DatasetService = Depends(get_dataset_service),
    annotations: AnnotationService = Depends(get_annotation_service),
) -> SavedInputSnapshot:
    _, snapshot = await _resolve_saved_episode(
        service, annotations, dataset_id, episode_idx, principal.scope_id, annotation_author_id=annotation_author_id
    )
    return snapshot


@router.get(
    "/{dataset_id}/episodes/{episode_idx}/judge",
    response_model=JudgeStatus,
)
async def get_episode_judgment(
    dataset_id: str = Depends(_judge_dataset_id),
    episode_idx: int = Depends(path_int_param("episode_idx", ge=0)),
    provider: JudgeProviderId = "default",
    service: DatasetService = Depends(get_dataset_service),
    config: AppConfig = Depends(get_app_config),
    principal: PrincipalContext = Depends(require_principal_context),
    annotations: AnnotationService = Depends(get_annotation_service),
) -> JudgeStatus:
    """Return any cached judgment for ``(dataset_id, episode_idx)`` without inference."""
    judge_service = get_vlm_judge_service(config, provider)
    if judge_service is None:
        return JudgeStatus(enabled=False, cached=False)

    record, snapshot = await _resolve_saved_episode(service, annotations, dataset_id, episode_idx, principal.scope_id)

    cache = judge_service.cache_for(_judge_cache_dir(service, dataset_id) / snapshot.snapshot_id)
    cache_key = cache.key(
        episode_id=f"{dataset_id}/episode_{episode_idx:06d}",
        snapshot_id=snapshot.snapshot_id,
        video_paths=record.video_paths,
        instruction=snapshot.instruction,
        judge_model=judge_service.model_id,
        prompt_version=_prompt_version(),
        from_s=record.from_timestamp,
        to_s=record.to_timestamp,
        agent_config=judge_service.config.agent,
        video_windows=record.video_windows,
        media_identity=record.media_identity,
    )
    cached_payload = cache.get(cache_key)
    if cached_payload is not None:
        from evaluation.vlm_judge.judge import JudgeResult

        try:
            cached_payload = JudgeResult.from_dict(cached_payload).to_dict()
        except ValueError as error:
            logger.warning("Saved judge evidence validation failed")
            raise HTTPException(
                status_code=502, detail="Saved judge evidence is invalid; run again to replace it"
            ) from error
    return JudgeStatus(
        enabled=True,
        cached=cached_payload is not None,
        judge_model=judge_service.model_id,
        prompt_version=_prompt_version(),
        cache_key=cache_key,
        backend=judge_service.config.backend.kind,
        process_method=judge_service.config.agent.process_method,
        process_methods=list(PROCESS_METHODS),
        n_frames=judge_service.config.frames.n_frames,
        result=cached_payload,
    )


@router.post(
    "/{dataset_id}/episodes/{episode_idx}/judge",
    status_code=202,
    responses=error_responses(502),
    dependencies=[Depends(require_csrf_token)],
)
async def run_episode_judgment(
    payload: JudgeRequest,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, min_length=1, max_length=200),
    dataset_id: str = Depends(_judge_dataset_id),
    episode_idx: int = Depends(path_int_param("episode_idx", ge=0)),
    service: DatasetService = Depends(get_dataset_service),
    config: AppConfig = Depends(get_app_config),
    principal: PrincipalContext = Depends(require_principal_context),
    annotations: AnnotationService = Depends(get_annotation_service),
) -> dict[str, Any]:
    """Persist a one-target job before responding; the worker owns inference."""
    judge_service = get_vlm_judge_service(config, payload.provider)
    if judge_service is None:
        raise HTTPException(
            status_code=503,
            detail="VLM judge is disabled. Set VLM_JUDGE_ENABLED=true to enable.",
        )

    if payload.instruction is not None:
        raise HTTPException(status_code=422, detail="Use a saved instruction; request-body overrides are not supported")
    _, snapshot = await _resolve_saved_episode(
        service,
        annotations,
        dataset_id,
        episode_idx,
        principal.scope_id,
        views=tuple(payload.views or ()),
        annotation_author_id=payload.annotation_author_id,
        expected_snapshot_id=payload.snapshot_id,
    )
    if payload.process_method is not None and payload.process_method not in PROCESS_METHODS:
        raise HTTPException(
            status_code=422,
            detail=f"process_method must be one of {list(PROCESS_METHODS)}",
        )
    jobs = await get_judge_jobs(request, config, service, annotations)
    try:
        job = await jobs.submit(
            dataset_id,
            principal.scope_id,
            [int(episode_idx)],
            prepare_job_configuration(payload.model_dump(exclude={"instruction", "snapshot_id"}, exclude_none=True)),
            idempotency_key=(idempotency_key or uuid4().hex).replace("\r", "").replace("\n", ""),
            expected_snapshots={int(episode_idx): snapshot.snapshot_id},
        )
    except SavedInputError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from None
    except ValueError:
        raise HTTPException(status_code=409, detail="Judge request conflicts with saved state") from None
    response.headers["Location"] = str(request.url_for("judge_job_status", job_id=job["id"]))
    response.headers["Retry-After"] = "1"
    from physical_ai_curation.api import job_summary

    return job_summary(job)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _resolve_saved_episode(
    service: DatasetService,
    annotations: AnnotationService,
    dataset_id: str,
    episode_idx: int,
    principal_scope_id: str,
    *,
    views: tuple[str, ...] = (),
    annotation_author_id: str | None = None,
    expected_snapshot_id: str | None = None,
) -> tuple[EpisodeRecord, SavedInputSnapshot]:
    _dataset_path_parts(dataset_id)
    if await service.get_dataset(dataset_id) is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    try:
        source = await service.get_source_revision(dataset_id, episode_idx)
        record = await service.get_episode_media_record(dataset_id, episode_idx)
        if record is None:
            raise HTTPException(status_code=404, detail="Episode not found")
        snapshot = await resolve_saved_input(
            service,
            annotations,
            dataset_id,
            episode_idx,
            principal_scope_id=principal_scope_id,
            source=source,
            dataset_instruction=record.instruction,
            media_identity=record.media_identity,
            video_windows=record.video_windows,
            annotation_author_id=annotation_author_id,
            expected_snapshot_id=expected_snapshot_id,
        )
        verified = await service.get_episode_media_record(dataset_id, episode_idx)
        if verified is None or (verified.media_identity, verified.video_windows, verified.instruction) != (
            record.media_identity,
            record.video_windows,
            record.instruction,
        ):
            raise SavedInputError("Media changed while resolving saved inputs")
        if views:
            if not set(views).issubset(record.video_paths):
                raise SavedInputError("Unknown camera selection", 422)
            record = replace(
                record,
                video_paths={view: record.video_paths[view] for view in views},
                video_windows={view: window for view, window in record.video_windows.items() if view in views},
                media_identity={view: record.media_identity[view] for view in views} if record.media_identity else None,
            )
        return record, snapshot
    except SavedInputError as error:
        logger.warning("Saved judge input rejected for episode %d", int(episode_idx))
        raise HTTPException(status_code=error.status_code, detail=str(error)) from None
    except ValueError:
        raise HTTPException(status_code=409, detail="Saved input source changed or is unavailable") from None
    except StorageError:
        logger.error("Saved judge input storage unavailable")
        raise HTTPException(status_code=503, detail="Saved input storage unavailable") from None


def _resolve_episode(
    service: DatasetService,
    dataset_id: str,
    episode_idx: int,
    *,
    views: tuple[str, ...] = (),
):
    """Return the matching ``EpisodeRecord`` or ``None`` if not found."""
    from physical_ai_dataset_io.lerobot import iter_episodes
    from physical_ai_dataset_io.media import validate_video_path

    base_path = getattr(service, "base_path", None)
    if not base_path:
        raise HTTPException(
            status_code=503,
            detail="VLM judge requires a local dataset path (base_path)",
        )
    dataset_root = _dataset_root(service, dataset_id)
    if not dataset_root.exists():
        raise HTTPException(status_code=404, detail=f"Dataset '{dataset_id}' not found")

    try:
        for record in iter_episodes(
            dataset_root,
            views=views or None,
            indices=[episode_idx],
            limit=1,
            video_validator=lambda path: validate_video_path(path, dataset_root),
        ):
            return record
    except (OSError, ValueError) as err:
        logger.exception("Invalid judge dataset media")
        raise HTTPException(status_code=400, detail="Invalid media input") from err
    return None


def _dataset_root(service: DatasetService, dataset_id: str) -> Path:
    """Resolve the on-disk root of ``dataset_id`` under the local data dir."""
    base_path = getattr(service, "base_path", None)
    if not base_path:
        raise HTTPException(
            status_code=503,
            detail="VLM judge requires a local dataset path (base_path)",
        )
    base_root = validate_path_containment(Path(base_path), Path(base_path))
    root = validate_path_containment(base_root.joinpath(*_dataset_path_parts(dataset_id)), base_root)
    return root


def _dataset_path_parts(dataset_id: str) -> tuple[str, ...]:
    sanitized = sanitize_user_string(dataset_id)
    parts = tuple(sanitized.split("--"))
    if not parts:
        raise HTTPException(status_code=400, detail="Invalid dataset_id")
    for part in parts:
        if "\x00" in part or part in ("", ".", "..") or "/" in part or "\\" in part or Path(part).name != part:
            raise HTTPException(
                status_code=400,
                detail="Path traversal detected: resolved path escapes dataset directory",
            )
    return parts


def _validate_view_name(view: str) -> str:
    sanitized = sanitize_user_string(view)
    if (
        "\x00" in sanitized
        or sanitized in (".", "..")
        or "/" in sanitized
        or "\\" in sanitized
        or not sanitized.strip()
        or _VIEW_NAME_RE.fullmatch(sanitized) is None
    ):
        raise ValueError(f"Invalid view: {sanitized!r}")
    return sanitized


def _judge_cache_dir(service: DatasetService, dataset_id: str) -> Path:
    """Per-dataset judgment cache, stored beside the dataset's annotations.

    Results live under ``<dataset>/annotations/vlm_judge/`` so they travel with
    the dataset and are reused on subsequent runs over the same episode.
    """
    return _dataset_root(service, dataset_id) / "annotations" / "vlm_judge"


def _prompt_version() -> str:
    from evaluation.vlm_judge.prompts import PROMPT_VERSION

    return PROMPT_VERSION
