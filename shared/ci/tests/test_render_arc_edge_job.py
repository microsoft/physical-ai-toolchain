# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
# cspell:ignore sbsa rocm igpu nvgpu nvhost
"""Unit tests for the Arc edge verification Job renderer."""

from __future__ import annotations

import base64
import importlib
import json
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from types import ModuleType

_CI_DIR = Path(__file__).resolve().parents[1]


def _load_renderer() -> ModuleType:
    """Import the renderer the way CI runs it: as a script beside the planner."""
    if str(_CI_DIR) not in sys.path:
        sys.path.insert(0, str(_CI_DIR))
    return importlib.import_module("render_arc_edge_job")


renderer = _load_renderer()
CATALOG = renderer.load_catalog(renderer.DEFAULT_PROFILES_FILE)
COMPATIBLE_PAIRS = [
    (profile, suite)
    for profile in sorted(CATALOG.profiles)
    for suite in sorted(CATALOG.suites)
    if renderer.incompatibility(CATALOG.profiles[profile], CATALOG.suites[suite]) is None
]
_POSIX_SHELL = shutil.which("sh") is not None and sys.platform != "win32"


def _render(profile: str = "edge-l4t-cu126", suite: str = "hil-cpu-smoke", **overrides: Any) -> dict[str, Any]:
    arguments = {
        "job_name": "arc-verify-1234",
        "namespace": "ci-edge-verify",
        "git_sha": "0123456789AB",
        "hil_dir": renderer.DEFAULT_HIL_DIR,
        **overrides,
    }
    return renderer.render_job(CATALOG, profile, suite, **arguments)


def _container(job: dict[str, Any]) -> dict[str, Any]:
    return job["spec"]["template"]["spec"]["containers"][0]


def _env(job: dict[str, Any]) -> dict[str, str]:
    return {item["name"]: item["value"] for item in _container(job)["env"]}


