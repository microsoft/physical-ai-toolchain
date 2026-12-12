"""Shared fail-closed primitives for accessibility package boundaries."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def validate_sha(value: Any, *, length: int) -> str:
    require(
        isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None,
        "An exact lowercase digest or revision is required",
    )
    return value


def parse_time(value: Any, *, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError(f"{label} time must be an ISO timestamp") from error
    require(parsed.tzinfo is not None, f"{label} time must include a UTC offset")
    return parsed


def _unique_json(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        require(key not in result, "Duplicate JSON keys are not allowed")
        result[key] = value
    return result


def decode_json(data: str | bytes, *, object_message: str = "Expected a JSON object") -> dict[str, Any]:
    result = json.loads(data, object_pairs_hook=_unique_json)
    require(isinstance(result, dict), object_message)
    return result


def read_json(path: Path) -> dict[str, Any]:
    """Read one JSON object without accepting duplicate keys or another root type."""
    return decode_json(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    """Write stable, human-readable JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def inventory(root: Path, *, label: str) -> list[dict[str, Any]]:
    """Inventory an ordinary directory with stable paths, sizes, and SHA-256 digests."""
    require(
        root.is_dir() and not root.is_symlink() and not root.is_junction(),
        f"{label} root must be an ordinary directory",
    )
    files: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*")):
        require(
            not path.is_symlink() and not path.is_junction(),
            f"{label} symlinks and junctions are forbidden",
        )
        if path.is_dir():
            continue
        require(path.is_file(), f"{label} entries must be regular files")
        content = path.read_bytes()
        files.append(
            {
                "path": path.relative_to(root).as_posix(),
                "sizeBytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        )
    return files
