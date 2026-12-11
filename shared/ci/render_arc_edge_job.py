#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
# cspell:ignore igpu nvgpu nvhost
"""Render an ephemeral Kubernetes Job that runs one Arc edge verification suite.

The Job runs as a non-root user with a read-only root filesystem, no service
account token, no host networking, and no added capabilities. It is pinned to the
profile's nodes with a ``nodeSelector`` and requests one ``nvidia.com/gpu`` only
for GPU suites. The output is JSON, which ``kubectl apply -f`` accepts directly.

The script uses only the Python standard library so CI agents can run it with the
system ``python3`` from any working directory.

Example:
    python3 shared/ci/render_arc_edge_job.py --profile edge-l4t-cu126 \\
        --suite jetson-l4t-gpu-smoke --job-name arc-verify-1234 \\
        --git-sha 0123456789ab --output /tmp/arc-edge-job.json
"""

from __future__ import annotations

import argparse
import base64
import copy
import json
import re
import sys
from pathlib import Path
from typing import Any

from plan_arc_edge_matrix import (
    DEFAULT_PROFILES_FILE,
    Catalog,
    PlanError,
    Profile,
    Suite,
    incompatibility,
    load_catalog,
)

EXIT_SUCCESS = 0
EXIT_ERROR = 2

DEFAULT_NAMESPACE = "ci-edge-verify"
DEFAULT_HIL_DIR = Path(__file__).resolve().parents[2] / "evaluation" / "hil"

NON_ROOT_ID = 65534
TTL_SECONDS_AFTER_FINISHED = 300
TMP_SIZE_LIMIT = "128Mi"
CONTAINER_RESOURCES = {
    "requests": {"cpu": "250m", "memory": "256Mi"},
    "limits": {"cpu": "1", "memory": "1Gi"},
}
MACHINE_BY_ARCH = {"amd64": "x86_64", "arm64": "aarch64"}
HIL_FILES = {
    "HIL_RUNNER_B64": Path("no_command_runner.py"),
    "HIL_CONFIG_B64": Path("config") / "ur10e-no-command.json",
    "HIL_OBSERVATIONS_B64": Path("config") / "ur10e-observations.jsonl",
}

_DNS_LABEL = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")
_GIT_SHA = re.compile(r"^[0-9a-fA-F]{7,40}$")

_PREFLIGHT = """\
fail() { echo "arc-edge-verify: $*" >&2; exit 1; }
[ "$(id -u)" -ne 0 ] || fail "container is running as root"
machine="$(uname -m)"
[ "$machine" = "$ARC_EDGE_EXPECTED_MACHINE" ] || fail "expected $ARC_EDGE_EXPECTED_MACHINE but found $machine"
"""

_CPU_SMOKE = """\
for device in /dev/nvidia0 /dev/nvidiactl /dev/dri/renderD128; do
  [ ! -e "$device" ] || fail "unexpected GPU device $device in a CPU suite"
done
"""

_HIL_NO_COMMAND = """\
mkdir -p /tmp/hil/config
printf '%s' "$HIL_RUNNER_B64" | base64 -d > /tmp/hil/no_command_runner.py
printf '%s' "$HIL_CONFIG_B64" | base64 -d > /tmp/hil/config/ur10e-no-command.json
printf '%s' "$HIL_OBSERVATIONS_B64" | base64 -d > /tmp/hil/config/ur10e-observations.jsonl
result="$(python3 /tmp/hil/no_command_runner.py --config /tmp/hil/config/ur10e-no-command.json \\
  --output-dir /tmp/hil/out --workflow-name "$ARC_EDGE_JOB_NAME" --backend-name arc-edge \\
  --pool-name "$ARC_EDGE_PROFILE")"
printf '%s\\n' "$result"
case "$result" in *'"applied_actions":0'*) ;; *) fail "no-command run applied actions" ;; esac
case "$result" in *'"rejection_code":"NO_COMMAND_TRANSPORT"'*) ;; *) fail "command probe was not rejected" ;; esac
"""

