# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
# cspell:ignore sbsa riscv rocm
"""Unit tests for the Arc edge hardware verification matrix planner."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

_CI_DIR = Path(__file__).resolve().parents[1]


def _load_planner() -> ModuleType:
    """Import the planner the way CI runs it: as a script beside its catalog."""
    if str(_CI_DIR) not in sys.path:
        sys.path.insert(0, str(_CI_DIR))
    return importlib.import_module("plan_arc_edge_matrix")


planner = _load_planner()

ORIN = {"key": "orin-01", "cluster_name": "orin-01-k3s", "profile": "edge-l4t-cu126"}
ORIN_SBSA = {"key": "orin-jp7-01", "cluster_name": "orin-jp7-01-k3s", "profile": "edge-sbsa-cu130-64g"}
SPARK = {"key": "spark-01", "cluster_name": "spark-01-k3s", "profile": "edge-sbsa-cu130-128g"}
RTX = {"key": "rtx-01", "cluster_name": "rtx_01", "profile": "edge-amd64-cu130", "resource_group": "rg-ci-edge"}
WINDOWS = {"key": "win-01", "cluster_name": "win-01", "profile": "edge-win-amd64-cpu"}


def _run(tmp_path: Path, targets: list[dict[str, object]] | str, *extra: str) -> tuple[int, dict[str, object], str]:
    """Run the planner CLI and return its exit code, parsed matrix, and summary."""
    output = tmp_path / "github-output.txt"
    summary = tmp_path / "summary.md"
    targets_json = targets if isinstance(targets, str) else json.dumps(targets)
    code = planner.main(
        ["--targets-json", targets_json, "--github-output", str(output), "--summary-file", str(summary), *extra]
    )
    matrix = {}
    if output.exists():
        line = next(line for line in output.read_text().splitlines() if line.startswith("matrix-json="))
        matrix = json.loads(line.split("=", 1)[1])
    return code, matrix, summary.read_text() if summary.exists() else ""


def _pairs(matrix: dict[str, object]) -> list[tuple[str, str]]:
    return [(entry["key"], entry["suite"]) for entry in matrix["include"]]


class TestCatalog:
    def test_given_repository_catalog_when_loaded_then_every_suite_runs_on_some_linux_profile(self) -> None:
        # Act
        catalog = planner.load_catalog(planner.DEFAULT_PROFILES_FILE)

        # Assert
        for suite in catalog.suites.values():
            assert any(planner.incompatibility(profile, suite) is None for profile in catalog.profiles.values())

    @pytest.mark.parametrize(
        ("mutate", "message"),
        [
            (lambda data: data.update(schema_version=2), "schema_version 1"),
            (lambda data: data["suites"]["hil-cpu-smoke"].update(image="alpine:3.22.1"), "pinned"),
            (lambda data: data["suites"]["hil-cpu-smoke"].update(kind="shell"), "kind"),
            (lambda data: data["suites"]["hil-cpu-smoke"].update(required_arch=["riscv64"]), "unsupported"),
            (lambda data: data["suites"]["hil-cpu-smoke"].update(gpu_count=True), "gpu_count"),
            (lambda data: data["profiles"]["edge-linux-cpu"].update(node_selector={}), "node_selector"),
            (lambda data: data["profiles"]["edge-linux-cpu"].update(gpu_stack="rocm"), "gpu_stack"),
        ],
    )
    def test_given_invalid_catalog_when_loaded_then_raises(self, tmp_path: Path, mutate, message: str) -> None:
        # Arrange
        data = json.loads(planner.DEFAULT_PROFILES_FILE.read_text())
        mutate(data)
        path = tmp_path / "profiles.json"
        path.write_text(json.dumps(data))

        # Act & Assert
        with pytest.raises(planner.PlanError, match=message):
            planner.load_catalog(path)

    def test_given_missing_catalog_when_loaded_then_raises(self, tmp_path: Path) -> None:
        with pytest.raises(planner.PlanError, match="cannot read"):
            planner.load_catalog(tmp_path / "missing.json")


class TestPlanMatrix:
    def test_given_multiple_devices_when_planning_auto_then_selects_only_compatible_suites(
        self, tmp_path: Path
    ) -> None:
        # Act
        code, matrix, _ = _run(tmp_path, [SPARK, ORIN, ORIN_SBSA])

        # Assert
        assert code == 0
        assert _pairs(matrix) == [
            ("orin-01", "hil-cpu-smoke"),
            ("orin-01", "hil-no-command"),
            ("orin-01", "jetson-l4t-gpu-smoke"),
            ("orin-jp7-01", "arm64-sbsa-cu130-smoke"),
            ("orin-jp7-01", "hil-cpu-smoke"),
            ("orin-jp7-01", "hil-no-command"),
            ("spark-01", "arm64-sbsa-cu130-smoke"),
            ("spark-01", "hil-cpu-smoke"),
            ("spark-01", "hil-no-command"),
        ]

    def test_given_matrix_entry_when_planned_then_fields_are_strings_for_pipeline_matrix(self, tmp_path: Path) -> None:
        # Act
        _, matrix, _ = _run(tmp_path, [ORIN, RTX], "--suite", "hil-cpu-smoke")

        # Assert
        orin, rtx = sorted(matrix["include"], key=lambda entry: entry["key"])
        assert orin == {
            "key": "orin-01",
            "cluster_name": "orin-01-k3s",
            "profile": "edge-l4t-cu126",
            "suite": "hil-cpu-smoke",
            "os": "linux",
            "arch": "arm64",
            "gpu_stack": "l4t-cu126",
        }
        assert rtx["resource_group"] == "rg-ci-edge"
        assert all(isinstance(value, str) for entry in matrix["include"] for value in entry.values())

    def test_given_explicit_target_when_planning_then_only_that_target_runs(self, tmp_path: Path) -> None:
        # Act
        _, matrix, _ = _run(tmp_path, [ORIN, RTX], "--target-device", "rtx-01")

        # Assert
        assert {key for key, _ in _pairs(matrix)} == {"rtx-01"}

    def test_given_incompatible_explicit_suite_when_planning_then_empty_matrix_with_reason(
        self, tmp_path: Path
    ) -> None:
        # Act
        code, matrix, summary = _run(tmp_path, [ORIN], "--suite", "amd64-cu130-gpu-smoke")

        # Assert
        assert code == 0
        assert matrix == {"include": []}
        assert "skipped: requires arch amd64" in summary

    @pytest.mark.parametrize("target_device", ["all", "orin-01"])
    def test_given_disabled_target_when_planning_then_skipped(self, tmp_path: Path, target_device: str) -> None:
        # Act
        code, matrix, summary = _run(tmp_path, [{**ORIN, "enabled": False}], "--target-device", target_device)

        # Assert
        assert code == 0
        assert matrix == {"include": []}
        assert "skipped: disabled" in summary

    def test_given_windows_profile_when_planning_auto_then_no_linux_suite_runs(self, tmp_path: Path) -> None:
        # Act
        _, matrix, summary = _run(tmp_path, [WINDOWS])

        # Assert
        assert matrix == {"include": []}
        assert "requires os linux" in summary

    def test_given_no_targets_when_planning_then_empty_matrix_succeeds(self, tmp_path: Path) -> None:
        # Act
        code, matrix, summary = _run(tmp_path, "[]")

        # Assert
        assert code == 0
        assert matrix == {"include": []}
        assert "No targets are configured." in summary


class TestFailClosed:
    @pytest.mark.parametrize(
        ("targets", "extra", "message"),
        [
            ("", (), "empty"),
            ("$(ARC_EDGE_TARGETS)", (), "not valid JSON"),
            ('{"key": "x"}', (), "JSON array"),
            (json.dumps(["orin"]), (), "must be an object"),
            (json.dumps([{**ORIN, "profile": "edge-quantum"}]), (), "unknown profile"),
            (json.dumps([{**ORIN, "cluster_name": "-bad"}]), (), "Arc cluster name"),
            (json.dumps([{**ORIN, "key": "bad key"}]), (), "target key"),
            (json.dumps([{**ORIN, "enabled": "yes"}]), (), "boolean"),
            (json.dumps([{**ORIN, "resource_group": "rg."}]), (), "resource group"),
            (json.dumps([{**ORIN, "subscription": "x"}]), (), "unknown fields"),
            (json.dumps([ORIN, {**SPARK, "key": "ORIN-01"}]), (), "duplicate target key"),
            (json.dumps([ORIN, {**SPARK, "cluster_name": "orin-01-k3s"}]), (), "duplicate target cluster_name"),
            (json.dumps([ORIN]), ("--target-device", "rtx-01"), "not a key"),
            (json.dumps([ORIN]), ("--suite", "rocm-smoke"), "not defined"),
        ],
    )
    def test_given_invalid_input_when_planning_then_exits_with_error_and_no_output(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], targets: str, extra: tuple[str, ...], message: str
    ) -> None:
        # Act
        code, matrix, _ = _run(tmp_path, targets, *extra)

        # Assert
        assert code == planner.EXIT_ERROR
        assert matrix == {}
        assert message in capsys.readouterr().err


class TestCli:
    def test_given_other_working_directory_when_run_without_profiles_file_then_uses_bundled_catalog(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Arrange
        monkeypatch.chdir(tmp_path)

        # Act
        code = planner.main(["--targets-json", json.dumps([ORIN]), "--suite", "hil-cpu-smoke"])

        # Assert
        assert code == 0
        assert json.loads(capsys.readouterr().out)["include"][0]["profile"] == "edge-l4t-cu126"

    def test_given_existing_output_file_when_planning_then_appends_single_matrix_line(self, tmp_path: Path) -> None:
        # Arrange
        output = tmp_path / "nested" / "github-output.txt"
        output.parent.mkdir()
        output.write_text("previous=value\n")

        # Act
        planner.main(["--targets-json", json.dumps([ORIN]), "--github-output", str(output)])

        # Assert
        lines = output.read_text().splitlines()
        assert lines[0] == "previous=value"
        assert [line.split("=", 1)[0] for line in lines[1:]] == ["matrix-json", "matrix-count"]
        assert lines[2] == "matrix-count=3"
