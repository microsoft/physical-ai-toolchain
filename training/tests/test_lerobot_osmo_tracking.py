"""Tracking CLI compatibility in the OSMO training and base-policy mint commands."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENTRYPOINTS = {
    "training": (
        "training/il/scripts/lerobot-train-osmo-entry.sh",
        "# Build training command arguments",
        None,
    ),
    "evaluation": (
        "evaluation/sil/scripts/osmo-lerobot-eval-entry.sh",
        'if [[ "${BUILTIN_POLICY:-false}" == "true" ]]; then',
        "# Authenticate with HuggingFace Hub.",
    ),
}
_CAPTURE_EXIT_CODE = 97


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _run_tracking_command(
    tmp_path: Path, *, entrypoint: str, lerobot_version: str, builtin_policy: bool = True
) -> subprocess.CompletedProcess[str]:
    relative_path, start_marker, end_marker = _ENTRYPOINTS[entrypoint]
    source = (_REPO_ROOT / relative_path).read_text(encoding="utf-8")
    start = source.index(start_marker)
    end = source.index(end_marker, start) if end_marker is not None else len(source)
    script = "set -euo pipefail\n" + source[start:end]

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    python_stub = """#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == "-c" && "${2:-}" == *"torch.cuda.is_available()"* ]]; then
  exit 1
fi
if [[ "${1:-}" == "-m" ]]; then
  printf '%s\\n' "$@" >"$CAPTURE_TRAIN_ARGS"
  exit 97
fi
exec "$REAL_PYTHON" "$@"
"""
    _write_executable(fake_bin / "python", python_stub)
    _write_executable(fake_bin / "python3", python_stub)
    # Stop at training invocation, before the mint path checks or writes checkpoints.
    _write_executable(
        fake_bin / "lerobot-train",
        """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$@" >"$CAPTURE_TRAIN_ARGS"
exit 97
""",
    )
    dist_info = tmp_path / "lerobot-0.0.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: lerobot\nVersion: {lerobot_version}\n", encoding="utf-8"
    )
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": f"{tmp_path}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
            "REAL_PYTHON": sys.executable,
            "CAPTURE_TRAIN_ARGS": str(tmp_path / "train-args.txt"),
            "DATASET_SOURCE": "hf",
            "DATASET_DIR": str(tmp_path),
            "POLICY_TYPE": "diffusion",
            "OUTPUT_DIR": str(tmp_path / "output"),
            "BUILTIN_POLICY": str(builtin_policy).lower(),
        }
    )
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, cwd=_REPO_ROOT, timeout=30)


@pytest.mark.parametrize("entrypoint", ["training", "evaluation"])
@pytest.mark.parametrize(
    ("lerobot_version", "expected_flag"),
    [
        ("0.6.1", "--wandb.enable=false"),
        ("0.6.10", "--wandb.enable=false"),
        ("0.7.0rc1", "--wandb.enable=false"),
        ("0.7.0", "--trackio.enable=false"),
        ("0.7.0.post1", "--trackio.enable=false"),
        ("0.7.1", "--trackio.enable=false"),
        ("0.10.0", "--trackio.enable=false"),
        ("1.0.0", "--trackio.enable=false"),
    ],
)
def test_given_lerobot_version_when_running_osmo_command_then_selects_tracking_flag(
    tmp_path: Path, entrypoint: str, lerobot_version: str, expected_flag: str
) -> None:
    proc = _run_tracking_command(tmp_path, entrypoint=entrypoint, lerobot_version=lerobot_version)

    assert proc.returncode == _CAPTURE_EXIT_CODE, proc.stderr
    args = (tmp_path / "train-args.txt").read_text(encoding="utf-8").splitlines()
    assert [arg for arg in args if arg.startswith(("--wandb", "--trackio"))] == [expected_flag]
    assert "--policy.push_to_hub=false" in args
    assert "--dataset.video_backend=pyav" in args


@pytest.mark.parametrize("entrypoint", ["training", "evaluation"])
def test_given_invalid_lerobot_version_when_running_osmo_command_then_fails_before_training(
    tmp_path: Path, entrypoint: str
) -> None:
    proc = _run_tracking_command(tmp_path, entrypoint=entrypoint, lerobot_version="not-a-version")

    assert proc.returncode not in (0, _CAPTURE_EXIT_CODE)
    assert "InvalidVersion" in proc.stderr
    assert not (tmp_path / "train-args.txt").exists()


def test_given_builtin_policy_disabled_when_evaluating_then_skips_tracking_flag_selection(tmp_path: Path) -> None:
    proc = _run_tracking_command(
        tmp_path, entrypoint="evaluation", lerobot_version="not-a-version", builtin_policy=False
    )

    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "train-args.txt").exists()