_L4T_GPU_SMOKE = """\
[ -r /etc/nv_tegra_release ] || fail "/etc/nv_tegra_release is not visible; check the NVIDIA container runtime"
head -n 1 /etc/nv_tegra_release
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi || fail "nvidia-smi could not access the GPU"
else
  gpu_node=""
  for device in /dev/nvgpu/igpu0/ctrl /dev/nvhost-ctrl-gpu; do
    if [ -e "$device" ]; then gpu_node="$device"; break; fi
  done
  [ -n "$gpu_node" ] || fail "no Jetson GPU device node is visible; check the NVIDIA container runtime"
  { : <>"$gpu_node"; } 2>/dev/null || fail "cannot open $gpu_node; check GPU device permissions"
  echo "Jetson GPU device: $gpu_node"
fi
"""

_GPU_SMOKE = """\
command -v nvidia-smi >/dev/null 2>&1 || fail "nvidia-smi was not injected; check the NVIDIA container runtime"
nvidia-smi -L
"""

_RESULT = """\
printf 'ARC_EDGE_RESULT={"schema_version":1,"kind":"arc-edge-verify","suite":"%s","profile":"%s",\
"job_name":"%s","git_sha":"%s","machine":"%s","status":"passed"}\\n' \\
  "$ARC_EDGE_SUITE" "$ARC_EDGE_PROFILE" "$ARC_EDGE_JOB_NAME" "$ARC_EDGE_GIT_SHA" "$machine"
"""


class RenderError(ValueError):
    """Raised when a Job cannot be rendered safely."""


def _suite_script(profile: Profile, suite: Suite) -> str:
    if suite.kind == "cpu-smoke":
        body = _CPU_SMOKE
    elif suite.kind == "hil-no-command":
        body = _HIL_NO_COMMAND
    elif profile.gpu_stack == "l4t-cu126":
        body = _L4T_GPU_SMOKE
    else:
        body = _GPU_SMOKE
    return _PREFLIGHT + body + _RESULT


def _hil_env(hil_dir: Path) -> list[dict[str, str]]:
    env = []
    for name, relative in HIL_FILES.items():
        path = hil_dir / relative
        if not path.is_file():
            raise RenderError(f"HiL fixture {path} is missing; pass --hil-dir")
        env.append({"name": name, "value": base64.b64encode(path.read_bytes()).decode("ascii")})
    env.append({"name": "PYTHONDONTWRITEBYTECODE", "value": "1"})
    return env


