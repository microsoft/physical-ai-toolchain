#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
# cspell:ignore sbsa
"""Plan the Arc edge hardware verification matrix.

Resolves a JSON catalog of Arc-enabled Kubernetes targets against the capability
profiles and verification suites in ``arc-edge-profiles.json`` and emits every
compatible ``{target, suite}`` pair. The matrix is written as one
``matrix-json={"include": [...]}`` line, the shape GitHub Actions ``fromJSON`` and
Azure Pipelines matrix conversion both consume.

The script uses only the Python standard library so CI agents can run it with the
system ``python3`` from any working directory.

Example:
    python3 shared/ci/plan_arc_edge_matrix.py \\
        --targets-json '[{"key": "orin-01", "cluster_name": "orin-01-k3s", "profile": "edge-l4t-cu126"}]' \\
        --github-output "$GITHUB_OUTPUT" --summary-file "$GITHUB_STEP_SUMMARY"
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EXIT_SUCCESS = 0
EXIT_ERROR = 2

DEFAULT_PROFILES_FILE = Path(__file__).resolve().parent / "arc-edge-profiles.json"

SUPPORTED_OS = ("linux", "windows")
SUPPORTED_ARCH = ("amd64", "arm64")
GPU_STACKS = ("none", "l4t-cu126", "sbsa-cu130", "amd64-cu130")
SUITE_KINDS = ("cpu-smoke", "hil-no-command", "gpu-smoke")
ALL_TARGETS = "all"
AUTO_SUITES = "auto"

# Azure Arc connected-cluster names: 1-63 alphanumerics, hyphens, or underscores.
_CLUSTER_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9])?$")
_TARGET_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_RESOURCE_GROUP = re.compile(r"^[A-Za-z0-9._()-]{0,89}[A-Za-z0-9_()-]$")
_DIGEST_IMAGE = re.compile(r"^[^@\s]+:[^@\s]+@sha256:[0-9a-f]{64}$")
_TARGET_FIELDS = {"key", "cluster_name", "profile", "resource_group", "enabled"}


class PlanError(ValueError):
    """Raised when the catalog, targets, or selection cannot be planned safely."""


@dataclass(frozen=True)
class Profile:
    """A device capability profile used for suite matching and node selection."""

    name: str
    os: str
    arch: str
    gpu_stack: str
    node_selector: dict[str, str]


@dataclass(frozen=True)
class Suite:
    """A verification suite and the capabilities it requires."""

    name: str
    kind: str
    required_os: tuple[str, ...]
    required_arch: tuple[str, ...]
    required_gpu_stacks: tuple[str, ...]
    gpu_count: int
    timeout_seconds: int
    image: str


@dataclass(frozen=True)
class Catalog:
    """Validated capability profiles and verification suites."""

    profiles: dict[str, Profile]
    suites: dict[str, Suite]


@dataclass(frozen=True)
class Target:
    """One Arc-enabled Kubernetes cluster available for verification."""

    key: str
    cluster_name: str
    profile: str
    resource_group: str | None
    enabled: bool


def _require_str(value: Any, field: str, allowed: tuple[str, ...] | None = None) -> str:
    if not isinstance(value, str) or not value:
        raise PlanError(f"{field} must be a non-empty string")
    if allowed is not None and value not in allowed:
        raise PlanError(f"{field} must be one of {', '.join(allowed)}; got {value!r}")
    return value


def _require_str_list(value: Any, field: str, allowed: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise PlanError(f"{field} must be a list of strings")
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise PlanError(f"{field} contains unsupported values: {', '.join(unknown)}")
    return tuple(value)


def _require_int(value: Any, field: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise PlanError(f"{field} must be an integer >= {minimum}")
    return value


def _parse_profile(name: str, raw: Any) -> Profile:
    if not isinstance(raw, dict):
        raise PlanError(f"profile {name!r} must be an object")
    selector = raw.get("node_selector")
    if (
        not isinstance(selector, dict)
        or not selector
        or not all(isinstance(key, str) and isinstance(value, str) for key, value in selector.items())
    ):
        raise PlanError(f"profile {name!r} node_selector must be a non-empty string map")
    return Profile(
        name=name,
        os=_require_str(raw.get("os"), f"profile {name!r} os", SUPPORTED_OS),
        arch=_require_str(raw.get("arch"), f"profile {name!r} arch", SUPPORTED_ARCH),
        gpu_stack=_require_str(raw.get("gpu_stack"), f"profile {name!r} gpu_stack", GPU_STACKS),
        node_selector=dict(selector),
    )


def _parse_suite(name: str, raw: Any) -> Suite:
    if not isinstance(raw, dict):
        raise PlanError(f"suite {name!r} must be an object")
    image = _require_str(raw.get("image"), f"suite {name!r} image")
    if not _DIGEST_IMAGE.match(image):
        raise PlanError(f"suite {name!r} image must be pinned as <image>:<tag>@sha256:<digest>")
    return Suite(
        name=name,
        kind=_require_str(raw.get("kind"), f"suite {name!r} kind", SUITE_KINDS),
        required_os=_require_str_list(raw.get("required_os"), f"suite {name!r} required_os", SUPPORTED_OS),
        required_arch=_require_str_list(raw.get("required_arch"), f"suite {name!r} required_arch", SUPPORTED_ARCH),
        required_gpu_stacks=_require_str_list(
            raw.get("required_gpu_stacks"), f"suite {name!r} required_gpu_stacks", GPU_STACKS
        ),
        gpu_count=_require_int(raw.get("gpu_count"), f"suite {name!r} gpu_count", 0),
        timeout_seconds=_require_int(raw.get("timeout_seconds"), f"suite {name!r} timeout_seconds", 1),
        image=image,
    )


def load_catalog(path: Path) -> Catalog:
    """Load and validate the capability-profile catalog.

    Args:
        path: Path to ``arc-edge-profiles.json``.

    Returns:
        The validated catalog.

    Raises:
        PlanError: If the file is missing, malformed, or violates the schema.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise PlanError(f"cannot read profiles file {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise PlanError(f"profiles file {path} is not valid JSON: {error}") from error
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise PlanError("profiles file must declare schema_version 1")
    profiles = raw.get("profiles")
    suites = raw.get("suites")
    if not isinstance(profiles, dict) or not profiles or not isinstance(suites, dict) or not suites:
        raise PlanError("profiles file must define non-empty profiles and suites objects")
    return Catalog(
        profiles={name: _parse_profile(name, value) for name, value in profiles.items()},
        suites={name: _parse_suite(name, value) for name, value in suites.items()},
    )


def incompatibility(profile: Profile, suite: Suite) -> str | None:
    """Explain why a suite cannot run on a profile.

    Args:
        profile: Device capability profile.
        suite: Verification suite.

    Returns:
        None when compatible, otherwise a short reason.
    """
    if profile.os not in suite.required_os:
        return f"requires os {'/'.join(suite.required_os) or 'none'}"
    if profile.arch not in suite.required_arch:
        return f"requires arch {'/'.join(suite.required_arch)}"
    if suite.required_gpu_stacks and profile.gpu_stack not in suite.required_gpu_stacks:
        return f"requires GPU stack {'/'.join(suite.required_gpu_stacks)}"
    return None


def _parse_target(index: int, raw: Any, catalog: Catalog) -> Target:
    if not isinstance(raw, dict):
        raise PlanError(f"target #{index} must be an object")
    unknown = sorted(set(raw) - _TARGET_FIELDS)
    if unknown:
        raise PlanError(f"target #{index} has unknown fields: {', '.join(unknown)}")
    key = _require_str(raw.get("key"), f"target #{index} key")
    if not _TARGET_KEY.match(key):
        raise PlanError(f"target key {key!r} must be 1-63 letters, digits, '.', '_', or '-'")
    cluster_name = _require_str(raw.get("cluster_name"), f"target {key!r} cluster_name")
    if not _CLUSTER_NAME.match(cluster_name):
        raise PlanError(f"target {key!r} cluster_name {cluster_name!r} is not a valid Arc cluster name")
    profile = _require_str(raw.get("profile"), f"target {key!r} profile")
    if profile not in catalog.profiles:
        raise PlanError(f"target {key!r} references unknown profile {profile!r}")
    resource_group = raw.get("resource_group")
    if resource_group is not None:
        resource_group = _require_str(resource_group, f"target {key!r} resource_group")
        if not _RESOURCE_GROUP.match(resource_group):
            raise PlanError(f"target {key!r} resource_group {resource_group!r} is not a valid resource group name")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise PlanError(f"target {key!r} enabled must be a boolean")
    return Target(key, cluster_name, profile, resource_group, enabled)


def parse_targets(targets_json: str, catalog: Catalog) -> list[Target]:
    """Parse and validate the JSON target catalog.

    Args:
        targets_json: JSON array of target objects.
        catalog: Validated capability catalog.

    Returns:
        Targets in input order.

    Raises:
        PlanError: If the JSON is malformed or a target is invalid or duplicated.
    """
    if not targets_json.strip():
        raise PlanError("--targets-json is empty; set the target catalog variable")
    try:
        raw = json.loads(targets_json)
    except json.JSONDecodeError as error:
        raise PlanError(f"--targets-json is not valid JSON: {error}") from error
    if not isinstance(raw, list):
        raise PlanError("--targets-json must be a JSON array")
    targets = [_parse_target(index, item, catalog) for index, item in enumerate(raw, start=1)]
    for field in ("key", "cluster_name"):
        seen = set()
        for target in targets:
            value = getattr(target, field).lower()
            if value in seen:
                raise PlanError(f"duplicate target {field} {getattr(target, field)!r}")
            seen.add(value)
    return targets


def plan_matrix(
    targets: list[Target], catalog: Catalog, target_device: str, suite: str
) -> tuple[list[dict[str, str]], list[tuple[str, str, str, str, str]]]:
    """Select every compatible target and suite pair.

    Args:
        targets: Validated targets.
        catalog: Validated capability catalog.
        target_device: Target key, or ``all``.
        suite: Suite name, or ``auto`` for every compatible suite.

    Returns:
        Matrix ``include`` entries and summary rows of
        ``(key, cluster, profile, suite, decision)``.

    Raises:
        PlanError: If ``target_device`` or ``suite`` names an unknown entry.
    """
    if target_device != ALL_TARGETS and target_device not in {target.key for target in targets}:
        raise PlanError(f"--target-device {target_device!r} is not a key in the target catalog")
    if suite != AUTO_SUITES and suite not in catalog.suites:
        raise PlanError(f"--suite {suite!r} is not defined in the profiles file")

    selected = [target for target in targets if target_device in (ALL_TARGETS, target.key)]
    suite_names = sorted(catalog.suites) if suite == AUTO_SUITES else [suite]
    include = []
    rows = []
    for target in sorted(selected, key=lambda item: item.key):
        if not target.enabled:
            rows.append((target.key, target.cluster_name, target.profile, "-", "skipped: disabled"))
            continue
        profile = catalog.profiles[target.profile]
        for suite_name in suite_names:
            reason = incompatibility(profile, catalog.suites[suite_name])
            if reason:
                rows.append((target.key, target.cluster_name, target.profile, suite_name, f"skipped: {reason}"))
                continue
            entry = {
                "key": target.key,
                "cluster_name": target.cluster_name,
                "profile": target.profile,
                "suite": suite_name,
                "os": profile.os,
                "arch": profile.arch,
                "gpu_stack": profile.gpu_stack,
            }
            if target.resource_group:
                entry["resource_group"] = target.resource_group
            include.append(entry)
            rows.append((target.key, target.cluster_name, target.profile, suite_name, "run"))
    return include, rows


def render_summary(include: list[dict[str, str]], rows: list[tuple[str, str, str, str, str]]) -> str:
    """Render the plan as a Markdown summary.

    Args:
        include: Matrix entries that will run.
        rows: Summary rows for every evaluated pair.

    Returns:
        Markdown text ending in a newline.
    """
    lines = ["## Arc edge hardware verification plan", ""]
    lines.append(f"{len(include)} target and suite pair(s) selected.")
    if rows:
        lines.extend(["", "| Target | Cluster | Profile | Suite | Decision |", "|---|---|---|---|---|"])
        lines.extend(f"| {' | '.join(row)} |" for row in rows)
    else:
        lines.extend(["", "No targets are configured."])
    return "\n".join(lines) + "\n"


def create_parser() -> argparse.ArgumentParser:
    """Create the command-line parser."""
    parser = argparse.ArgumentParser(description="Plan the Arc edge hardware verification matrix.")
    parser.add_argument("--targets-json", required=True, help="JSON array of Arc-enabled Kubernetes targets")
    parser.add_argument("--target-device", default=ALL_TARGETS, help="target key to run, or 'all'")
    parser.add_argument("--suite", default=AUTO_SUITES, help="suite to run, or 'auto' for every compatible suite")
    parser.add_argument("--github-output", type=Path, help="file to append the matrix-json output line to")
    parser.add_argument("--summary-file", type=Path, help="file to append the Markdown plan summary to")
    parser.add_argument("--profiles-file", type=Path, default=DEFAULT_PROFILES_FILE, help="capability catalog")
    return parser


def _append(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(text)


def main(argv: list[str] | None = None) -> int:
    """Plan the matrix and write its outputs.

    Args:
        argv: Arguments to parse instead of ``sys.argv``.

    Returns:
        Process exit code.
    """
    args = create_parser().parse_args(argv)
    try:
        catalog = load_catalog(args.profiles_file)
        targets = parse_targets(args.targets_json, catalog)
        include, rows = plan_matrix(targets, catalog, args.target_device, args.suite)
    except PlanError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_ERROR

    matrix_json = json.dumps({"include": include}, separators=(",", ":"))
    if args.github_output:
        _append(args.github_output, f"matrix-json={matrix_json}\nmatrix-count={len(include)}\n")
        print(f"Planned {len(include)} Arc edge target and suite pair(s).")
    else:
        print(matrix_json)
    if args.summary_file:
        _append(args.summary_file, render_summary(include, rows))
    return EXIT_SUCCESS


if __name__ == "__main__":
    sys.exit(main())
