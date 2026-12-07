"""Environment and runtime compatibility helpers for LeRobot training scripts.

Single source of truth for interpreting JSON-array env vars such as
``BLOB_URLS`` and ``DATASET_ASSETS``. Consumers in :mod:`train` and
:mod:`checkpoints` import these helpers instead of comparing the raw env
string to ``""``/``"[]"`` sentinels, which is fragile to whitespace,
pretty-printed JSON, and ``[""]``/``[null]`` payloads.
"""

from __future__ import annotations

import json
import os
from importlib.metadata import version


def default_tracking_flag() -> str:
    """Return the tracking-disable flag supported by the installed LeRobot.

    Resolve metadata at call time and propagate missing or invalid versions.
    Import packaging lazily because dataset helpers run before runtime installation.
    """
    from packaging.version import Version

    return "--wandb.enable=false" if Version(version("lerobot")) < Version("0.7.0") else "--trackio.enable=false"


def append_default_tracking_flag(arguments: list[str]) -> None:
    """Append the installed backend's default only if neither backend was configured."""
    if not any(arg.startswith(("--wandb.", "--trackio.")) for arg in arguments):
        arguments.append(default_tracking_flag())


def parse_url_list_env(env_value: str | None) -> list[str]:
    """Return the stripped non-empty string entries from a JSON-array env value.

    Returns ``[]`` for any of: ``None``, the empty string, malformed JSON,
    JSON values that aren't a list, an empty list, or a list whose entries
    are all rejected (non-string, empty, or whitespace-only).
    """
    if not env_value:
        return []
    try:
        parsed = json.loads(env_value)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [item.strip() for item in parsed if isinstance(item, str) and item.strip()]


def dataset_source() -> str:
    """Return where the training dataset comes from: ``local``, ``blob``, or ``hf``.

    ``DATASET_DIR`` names a complete dataset already on disk, such as one mounted from the local
    data root; otherwise ``BLOB_URLS`` selects a Blob download, and anything else reads from the
    Hugging Face Hub by ``DATASET_REPO_ID``.
    """
    if os.environ.get("DATASET_DIR", "").strip():
        return "local"
    if has_blob_urls():
        return "blob"
    return "hf"


def has_blob_urls(env_value: str | None = None) -> bool:
    """Return ``True`` iff ``env_value`` resolves to at least one blob URL.

    When called without an argument, reads ``BLOB_URLS`` from
    ``os.environ``. Tolerates whitespace and pretty-printed JSON.
    """
    if env_value is None:
        env_value = os.environ.get("BLOB_URLS", "")
    return bool(parse_url_list_env(env_value))
