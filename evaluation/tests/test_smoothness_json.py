"""Check the JSON written by the action smoothness CLI."""

import json
import sys
from pathlib import Path

import pytest


def test_short_episode_writes_strict_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unavailable derivatives and sample deviations are missing, not zero."""
    pytest.importorskip("pandas")
    from metrics import analyze_action_smoothness as smoothness

    meta = tmp_path / "meta"
    meta.mkdir()
    (meta / "info.json").write_text("{}")
    (meta / "episodes.jsonl").write_text('{"episode_index":0}\n')
    data = tmp_path / "data"
    data.mkdir()
    (data / "frames.jsonl").write_text(
        '{"episode_index":0,"frame_index":0,"action":[0]}\n{"episode_index":0,"frame_index":1,"action":[2]}\n'
    )
    output = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", ["smoothness", "--datasets", str(tmp_path), "--output", str(output)])

    assert smoothness.main() == 0
    report = json.loads(output.read_text(), parse_constant=pytest.fail)["datasets"][0]
    episode = report["episodes"][0]
    assert episode["accel_rms"] is None
    assert episode["jerk_rms"] is None
    assert episode["sparc_velocity_norm"] is None
    assert episode["direction_reversals"] == 0
    assert report["aggregate"]["path_length"]["std"] is None
    assert report["aggregate"]["path_length"]["mean"] == 2
