"""The image installs exactly the dependencies pyproject.toml pins (and uv.lock locks)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent


def test_containerfile_pins_match_pyproject():
    pinned = set(tomllib.loads((HERE / "pyproject.toml").read_text())["project"]["dependencies"])
    install = re.search(r"pip install --no-cache-dir ([^\n]+)", (HERE / "Containerfile").read_text())
    assert install, "Containerfile has no pip install line"
    assert set(install.group(1).split()) == pinned
