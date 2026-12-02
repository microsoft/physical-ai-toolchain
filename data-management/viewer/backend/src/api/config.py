"""
Application configuration loaded from environment variables.

Reads storage backend settings, Azure credentials, server config,
and CORS origins. Creates and returns the correct storage adapters
for the configured backend.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from physical_ai_curation.models import JudgeProviderId
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter, ValidationError, field_validator

from .detection_constants import ALLOWED_DETECTION_MODELS

logger = logging.getLogger(__name__)

_DEFAULT_CORS = (
    "http://localhost:5173,http://localhost:5174,http://localhost:5175,http://localhost:5176,http://localhost:5177"
)


class JudgeEndpoint(BaseModel):
    """An operator-approved OpenAI-compatible model endpoint."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    model_id: str = Field(pattern=r"^\S+$")
    base_url: HttpUrl
    revision: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{40}$")
    api_key_env: str | None = Field(default=None, pattern=r"^[A-Z_][A-Z0-9_]*$")

    @field_validator("base_url")
    @classmethod
    def validate_endpoint(cls, url: HttpUrl) -> HttpUrl:
        if url.username or url.password or url.query is not None or url.fragment is not None:
            raise ValueError("Judge endpoints cannot include credentials, query strings or fragments")
        if url.scheme != "https" and url.host not in {"127.0.0.1", "localhost", "[::1]"}:
            raise ValueError("Judge endpoints outside loopback require HTTPS")
        return url


def _judge_endpoints() -> Mapping[str, JudgeEndpoint]:
    try:
        endpoints = TypeAdapter(dict[JudgeProviderId, JudgeEndpoint]).validate_json(
            os.environ.get("VLM_JUDGE_PROVIDERS") or "{}"
        )
    except ValidationError:
        raise ValueError(
            "Invalid VLM_JUDGE_PROVIDERS: expected named model endpoints with valid IDs and URLs"
        ) from None
    if "default" in endpoints:
        raise ValueError("VLM_JUDGE_PROVIDERS cannot redefine the default provider")
    for name, endpoint in endpoints.items():
        if endpoint.api_key_env and not os.environ.get(endpoint.api_key_env):
            raise ValueError(f"Missing API key environment variable for judge provider {name}")
    return MappingProxyType(endpoints)


@dataclass(frozen=True)
class AppConfig:
    """Immutable application configuration loaded from environment variables."""

    storage_backend: str
    """Active storage backend: 'local' or 'azure'."""

    data_path: str
    """Local dataset directory (DATA_DIR). Used when storage_backend='local'."""

    azure_account_name: str | None
    """Azure Storage account name. Required when storage_backend='azure'."""

    azure_dataset_container: str | None
    """Blob container holding dataset files (videos, parquet, HDF5)."""

    azure_annotation_container: str | None
    """Blob container holding annotation JSON files. Falls back to dataset container."""

    azure_sas_token: str | None
    """SAS token for Azure auth. When absent, DefaultAzureCredential is used."""

    backend_host: str
    """Bind host for uvicorn. Use 0.0.0.0 in container deployments."""

    backend_port: int
    """Bind port for uvicorn."""

    cors_origins: list[str] = field(default_factory=list)
    """Allowed CORS origins for the frontend (literal matches only)."""

    cors_origin_regex: str | None = None
    """Optional regex for wildcard CORS origins (e.g. Terraform ``https://*.domain``)."""

    episode_cache_capacity: int = 32
    """Max episodes held in the LRU cache. 0 disables caching."""

    episode_cache_max_mb: int = 100
    """Max memory budget for the LRU cache in megabytes. 0 means count-only."""

    detection_models_dir: str = "./models"
    """Directory containing approved YOLO weight files."""

    detection_model_digests: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    """Approved model identifiers mapped to reviewed SHA-256 checkpoint digests."""

    detection_cache_max_size: int = 100
    """Maximum number of episode detection summaries retained in memory."""

    detection_cache_ttl_seconds: int = 3600
    """Seconds before an episode detection summary expires."""

    detection_confidence_threshold: float = 0.1
    """Default detection confidence when the request omits an override."""

    vlm_judge_enabled: bool = False
    """Whether the VLM-as-judge router is mounted."""

    vlm_judge_backend: str = "echo"
    """Backend kind: 'qwen3-vl', 'openai-compat', or 'echo'."""

    vlm_judge_model_id: str = "Qwen/Qwen3-VL-4B-Instruct"
    """Model identifier for the chosen backend."""

    vlm_judge_model_revision: str | None = None
    """Required full HF commit SHA for a Hub model; omit for an explicit local directory."""

    vlm_judge_base_url: str | None = None
    """OpenAI-compatible base URL (vLLM, NIM, Azure OpenAI)."""

    vlm_judge_api_key: str | None = None
    """API key for the OpenAI-compatible backend."""

    vlm_judge_providers: Mapping[str, JudgeEndpoint] = field(default_factory=lambda: MappingProxyType({}))
    """Additional endpoints selectable by name, never by caller-supplied URL."""

    vlm_judge_n_frames: int = 12
    """Number of frames sampled per episode."""

    vlm_judge_frame_size: int = 448
    """Square letterbox resolution in pixels for sampled frames."""

    vlm_judge_n_outcome_samples: int = 3
    """Outcome MCQ self-consistency sample count."""

    vlm_judge_voting_policy: str = "majority"
    """Outcome vote aggregation rule: 'majority', 'supermajority', or 'unanimous'."""

    vlm_judge_outcome_temperature: float = 0.6
    """Outcome sampling temperature."""

    vlm_judge_outcome_top_p: float = 0.95
    """Outcome nucleus sampling top_p."""

    vlm_judge_milestone_threshold: float = 0.85
    """Confidence threshold below which milestone decomposition runs."""

    vlm_judge_process_method: str = "gvl"
    """Process-reward method: 'gvl' (shuffle-and-rank) or 'chronological'."""

    vlm_judge_cache_dir: str | None = None
    """Directory for the SHA256-keyed result cache; None disables disk cache."""

    vlm_judge_job_dir: str | None = None
    """Shared durable local job root; defaults to DATA_DIR/.curation/judge."""

    vlm_judge_capacity: int = 1
    """Shared inference capacity, not a per-replica multiplier."""

    vlm_judge_capacity_scope: str = "configured-inference-device"
    """Common ownership scope for workers sharing the same inference device."""


