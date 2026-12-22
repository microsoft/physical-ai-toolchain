"""Regression tests for the action smoothness report."""

import json
import sys
from pathlib import Path

import pytest


def test_path_length_p95_is_not_maximum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A path length of 20 is the maximum, while the 95th percentile is 19."""
    pd = pytest.importorskip("pandas")
    from metrics import analyze_action_smoothness as smoothness

    episodes = pd.DataFrame({"episode_index": range(21)})
    frames = pd.DataFrame(
        [{"episode_index": i, "frame_index": j, "action": [float(i * j)]} for i in range(21) for j in range(2)]
    )
    monkeypatch.setattr(smoothness, "_load_dataset", lambda root: (episodes, frames, {}))
    output = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", ["smoothness", "--datasets", str(tmp_path), "--output", str(output)])

    assert smoothness.main() == 0
    line = next(line for line in capsys.readouterr().out.splitlines() if line.strip().startswith("path_length "))
    assert "p95=19.0000" in line
    stats = json.loads(output.read_text())["datasets"][0]["aggregate"]["path_length"]
    assert stats["p95"] == 19
    assert stats["max"] == 20
