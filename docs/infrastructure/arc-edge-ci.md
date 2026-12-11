---
sidebar_position: 12
title: Arc Edge Hardware Verification
description: Run least-privilege verification Jobs on Azure Arc-enabled edge Kubernetes clusters from Azure Pipelines, GitHub Actions, or a workstation
author: Microsoft Robotics-AI Team
ms.date: 2026-12-10
ms.topic: how-to
keywords:
  - azure-arc
  - edge
  - jetson
  - hardware-verification
  - ci
---

<!-- cspell:ignore sbsa setvariable -->

Run real hardware checks on Jetson, DGX Spark, GPU workstations, and other edge devices without self-hosted runners, inbound firewall rules, or Owner access. A CI job reaches each device through Azure Arc cluster connect and runs a short-lived, non-root Kubernetes Job in one locked-down namespace.

## 🏗️ Architecture

Every run follows the same order. The first two steps hold no Azure credentials, so untrusted input never runs beside a token.

| Step | Tool                                       | Credentials | Result                                                           |
|------|--------------------------------------------|-------------|------------------------------------------------------------------|
| 1    | `shared/ci/plan_arc_edge_matrix.py`        | None        | Compatible `{target, suite}` pairs as `matrix-json`              |
| 2    | `shared/ci/render_arc_edge_job.py`         | None        | Hardened Kubernetes Job manifest for one pair                    |
| 3    | Protected CI environment approval          | None        | A maintainer approves access to physical hardware                |
| 4    | Federated sign-in, `az connectedk8s proxy` | CI identity | Loopback kubeconfig scoped to one cluster                        |
| 5    | `kubectl apply`, poll, logs, delete        | CI identity | Pass or fail from the Job, logs captured, Job and tunnel removed |

Arc cluster connect is outbound-only from the device, so the lab needs no inbound ports or VPN. Kubernetes RBAC on the device still authorizes every request, which keeps the CI identity confined to the `ci-edge-verify` namespace.

Rendered Jobs run as UID 65534 with a read-only root filesystem, a 128 MiB writable `/tmp`, no service account token, no host networking, all capabilities dropped, `backoffLimit: 0`, and explicit CPU and memory limits. GPU suites request exactly one `nvidia.com/gpu`.

## 🔐 Roles and Permissions

Only a one-time administrator needs elevated Azure roles. Contributors and reviewers need none.

| Persona                 | Azure role                                                                                              | Kubernetes access                             |
|-------------------------|---------------------------------------------------------------------------------------------------------|-----------------------------------------------|
| One-time administrator  | Owner or User Access Administrator on the CI resource group, once                                       | None                                          |
| Lab operators           | Kubernetes Cluster - Azure Arc Onboarding on the CI resource group                                      | cluster-admin on devices they onboard         |
| CI managed identity     | Azure Arc Kubernetes Reader and Azure Arc Enabled Kubernetes Cluster User Role on the CI resource group | `ci-edge-job-runner` Role in `ci-edge-verify` |
| Contributors, reviewers | None                                                                                                    | None                                          |

The `ci-edge-job-runner` Role can create, read, and delete Jobs and read pods, events, and pod logs. It cannot read Secrets, and the CI identity never receives a ClusterRoleBinding.

## 📦 Profiles and Suites

`shared/ci/arc-edge-profiles.json` is the source of truth for capability profiles, suites, and digest-pinned container images. `scripts/update-image-digests.sh` keeps its image digests current.

| Profile                | Hardware                                               | Node label (`physical-ai.microsoft.com/gpu-stack`) |
|------------------------|--------------------------------------------------------|----------------------------------------------------|
| `edge-l4t-cu126`       | Jetson Orin on JetPack 6 (Ubuntu 22.04)                | `l4t-cu126`                                        |
| `edge-sbsa-cu130-64g`  | Jetson AGX Orin on JetPack 7 (Ubuntu 24.04, 64 GB)     | `sbsa-cu130`                                       |
| `edge-sbsa-cu130-128g` | ARM64 SBSA GPU host such as DGX Spark or Thor (128 GB) | `sbsa-cu130`                                       |
| `edge-amd64-cu130`     | x86_64 GPU workstation or GPU-passthrough VM           | `amd64-cu130`                                      |
| `edge-linux-cpu`       | x86_64 CPU-only Linux host                             | `none`                                             |
| `edge-win-amd64-cpu`   | Windows x86_64 node; no suite targets it yet           | not used                                           |