class TestHardening:
    @pytest.mark.parametrize(("profile", "suite"), COMPATIBLE_PAIRS)
    def test_given_compatible_pair_when_rendered_then_pod_is_locked_down(self, profile: str, suite: str) -> None:
        # Act
        job = _render(profile, suite)

        # Assert
        pod = job["spec"]["template"]["spec"]
        container = _container(job)
        assert job["spec"]["backoffLimit"] == 0
        assert job["spec"]["ttlSecondsAfterFinished"] == 300
        assert job["spec"]["activeDeadlineSeconds"] == CATALOG.suites[suite].timeout_seconds
        assert pod["securityContext"] == {
            "runAsNonRoot": True,
            "runAsUser": 65534,
            "runAsGroup": 65534,
            "seccompProfile": {"type": "RuntimeDefault"},
        }
        assert container["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        }
        assert pod["automountServiceAccountToken"] is False
        assert pod["hostNetwork"] is False
        assert pod["restartPolicy"] == "Never"
        assert "runtimeClassName" not in pod
        assert pod["volumes"] == [{"name": "tmp", "emptyDir": {"sizeLimit": "128Mi"}}]
        assert container["volumeMounts"] == [{"name": "tmp", "mountPath": "/tmp"}]
        assert pod["nodeSelector"] == CATALOG.profiles[profile].node_selector
        assert container["image"] == CATALOG.suites[suite].image
        assert len(pod["containers"]) == 1

    def test_given_gpu_suite_when_rendered_then_requests_and_limits_one_gpu(self) -> None:
        # Act
        resources = _container(_render("edge-amd64-cu130", "amd64-cu130-gpu-smoke"))["resources"]

        # Assert
        assert resources == {
            "requests": {"cpu": "250m", "memory": "256Mi", "nvidia.com/gpu": "1"},
            "limits": {"cpu": "1", "memory": "1Gi", "nvidia.com/gpu": "1"},
        }

    def test_given_cpu_suite_when_rendered_then_bounds_cpu_and_memory_without_gpu(self) -> None:
        # Act
        resources = _container(_render("edge-linux-cpu", "hil-cpu-smoke"))["resources"]

        # Assert
        assert resources == {"requests": {"cpu": "250m", "memory": "256Mi"}, "limits": {"cpu": "1", "memory": "1Gi"}}

    def test_given_short_uppercase_sha_when_rendered_then_labels_use_lowercase_sha(self) -> None:
        # Act
        job = _render()

        # Assert
        assert job["metadata"]["labels"]["physical-ai.microsoft.com/git-sha"] == "0123456789ab"
        assert job["spec"]["template"]["metadata"]["labels"] == job["metadata"]["labels"]
        assert _env(job)["ARC_EDGE_EXPECTED_MACHINE"] == "aarch64"


class TestPayloads:
    def test_given_l4t_gpu_suite_when_rendered_then_checks_tegra_release(self) -> None:
        # Act
        script = _container(_render("edge-l4t-cu126", "jetson-l4t-gpu-smoke"))["args"][0]

        # Assert
        assert "/etc/nv_tegra_release" in script
        assert "nvidia-smi -L" not in script

    def test_given_discrete_gpu_suite_when_rendered_then_requires_nvidia_smi(self) -> None:
        # Act
        script = _container(_render("edge-sbsa-cu130-128g", "arm64-sbsa-cu130-smoke"))["args"][0]

        # Assert
        assert "nvidia-smi -L" in script

    def test_given_hil_suite_when_rendered_then_embeds_runner_and_fixtures(self) -> None:
        # Act
        env = _env(_render("edge-linux-cpu", "hil-no-command"))

        # Assert
        assert env["PYTHONDONTWRITEBYTECODE"] == "1"
        for name, relative in renderer.HIL_FILES.items():
            assert base64.b64decode(env[name]) == (renderer.DEFAULT_HIL_DIR / relative).read_bytes()

    @pytest.mark.skipif(not _POSIX_SHELL, reason="requires a POSIX shell")
    def test_given_hil_payload_when_executed_then_reports_no_applied_actions(self, tmp_path: Path) -> None:
        # Arrange
        job = _render("edge-linux-cpu", "hil-no-command")
        process = _run_payload(job, tmp_path)

        # Assert
        assert process.returncode == 0, process.stderr
        result = json.loads(process.stdout.split("HIL_NO_COMMAND_RESULT=", 1)[1].splitlines()[0])
        assert result["applied_actions"] == 0
        assert '"status":"passed"' in process.stdout

    @pytest.mark.skipif(not _POSIX_SHELL, reason="requires a POSIX shell")
    def test_given_runner_reports_applied_actions_when_executed_then_payload_fails(self, tmp_path: Path) -> None:
        # Arrange
        job = _render("edge-linux-cpu", "hil-no-command")
        rogue = "print('HIL_NO_COMMAND_RESULT={\"applied_actions\":1}')"
        env = {"HIL_RUNNER_B64": base64.b64encode(rogue.encode()).decode()}

        # Act
        process = _run_payload(job, tmp_path, env)

        # Assert
        assert process.returncode != 0
        assert "applied actions" in process.stderr

    @pytest.mark.skipif(not _POSIX_SHELL, reason="requires a POSIX shell")
    def test_given_l4t_nvidia_smi_fails_when_executed_then_payload_fails(self, tmp_path: Path) -> None:
        # Arrange
        job = _render("edge-l4t-cu126", "jetson-l4t-gpu-smoke")
        replacements, bin_dir = _fake_jetson(tmp_path, nvidia_smi_exit=9, gpu_node=True)

        # Act
        process = _run_payload(job, tmp_path, replacements=replacements, extra_path=bin_dir)

        # Assert
        assert process.returncode != 0
        assert "nvidia-smi could not access the GPU" in process.stderr
        assert "ARC_EDGE_RESULT=" not in process.stdout

    @pytest.mark.skipif(not _POSIX_SHELL, reason="requires a POSIX shell")
    def test_given_l4t_without_nvidia_smi_or_gpu_node_when_executed_then_payload_fails(self, tmp_path: Path) -> None:
        # Arrange
        job = _render("edge-l4t-cu126", "jetson-l4t-gpu-smoke")
        replacements, _ = _fake_jetson(tmp_path, nvidia_smi_exit=None, gpu_node=False)

        # Act
        process = _run_payload(job, tmp_path, replacements=replacements)

        # Assert
        assert process.returncode != 0
        assert "no Jetson GPU device node is visible" in process.stderr
        assert "ARC_EDGE_RESULT=" not in process.stdout

    @pytest.mark.skipif(not _POSIX_SHELL, reason="requires a POSIX shell")
    def test_given_l4t_without_nvidia_smi_and_open_gpu_node_when_executed_then_passes(self, tmp_path: Path) -> None:
        # Arrange
        job = _render("edge-l4t-cu126", "jetson-l4t-gpu-smoke")
        replacements, _ = _fake_jetson(tmp_path, nvidia_smi_exit=None, gpu_node=True)

        # Act
        process = _run_payload(job, tmp_path, replacements=replacements)

        # Assert
        assert process.returncode == 0, process.stderr
        assert '"status":"passed"' in process.stdout


def _fake_jetson(tmp_path: Path, *, nvidia_smi_exit: int | None, gpu_node: bool) -> tuple[dict[str, str], Path]:
    """Create a fake Tegra release file, GPU device node, and optional nvidia-smi."""
    release = tmp_path / "nv_tegra_release"
    release.write_text("# R36 (release), REVISION: 4.0\n")
    node = tmp_path / "nvhost-ctrl-gpu"
    if gpu_node:
        node.write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if nvidia_smi_exit is not None:
        tool = bin_dir / "nvidia-smi"
        tool.write_text(f"#!/bin/sh\necho 'Failed to initialize NVML' >&2\nexit {nvidia_smi_exit}\n")
        tool.chmod(0o755)
    replacements = {
        "/etc/nv_tegra_release": str(release),
        "/dev/nvgpu/igpu0/ctrl": str(tmp_path / "missing-igpu-ctrl"),
        "/dev/nvhost-ctrl-gpu": str(node),
    }
    return replacements, bin_dir


def _run_payload(
    job: dict[str, Any],
    tmp_path: Path,
    overrides: dict[str, str] | None = None,
    *,
    replacements: dict[str, str] | None = None,
    extra_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a container payload locally with /tmp redirected and a non-root id."""
    script = _container(job)["args"][0].replace("/tmp/hil", str(tmp_path / "hil"))
    for original, replacement in (replacements or {}).items():
        script = script.replace(original, replacement)
    env = {**_env(job), "ARC_EDGE_EXPECTED_MACHINE": platform.machine(), **(overrides or {})}
    env["PATH"] = f"{Path(sys.executable).parent}:/usr/bin:/bin"
    if extra_path is not None:
        env["PATH"] = f"{extra_path}:{env['PATH']}"
    return subprocess.run(
        ["sh", "-ceu", "id() { echo 1000; }\n" + script], env=env, capture_output=True, text=True, check=False
    )


class TestFailClosed:
    @pytest.mark.parametrize(
        ("profile", "suite", "overrides", "message"),
        [
            ("edge-l4t-cu126", "hil-cpu-smoke", {"job_name": "Arc_Verify"}, "--job-name"),
            ("edge-l4t-cu126", "hil-cpu-smoke", {"job_name": "a" * 64}, "--job-name"),
            ("edge-l4t-cu126", "hil-cpu-smoke", {"namespace": "ci edge"}, "--namespace"),
            ("edge-l4t-cu126", "hil-cpu-smoke", {"git_sha": "abc12"}, "--git-sha"),
            ("edge-l4t-cu126", "hil-cpu-smoke", {"git_sha": "zzzzzzz"}, "--git-sha"),
            ("edge-quantum", "hil-cpu-smoke", {}, "--profile"),
            ("edge-l4t-cu126", "rocm-smoke", {}, "--suite"),
            ("edge-l4t-cu126", "amd64-cu130-gpu-smoke", {}, "requires arch amd64"),
            ("edge-win-amd64-cpu", "hil-cpu-smoke", {}, "requires os linux"),
        ],
    )
    def test_given_invalid_request_when_rendered_then_raises(
        self, profile: str, suite: str, overrides: dict[str, str], message: str
    ) -> None:
        with pytest.raises(renderer.RenderError, match=message):
            _render(profile, suite, **overrides)

    def test_given_missing_hil_fixtures_when_rendering_hil_suite_then_raises(self, tmp_path: Path) -> None:
        with pytest.raises(renderer.RenderError, match="HiL fixture"):
            _render("edge-linux-cpu", "hil-no-command", hil_dir=tmp_path)


class TestCli:
    def test_given_other_working_directory_when_rendering_without_paths_then_writes_manifest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Arrange
        monkeypatch.chdir(tmp_path)
        output = tmp_path / "agent-temp" / "arc-edge-job.json"

        # Act
        code = renderer.main(
            [
                "--profile",
                "edge-linux-cpu",
                "--suite",
                "hil-no-command",
                "--job-name",
                "arc-verify-77",
                "--git-sha",
                "abcdef123456",
                "--output",
                str(output),
            ]
        )

        # Assert
        assert code == 0
        job = json.loads(output.read_text())
        assert job["kind"] == "Job"
        assert job["metadata"]["namespace"] == "ci-edge-verify"

    def test_given_no_output_when_rendering_then_prints_manifest(self, capsys: pytest.CaptureFixture[str]) -> None:
        # Act
        code = renderer.main(
            ["--profile", "edge-linux-cpu", "--suite", "hil-cpu-smoke", "--job-name", "j", "--git-sha", "abcdef1"]
        )

        # Assert
        assert code == 0
        assert json.loads(capsys.readouterr().out)["metadata"]["name"] == "j"

    def test_given_invalid_request_when_rendering_then_exits_with_error_and_writes_nothing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Arrange
        output = tmp_path / "job.json"

        # Act
        code = renderer.main(
            [
                "--profile",
                "edge-l4t-cu126",
                "--suite",
                "amd64-cu130-gpu-smoke",
                "--job-name",
                "j",
                "--git-sha",
                "abcdef1",
                "--output",
                str(output),
            ]
        )

        # Assert
        assert code == renderer.EXIT_ERROR
        assert not output.exists()
        assert "cannot run on profile" in capsys.readouterr().err