def _split_cors_origins(cors_raw: str) -> tuple[list[str], str | None]:
    """Split CORS_ORIGINS into literal origins and an optional wildcard regex.

    Starlette's ``allow_origins`` matches literally, so values like
    ``https://*.example.com`` never match a real Origin header. Those entries
    are converted to a regex for ``allow_origin_regex`` instead.
    """
    literals: list[str] = []
    regex_parts: list[str] = []
    for origin in (o.strip() for o in cors_raw.split(",")):
        if not origin:
            continue
        if "*" in origin:
            # Escape then restore wildcards as ".*" so dots in the domain stay literal.
            regex_parts.append(re.escape(origin).replace(r"\*", ".*"))
        else:
            literals.append(origin)
    if not regex_parts:
        return literals, None
    return literals, "|".join(f"(?:{part})" for part in regex_parts)


def load_config(env_path: Path | None = None) -> AppConfig:
    """
    Load application configuration from environment variables.

    Args:
        env_path: Optional path to a .env file to load before reading env.

    Returns:
        Populated AppConfig instance.
    """
    if env_path is not None:
        from dotenv import load_dotenv

        load_dotenv(env_path)

    storage_backend = os.environ.get("STORAGE_BACKEND", "local").lower()
    data_path = os.environ.get("DATA_DIR", "./data")

    azure_account_name = os.environ.get("AZURE_STORAGE_ACCOUNT_NAME") or None
    azure_dataset_container = os.environ.get("AZURE_STORAGE_DATASET_CONTAINER") or None
    azure_annotation_container = os.environ.get("AZURE_STORAGE_ANNOTATION_CONTAINER") or None
    azure_sas_token = os.environ.get("AZURE_STORAGE_SAS_TOKEN") or None

    backend_host = os.environ.get("BACKEND_HOST", "127.0.0.1")
    backend_port = int(os.environ.get("BACKEND_PORT", "8000"))

    cors_raw = os.environ.get("CORS_ORIGINS", _DEFAULT_CORS)
    cors_origins, cors_origin_regex = _split_cors_origins(cors_raw)

    episode_cache_capacity = int(os.environ.get("EPISODE_CACHE_CAPACITY", "32"))
    episode_cache_max_mb = int(os.environ.get("EPISODE_CACHE_MAX_MB", "100"))

    detection_models_dir = os.environ.get("DETECTION_MODELS_DIR", "./models")
    detection_model_digests = _detection_model_digests_env()
    detection_cache_max_size = _positive_int_env("DETECTION_CACHE_MAX_SIZE", 100)
    detection_cache_ttl_seconds = _positive_int_env("DETECTION_CACHE_TTL_SECONDS", 3600)
    detection_confidence_threshold = _bounded_float_env("DETECTION_CONFIDENCE_THRESHOLD", 0.1)

    vlm_judge_enabled = os.environ.get("VLM_JUDGE_ENABLED", "false").lower() == "true"
    vlm_judge_backend = os.environ.get("VLM_JUDGE_BACKEND", "echo").lower()
    vlm_judge_model_id = os.environ.get("VLM_JUDGE_MODEL_ID", "Qwen/Qwen3-VL-4B-Instruct")
    vlm_judge_model_revision = os.environ.get("VLM_JUDGE_MODEL_REVISION") or None
    vlm_judge_base_url = os.environ.get("VLM_JUDGE_BASE_URL") or None
    vlm_judge_api_key = os.environ.get("VLM_JUDGE_API_KEY") or None
    vlm_judge_n_frames = _ranged_int_env("VLM_JUDGE_N_FRAMES", 12, minimum=2, maximum=24)
    vlm_judge_frame_size = _ranged_int_env("VLM_JUDGE_FRAME_SIZE", 448, minimum=128, maximum=1024)
    vlm_judge_n_outcome_samples = _ranged_int_env("VLM_JUDGE_N_OUTCOME_SAMPLES", 3, minimum=1, maximum=9)
    vlm_judge_voting_policy = os.environ.get("VLM_JUDGE_VOTING_POLICY", "majority").lower()
    if vlm_judge_voting_policy not in {"majority", "supermajority", "unanimous"}:
        raise ValueError("VLM_JUDGE_VOTING_POLICY must be 'majority', 'supermajority', or 'unanimous'")
    vlm_judge_outcome_temperature = _ranged_float_env("VLM_JUDGE_OUTCOME_TEMPERATURE", 0.6, minimum=0.0, maximum=2.0)
    vlm_judge_outcome_top_p = _ranged_float_env("VLM_JUDGE_OUTCOME_TOP_P", 0.95, minimum=0.05, maximum=1.0)
    vlm_judge_milestone_threshold = _ranged_float_env("VLM_JUDGE_MILESTONE_THRESHOLD", 0.85, minimum=0.0, maximum=1.0)
    vlm_judge_process_method = os.environ.get("VLM_JUDGE_PROCESS_METHOD", "gvl").lower()
    vlm_judge_cache_dir = os.environ.get("VLM_JUDGE_CACHE_DIR") or None

    return AppConfig(
        storage_backend=storage_backend,
        data_path=data_path,
        azure_account_name=azure_account_name,
        azure_dataset_container=azure_dataset_container,
        azure_annotation_container=azure_annotation_container,
        azure_sas_token=azure_sas_token,
        backend_host=backend_host,
        backend_port=backend_port,
        cors_origins=cors_origins,
        cors_origin_regex=cors_origin_regex,
        episode_cache_capacity=episode_cache_capacity,
        episode_cache_max_mb=episode_cache_max_mb,
        detection_models_dir=detection_models_dir,
        detection_model_digests=detection_model_digests,
        detection_cache_max_size=detection_cache_max_size,
        detection_cache_ttl_seconds=detection_cache_ttl_seconds,
        detection_confidence_threshold=detection_confidence_threshold,
        vlm_judge_enabled=vlm_judge_enabled,
        vlm_judge_backend=vlm_judge_backend,
        vlm_judge_model_id=vlm_judge_model_id,
        vlm_judge_model_revision=vlm_judge_model_revision,
        vlm_judge_base_url=vlm_judge_base_url,
        vlm_judge_api_key=vlm_judge_api_key,
        vlm_judge_providers=_judge_endpoints(),
        vlm_judge_n_frames=vlm_judge_n_frames,
        vlm_judge_frame_size=vlm_judge_frame_size,
        vlm_judge_n_outcome_samples=vlm_judge_n_outcome_samples,
        vlm_judge_voting_policy=vlm_judge_voting_policy,
        vlm_judge_outcome_temperature=vlm_judge_outcome_temperature,
        vlm_judge_outcome_top_p=vlm_judge_outcome_top_p,
        vlm_judge_milestone_threshold=vlm_judge_milestone_threshold,
        vlm_judge_process_method=vlm_judge_process_method,
        vlm_judge_cache_dir=vlm_judge_cache_dir,
        vlm_judge_job_dir=os.environ.get("VLM_JUDGE_JOB_DIR") or None,
        vlm_judge_capacity=_positive_int_env("VLM_JUDGE_CAPACITY", 1),
        vlm_judge_capacity_scope=os.environ.get("VLM_JUDGE_CAPACITY_SCOPE", "configured-inference-device"),
    )