| Suite                    | Runs on                                       | Checks                                                                                              |
|--------------------------|-----------------------------------------------|-----------------------------------------------------------------------------------------------------|
| `hil-cpu-smoke`          | Any Linux profile                             | Non-root, expected CPU architecture, no GPU device exposed                                          |
| `hil-no-command`         | Any Linux profile                             | UR10E-shaped HiL dry run rejects every command, applies none                                        |
| `jetson-l4t-gpu-smoke`   | `edge-l4t-cu126`                              | Tegra release visible; `nvidia-smi` succeeds when present, otherwise a Jetson GPU device node opens |
| `arm64-sbsa-cu130-smoke` | `edge-sbsa-cu130-64g`, `edge-sbsa-cu130-128g` | `nvidia-smi` lists the GPU                                                                          |
| `amd64-cu130-gpu-smoke`  | `edge-amd64-cu130`                            | `nvidia-smi` lists the GPU                                                                          |

## ⚙️ One-Time Azure Setup

An administrator runs these commands once. Replace every `<placeholder>`.

```bash
az group create --name <ci-arc-resource-group> --location <region> --tags <required-tags>
az identity create --name <ci-identity-name> --resource-group <ci-arc-resource-group>

principal_id=$(az identity show --name <ci-identity-name> --resource-group <ci-arc-resource-group> \
  --query principalId -o tsv)
scope=$(az group show --name <ci-arc-resource-group> --query id -o tsv)

for role in "Azure Arc Kubernetes Reader" "Azure Arc Enabled Kubernetes Cluster User Role"; do
  az role assignment create --assignee-object-id "$principal_id" \
    --assignee-principal-type ServicePrincipal --role "$role" --scope "$scope"
done
az role assignment create --assignee-object-id <lab-operators-group-object-id> \
  --assignee-principal-type Group --role "Kubernetes Cluster - Azure Arc Onboarding" --scope "$scope"
```

Federate the identity with the CI system that runs verification:

| CI system       | Federation                                                                                                                                                        |
|-----------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Azure Pipelines | Create an Azure Resource Manager service connection that uses workload identity federation with `<ci-identity-name>`                                              |
| GitHub Actions  | `az identity federated-credential create` with issuer `https://token.actions.githubusercontent.com` and subject `repo:<owner>/<repo>:environment:arc-edge-verify` |

Bind the federation to a protected environment that requires maintainer approval so no run reaches hardware unreviewed.

## 🔌 Onboard an Edge Device

Edge devices run Ubuntu 22.04 or 24.04. Upgrade a Jetson Orin on JetPack 5 (Ubuntu 20.04) to JetPack 6.2.1 (Ubuntu 22.04, `l4t-cu126`) or JetPack 7.2 (Ubuntu 24.04, `sbsa-cu130`) first, because Ubuntu 20.04 is past Azure Arc agent support.

A lab operator prepares K3s with [Ubuntu HiL Host and K3s Setup](../data-pipeline/edge-k3s-setup.md), runs `data-pipeline/setup/hil/05-enable-k3s-gpu.sh` on GPU hosts, and then connects the cluster with the CI grant and node label:

```bash
data-pipeline/setup/edge/05-connect-arc-kubernetes.sh \
  --subscription-id <subscription-id> --tenant-id <tenant-id> \
  --resource-group <ci-arc-resource-group> --location <region> \
  --cluster-name <arc-cluster-name> --kubeconfig <protected-k3s-kubeconfig> \
  --cluster-admin-signed-in-user \
  --ci-namespace-object-id <ci-identity-principal-id> \
  --gpu-stack-label l4t-cu126
```

Add `--node-name <node>` when the cluster has more than one node. Add `--config-preview` to review the plan without changing anything.

## 🎯 Register Targets

Store the target catalog as a non-secret CI variable, for example `ARC_EDGE_TARGETS`. Keep subscription, tenant, and client IDs in the protected environment, not in the catalog.

```json
[
  {"key": "orin-01", "cluster_name": "<arc-cluster-name>", "profile": "edge-l4t-cu126"},
  {"key": "gpu-ws-01", "cluster_name": "<arc-cluster-name>", "profile": "edge-amd64-cu130", "enabled": false}
]
```

| Field            | Required | Meaning                                                          |
|------------------|----------|------------------------------------------------------------------|
| `key`            | Yes      | Stable target name used by `--target-device`                     |
| `cluster_name`   | Yes      | Arc-enabled Kubernetes resource name                             |
| `profile`        | Yes      | Profile from `shared/ci/arc-edge-profiles.json`                  |
| `resource_group` | No       | Per-target resource group when targets span groups               |
| `enabled`        | No       | `false` keeps the target listed but skips it; defaults to `true` |

The planner fails closed on malformed JSON, unknown profiles, duplicate keys or cluster names, and unknown `--target-device` or `--suite` values. An empty catalog plans an empty matrix.

## 🚀 Wire a CI Pipeline

The planner appends one `matrix-json={"include":[...]}` line, plus `matrix-count`, to `--github-output`. Each entry carries `key`, `cluster_name`, `profile`, `suite`, `os`, `arch`, and `gpu_stack`, plus `resource_group` when set.

