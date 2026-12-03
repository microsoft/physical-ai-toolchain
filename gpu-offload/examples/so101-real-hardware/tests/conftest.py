"""Make the docker/ integration modules importable exactly as the image exposes them."""

from __future__ import annotations

import sys
from pathlib import Path

_DOCKER_DIR = str(Path(__file__).resolve().parents[1] / "docker")
if _DOCKER_DIR not in sys.path:
    sys.path.insert(0, _DOCKER_DIR)