def _positive_int_env(name: str, default: int) -> int:
    value = int(os.environ.get(name, str(default)))
    if value <= 0:
        raise ValueError(f"{name} must be greater than zero")
    return value


def _bounded_float_env(name: str, default: float) -> float:
    return _ranged_float_env(name, default, minimum=0.0, maximum=1.0)


def _ranged_int_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    value = int(os.environ.get(name, str(default)))
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _ranged_float_env(name: str, default: float, *, minimum: float, maximum: float) -> float:
    import math

    value = float(os.environ.get(name, str(default)))
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _detection_model_digests_env() -> Mapping[str, str]:
    name = "DETECTION_MODEL_DIGESTS"
    raw_value = os.environ.get(name, "{}")
    try:
        value: Any = json.loads(raw_value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{name} must be a JSON object") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")

    digests: dict[str, str] = {}
    for model_name, digest in value.items():
        if model_name not in ALLOWED_DETECTION_MODELS:
            raise ValueError(f"{name} contains an unapproved model identifier")
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-fA-F]{64}", digest) is None:
            raise ValueError(f"{name} values must be SHA-256 digests")
        digests[model_name] = digest.lower()
    return MappingProxyType(digests)


def create_annotation_storage(config: AppConfig):
    """
    Create the annotation storage adapter based on config.

    Returns LocalStorageAdapter when storage_backend='local', or
    AzureBlobStorageAdapter (using DefaultAzureCredential) when storage_backend='azure'.

    Args:
        config: Application configuration.

    Returns:
        Configured StorageAdapter instance.

    Raises:
        ValueError: If azure backend is requested but required config is missing.
        ImportError: If azure extras are not installed.
    """
    from .storage import LocalStorageAdapter

    if config.storage_backend == "azure":
        if not config.azure_account_name:
            raise ValueError("AZURE_STORAGE_ACCOUNT_NAME is required when STORAGE_BACKEND=azure")
        annotation_container = config.azure_annotation_container or config.azure_dataset_container
        if not annotation_container:
            raise ValueError(
                "AZURE_STORAGE_ANNOTATION_CONTAINER or AZURE_STORAGE_DATASET_CONTAINER is required "
                "when STORAGE_BACKEND=azure"
            )

        from .storage.azure import AzureBlobStorageAdapter

        logger.info(
            "Annotation storage: Azure Blob — account=%s container=%s auth=%s",
            config.azure_account_name,
            annotation_container,
            "SAS token" if config.azure_sas_token else "DefaultAzureCredential (MSI)",
        )
        return AzureBlobStorageAdapter(
            account_name=config.azure_account_name,
            container_name=annotation_container,
            sas_token=config.azure_sas_token,
            use_managed_identity=config.azure_sas_token is None,
        )

    logger.info("Annotation storage: local filesystem — path=%s", config.data_path)
    return LocalStorageAdapter(config.data_path)