| CI system       | Matrix wiring                                                                                                                                                           |
|-----------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| GitHub Actions  | `strategy.matrix: ${{ fromJSON(needs.plan.outputs.matrix-json) }}`; serialize per device with `concurrency: { group: arc-edge-${{ matrix.cluster_name }}, queue: max }` |
| Azure Pipelines | Convert `include` to an object map keyed by target and suite, publish it with `task.setvariable ... isOutput=true`, and set `lockBehavior: sequential`                  |

A scalar GitHub Actions `concurrency` group keeps only one pending job and cancels the rest, so a GPU target's three suites could lose one without running. `queue: max` lets every suite wait its turn; do not combine it with `cancel-in-progress: true`. Where queueing is unavailable, run a device's suites one after another inside a single per-device job instead.

Each matrix job renders the manifest before signing in, then runs the Job through a loopback proxy. The proxy startup wait is bounded by `ARC_PROXY_STARTUP_TIMEOUT_SECONDS` (default 120):

```bash
python3 shared/ci/render_arc_edge_job.py --profile "$PROFILE" --suite "$SUITE" \
  --job-name "$JOB_NAME" --git-sha "$GIT_SHA" --output "$TMP_DIR/arc-edge-job.json"

# Sign in with the federated CI identity here, after rendering.
az extension add --name connectedk8s --version 1.11.6 --yes
startup_timeout="${ARC_PROXY_STARTUP_TIMEOUT_SECONDS:-120}"
[[ "$startup_timeout" =~ ^[1-9][0-9]*$ ]] || { echo "ARC_PROXY_STARTUP_TIMEOUT_SECONDS must be a positive integer" >&2; exit 1; }
kubeconfig="$TMP_DIR/arc-kubeconfig"
proxy_log="$TMP_DIR/arc-proxy.log"
az connectedk8s proxy --resource-group "$ARC_RESOURCE_GROUP" --name "$CLUSTER_NAME" \
  --file "$kubeconfig" --port 47011 >"$proxy_log" 2>&1 &
proxy_pid=$!
trap 'kubectl --kubeconfig "$kubeconfig" --request-timeout=30s -n ci-edge-verify delete job "$JOB_NAME" --ignore-not-found --wait=false
      kill "$proxy_pid" 2>/dev/null; rm -f "$kubeconfig"' EXIT

deadline=$((SECONDS + startup_timeout))
until kubectl --kubeconfig "$kubeconfig" --request-timeout=10s -n ci-edge-verify auth can-i create jobs >/dev/null 2>&1; do
  if ! kill -0 "$proxy_pid" 2>/dev/null; then
    echo "Arc proxy exited before it became ready:" >&2; cat "$proxy_log" >&2; exit 1
  fi
  if (( SECONDS >= deadline )); then
    echo "Arc proxy was not ready within ${startup_timeout}s:" >&2; cat "$proxy_log" >&2; exit 1
  fi
  sleep 2
done
kubectl --kubeconfig "$kubeconfig" --request-timeout=30s apply -f "$TMP_DIR/arc-edge-job.json"
```

Poll `.status.succeeded` and `.status.failed` on the Job with a timeout rather than waiting only for completion, so a failed pod ends the run immediately. Capture `kubectl logs job/<name>` before the trap deletes the Job. Each suite prints one `ARC_EDGE_RESULT=` JSON line on success.

## 💻 Preview Locally

The helpers use only the Python standard library and run the same way on Windows, macOS, and Linux. Neither one contacts Azure.

```bash
uv run --no-project --python 3.12 python shared/ci/plan_arc_edge_matrix.py \
  --targets-json '[{"key": "orin-01", "cluster_name": "orin-01-k3s", "profile": "edge-l4t-cu126"}]'

uv run --no-project --python 3.12 python shared/ci/render_arc_edge_job.py \
  --profile edge-l4t-cu126 --suite jetson-l4t-gpu-smoke --job-name local-preview --git-sha 0123456
```

## ➕ Add Hardware

Adding a device needs no code change:

1. Onboard the device with the matching `--gpu-stack-label`.
2. Append a target to the catalog variable.

A GPU workstation or a GPU-passthrough VM uses `edge-amd64-cu130`. New capability classes need a profile and suite in `shared/ci/arc-edge-profiles.json`.

> [!NOTE]
> Rendered Jobs run under PodSecurity `baseline` enforcement with `restricted` warnings, as UID 65534, with a read-only root filesystem. Confirm these settings on the first Jetson Orin onboarded with JetPack 6.2.1 or JetPack 7.2. If GPU device nodes are not readable by that user, fix device group permissions on the host rather than running the Job as root.

## 📚 Related Documentation

* [Ubuntu HiL Host and K3s Setup](../data-pipeline/edge-k3s-setup.md)
* [Deployment Guide](README.md)

<!-- markdownlint-disable MD036 -->
*🤖 Crafted with precision by ✨Copilot following brilliant human instruction,
then carefully refined by our team of discerning human reviewers.*
<!-- markdownlint-enable MD036 -->