def render_job(
    catalog: Catalog,
    profile_name: str,
    suite_name: str,
    job_name: str,
    namespace: str,
    git_sha: str,
    hil_dir: Path,
) -> dict[str, Any]:
    """Build the Kubernetes Job manifest for one profile and suite.

    Args:
        catalog: Validated capability catalog.
        profile_name: Capability profile of the target cluster.
        suite_name: Verification suite to run.
        job_name: Kubernetes Job name (DNS label).
        namespace: Kubernetes namespace for the Job (DNS label).
        git_sha: Abbreviated or full commit SHA under test.
        hil_dir: Directory containing the HiL no-command runner and fixtures.

    Returns:
        A ``batch/v1`` Job manifest.

    Raises:
        RenderError: If an input is invalid or the pair is incompatible.
    """
    for field, value in (("--job-name", job_name), ("--namespace", namespace)):
        if not _DNS_LABEL.match(value):
            raise RenderError(f"{field} must be a lowercase DNS label of at most 63 characters: {value!r}")
    if not _GIT_SHA.match(git_sha):
        raise RenderError(f"--git-sha must be 7-40 hexadecimal characters: {git_sha!r}")
    profile = catalog.profiles.get(profile_name)
    if profile is None:
        raise RenderError(f"--profile {profile_name!r} is not defined in the profiles file")
    suite = catalog.suites.get(suite_name)
    if suite is None:
        raise RenderError(f"--suite {suite_name!r} is not defined in the profiles file")
    reason = incompatibility(profile, suite)
    if reason:
        raise RenderError(f"suite {suite_name!r} cannot run on profile {profile_name!r}: {reason}")

    sha = git_sha.lower()
    labels = {
        "app.kubernetes.io/name": "arc-edge-verify",
        "app.kubernetes.io/managed-by": "arc-edge-ci",
        "physical-ai.microsoft.com/profile": profile_name,
        "physical-ai.microsoft.com/suite": suite_name,
        "physical-ai.microsoft.com/git-sha": sha,
    }
    env = [
        {"name": "ARC_EDGE_JOB_NAME", "value": job_name},
        {"name": "ARC_EDGE_PROFILE", "value": profile_name},
        {"name": "ARC_EDGE_SUITE", "value": suite_name},
        {"name": "ARC_EDGE_GIT_SHA", "value": sha},
        {"name": "ARC_EDGE_EXPECTED_MACHINE", "value": MACHINE_BY_ARCH[profile.arch]},
        {"name": "HOME", "value": "/tmp"},
        {"name": "TMPDIR", "value": "/tmp"},
    ]
    if suite.kind == "hil-no-command":
        env.extend(_hil_env(hil_dir))

    resources = copy.deepcopy(CONTAINER_RESOURCES)
    if suite.gpu_count > 0:
        for bounds in resources.values():
            bounds["nvidia.com/gpu"] = str(suite.gpu_count)

    container = {
        "name": "verify",
        "image": suite.image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["/bin/sh", "-ceu"],
        "args": [_suite_script(profile, suite)],
        "env": env,
        "resources": resources,
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}],
    }
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": job_name, "namespace": namespace, "labels": labels},
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": suite.timeout_seconds,
            "ttlSecondsAfterFinished": TTL_SECONDS_AFTER_FINISHED,
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "enableServiceLinks": False,
                    "hostNetwork": False,
                    "nodeSelector": dict(profile.node_selector),
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": NON_ROOT_ID,
                        "runAsGroup": NON_ROOT_ID,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [container],
                    "volumes": [{"name": "tmp", "emptyDir": {"sizeLimit": TMP_SIZE_LIMIT}}],
                },
            },
        },
    }


def create_parser() -> argparse.ArgumentParser:
    """Create the command-line parser."""
    parser = argparse.ArgumentParser(description="Render an Arc edge verification Kubernetes Job.")
    parser.add_argument("--profile", required=True, help="capability profile of the target cluster")
    parser.add_argument("--suite", required=True, help="verification suite to run")
    parser.add_argument("--job-name", required=True, help="Kubernetes Job name")
    parser.add_argument("--namespace", default=DEFAULT_NAMESPACE, help="Kubernetes namespace for the Job")
    parser.add_argument("--git-sha", required=True, help="commit SHA under test (7-40 hex characters)")
    parser.add_argument("--output", type=Path, help="manifest path; prints to stdout when omitted")
    parser.add_argument("--profiles-file", type=Path, default=DEFAULT_PROFILES_FILE, help="capability catalog")
    parser.add_argument("--hil-dir", type=Path, default=DEFAULT_HIL_DIR, help="HiL runner and fixture directory")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Render the Job manifest.

    Args:
        argv: Arguments to parse instead of ``sys.argv``.

    Returns:
        Process exit code.
    """
    args = create_parser().parse_args(argv)
    try:
        catalog = load_catalog(args.profiles_file)
        job = render_job(catalog, args.profile, args.suite, args.job_name, args.namespace, args.git_sha, args.hil_dir)
    except (PlanError, RenderError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_ERROR

    manifest = json.dumps(job, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(manifest, encoding="utf-8")
    else:
        sys.stdout.write(manifest)
    return EXIT_SUCCESS


if __name__ == "__main__":
    sys.exit(main())