def create_blob_dataset_provider(config: AppConfig):
    """
    Create a BlobDatasetProvider when storage_backend='azure'.

    Returns None only when storage_backend='local'.

    Args:
        config: Application configuration.

    Returns:
        BlobDatasetProvider instance or None.

    Raises:
        ValueError: If Azure dataset configuration is incomplete.
        ImportError: If Azure dataset dependencies are unavailable.
    """
    if config.storage_backend != "azure":
        return None
    if not config.azure_account_name or not config.azure_dataset_container:
        raise ValueError(
            "AZURE_STORAGE_ACCOUNT_NAME and AZURE_STORAGE_DATASET_CONTAINER are required when STORAGE_BACKEND=azure"
        )

    try:
        from .storage.blob_dataset import BlobDatasetProvider

        logger.info(
            "Dataset storage: Azure Blob — account=%s container=%s auth=%s",
            config.azure_account_name,
            config.azure_dataset_container,
            "SAS token" if config.azure_sas_token else "DefaultAzureCredential (MSI)",
        )
        return BlobDatasetProvider(
            account_name=config.azure_account_name,
            container_name=config.azure_dataset_container,
            sas_token=config.azure_sas_token,
        )
    except ImportError as exc:
        raise ImportError("Azure dataset dependencies unavailable: install the backend azure extra") from exc


# Global config instance (populated on first load_app_config() call)
_app_config: AppConfig | None = None


def get_app_config() -> AppConfig:
    """Return the global AppConfig, loading it on first call."""
    global _app_config
    if _app_config is None:
        _app_config = load_config()
    return _app_config
