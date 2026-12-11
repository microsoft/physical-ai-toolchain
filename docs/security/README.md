---
sidebar_position: 1
title: Security Documentation
description: Index of security documentation including threat model and deployment security guide
author: Microsoft Robotics-AI Team
ms.date: 2026-12-09
ms.topic: overview
keywords:
  - security
  - threat model
  - deployment
  - vulnerability
  - compliance
---

## 📋 Overview

Security documentation for the Physical AI Toolchain covering threat analysis, deployment hardening, and vulnerability reporting.

## 📄 Documents

| Document                                                     | Description                                                                       |
|--------------------------------------------------------------|-----------------------------------------------------------------------------------|
| [Threat Model](threat-model.md)                              | Repository aggregate for profiles, cross-component risk, migration, and assurance |
| [Deployment Security Guide](../operations/security-guide.md) | Security configuration inventory and deployment responsibilities                  |
| [Release Verification](release-verification.md)              | Verify release artifact provenance and SBOM attestations                          |
| [Workflow Permissions](workflow-permissions.md)              | GitHub Actions permission scopes and OSSF Scorecard exceptions                    |
| [Vulnerability reporting](pathname://../../SECURITY.md)      | Microsoft security policy and vulnerability-reporting process                     |

## 🧩 Threat-Model Authority

The canonical [component registry](../../scripts/security/threat-model-components.json) identifies eleven assessment units. Eight active or partial runtime roots own local STRIDE meaning in their `SECURITY.md` files; the [repository aggregate](threat-model.md) owns TM-01 repository/CI risk, deployment profiles, cross-component threats, unique risk rollup, historical migration, and assurance.

| Component                        | Local model                                                             | State     |
|----------------------------------|-------------------------------------------------------------------------|-----------|
| TM-02 Cloud/local platform       | [Infrastructure model](pathname://../../infrastructure/SECURITY.md)     | `active`  |
| TM-03 Edge data capture          | [Data-pipeline model](pathname://../../data-pipeline/SECURITY.md)       | `active`  |
| TM-04 Data management            | [Data-management model](pathname://../../data-management/SECURITY.md)   | `active`  |
| TM-05 Training                   | [Training model](pathname://../../training/SECURITY.md)                 | `active`  |
| TM-06 Evaluation                 | [Evaluation model](pathname://../../evaluation/SECURITY.md)             | `active`  |
| TM-07 Fleet delivery             | [Fleet-deployment model](pathname://../../fleet-deployment/SECURITY.md) | `partial` |
| TM-08 GPU offload                | [GPU-offload model](pathname://../../gpu-offload/SECURITY.md)           | `active`  |
| TM-09 AVOPS synthetic generation | [AVOPS model](pathname://../../AVOPS/SECURITY.md)                       | `active`  |

TM-10 `synthetic-data/` and TM-11 fleet intelligence remain `planned` aggregate-owned entries. They are not assessed runtimes and do not inherit controls from AVOPS or fleet delivery.

## 🔒 Security Posture

The repository contains infrastructure, a FastAPI/React Dataviewer, data capture and curation, training, evaluation, VLM judging, AVOPS synthetic generation, fleet-image/inference tooling, GPU offload, and physical-control examples. Local-direct, local-K3s, managed-cloud, edge-GitOps, and multi-site Arc profiles do not share one identity, network, evidence, or safety boundary.

The [threat model](threat-model.md) documents:

- Component-local flows, assets, adversaries, STRIDE threats, controls, evidence, gaps, and owners
- Cross-component data/model/identity/actuation flows and a deduplicated current risk rollup
- Profile, capability, threat-status, and evidence-state dimensions as separate fields
- A 19/19 historical migration ledger without carrying prior risk status forward
- A reference assessment, assurance limits, and explicit human/deployment evidence gates

A structural check or reviewed Markdown reference does not certify live deployment security, control effectiveness, risk acceptance, model fitness, or physical safety. Environment evidence remains operator-owned, and qualified security, AI/ML, privacy, supply-chain, and robotics-safety review remains required where applicable.

The [security guide](../operations/security-guide.md) documents default security configurations and deployment-team responsibilities. Use the root [vulnerability-reporting policy](pathname://../../SECURITY.md) for private vulnerability disclosure; do not report a vulnerability as a threat-model gap.

## 🛠️ Operational Scripts

Automated security and freshness checks that run on GitHub Actions schedules and publish findings to the Security tab.

| Script                                                                                                                                                            | Workflow                                                            | Purpose                                                                                                                                                                               |
|-------------------------------------------------------------------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`scripts/security/Modules/PinnedToolVersions.psm1`](../../scripts/security/Modules/PinnedToolVersions.psm1)                                                      | `check-binary-freshness.yml`, `check-binary-integrity.yml`          | Provide literal tool version discovery across tracked shell, PowerShell, JSON, and JSONC files                                                                                        |
| [`scripts/security/Test-BinaryFreshness.ps1`](https://github.com/microsoft/physical-ai-toolchain/blob/main/scripts/security/Test-BinaryFreshness.ps1)             | `check-binary-integrity.yml`                                        | Verify pinned binary SHA-256 hashes and detect Helm chart version drift (SARIF output)                                                                                                |
| [`scripts/security/Test-DependencyPinning.ps1`](https://github.com/microsoft/physical-ai-toolchain/blob/main/scripts/security/Test-DependencyPinning.ps1)         | `dependency-pinning-scan.yml`                                       | Validate exact pins for GitHub Actions, packages, inline pip/uv installs, workflow container images, and AzureML environment assets (Dockerfile base images: OpenSSF Scorecard)       |
| [`scripts/security/Test-ThreatModelConsistency.ps1`](../../scripts/security/Test-ThreatModelConsistency.ps1)                                                      | `pester-tests.yml`                                                  | Fail closed on registry, frontmatter, STRIDE, ID, reference, risk, review-state, planned-scope, and migration-coverage drift                                                          |
| [`scripts/security/Test-PublicDependencyFeeds.ps1`](https://github.com/microsoft/physical-ai-toolchain/blob/main/scripts/security/Test-PublicDependencyFeeds.ps1) | `public-dependency-feeds.yml`                                       | Reject private mirrors, non-canonical registries, credentialed package URLs, insecure package-manager settings, and missing or weak npm/uv lockfile integrity                         |
| [`scripts/security/Test-SHAStaleness.ps1`](https://github.com/microsoft/physical-ai-toolchain/blob/main/scripts/security/Test-SHAStaleness.ps1)                   | `sha-staleness-check.yml`                                           | Detect SHA pins that have drifted behind upstream release tags                                                                                                                        |
| [`scripts/update-chart-hashes.sh`](https://github.com/microsoft/physical-ai-toolchain/blob/main/scripts/update-chart-hashes.sh)                                   | Run manually after chart bumps                                      | Refresh pinned Helm chart versions and SHA-256 hashes in `infrastructure/setup/defaults.conf`                                                                                         |
| [`scripts/update-image-digests.sh`](https://github.com/microsoft/physical-ai-toolchain/blob/main/scripts/update-image-digests.sh)                                 | `check-image-digest-freshness.yml` (weekly); manual after tag bumps | Detect registry digest drift and refresh `@sha256` pins and derived AzureML environment versions across tracked non-Dockerfile surfaces; excludes gh-aw lock files and test artifacts |

Script parameters vary by check: `Test-BinaryFreshness.ps1` uses `-SarifFile` and `-ConfigPreview`, `Test-DependencyPinning.ps1` uses `-Format sarif -OutputPath <path>`, `Test-SHAStaleness.ps1` uses `-OutputFormat` and `-OutputPath`, and `update-image-digests.sh` uses `--check --sarif-output <path>`.

Run `pwsh -NoProfile -File scripts/security/Test-ThreatModelConsistency.ps1 -FailOnViolation` after threat-model or component changes. The existing `pester-tests.yml` lane runs the focused Pester suite for registered runtime scopes and threat-model or shared control surfaces; it does not add a second validator invocation. A passing result proves structural consistency only, not threat completeness, control effectiveness, live deployment posture, risk acceptance, model fitness, or physical safety.

`check-binary-freshness.yml` uses `PinnedToolVersions.psm1` to discover configured tool pins without per-file workflow registration. Discovery excludes `scripts/tests/Fixtures/` and `*.Tests.ps1` while retaining executable test helpers.

`update-image-digests.sh --check` exits 0 when pins are current, 2 when image-digest or AzureML environment-version drift findings are written to SARIF, and 1 for resolution or report-generation failures. The scheduled workflow keeps drift non-gating while propagating failures.

The script resolves anonymous OCI registries, including hosts with ports. It acquires anonymous pull tokens only for Docker Hub, GHCR, and NGC; registries that require other authentication flows are not supported.

Run `scripts/update-chart-hashes.sh` locally whenever a pinned Helm chart version is updated so `defaults.conf` stays in sync. Likewise, run `scripts/update-image-digests.sh` after bumping a container image tag so the `@sha256` digest pins stay in sync.

`Test-DependencyPinning.ps1 -Apply` rewrites tag-pinned GitHub Actions references with their resolved commit SHAs in place; run it manually to remediate pinning findings.

`Test-DependencyPinning.ps1` also flags unpinned inline `pip install` / `uv pip install` commands embedded in workflow YAML and shell scripts, scanned under the `shell-inline-pip` type. A compliant install uses an exact `==` pin, a lockfile (`-r`/`--requirement`, a `uv export | uv pip install` pipe, or frozen `uv sync`), or an editable local project (`-e .`). To exempt an intentional non-pin, add a `# pinning-ignore` comment on the install line:

```bash
uv pip install "numpy>=1.26,<2.0"  # pinning-ignore
```

Under the `docker` type, the scanner flags workflow-YAML `image:` references that are not pinned by an immutable `@sha256` digest. Submission-time templated (`{{ image }}`) and shell-variable references are skipped.

Under the `azureml-environments` type, AzureML `environment:` asset references require an explicit version; labels and unversioned references are mutable and rejected. Repository policy also rejects the ambiguous explicit version name `latest`; use a digest-derived version. Refresh digest and environment pins with `scripts/update-image-digests.sh`. To exempt an intentional non-pin, add a `# pinning-ignore` comment on the `image:` or `environment:` line, or on the line directly above it.

Under the `workflow-npm-commands` type, the scanner flags `npm install`, `npm i`, `npm update`, and `npm install-test` (and the `npm.cmd` shim) in workflow and composite-action `run:` steps, requiring `npm ci` for reproducible installs from the lockfile. Indentation-aware parsing confines detection to `run:` block content, so npm in step names, keys, or comments is not flagged. Add a `# pinning-ignore` comment on or directly above the command line to exempt an intentional non-`ci` install.

## 🔍 Container Scan Categories

The [container scan workflow](../../.github/workflows/container-scan.yml) scans digest-pinned external `FROM` references from tracked `Dockerfile` and `Containerfile` sources. [The lane map](../../scripts/security/container-scan-lanes.json) binds each logical scan role to source slots. The `trivy-image-<lane-id>` category remains stable when its image tag or digest changes; the SARIF filename still uses a full-reference hash to distinguish concrete images.

SARIF fingerprints also affect alert continuity, so a stable category does not guarantee unchanged alert IDs.

Each map entry has an `id` and a nonempty `sources` array of `{ "path": "...", "from": 0 }` objects. `path` is a tracked repository-relative file path, and `from` is the zero-based ordinal of **every** case-insensitive `FROM` statement in that file, including internal stages and ARG-templated stages. The map does not copy tags or digests.

### Add or Update a Lane

1. Add the digest-pinned external base-image reference to a tracked source file and identify its `path` and `from` ordinal.
2. Add a map entry with a unique lowercase kebab-case `id` for a new scan role. If the exact image reference already belongs to a lane, add the source slot to that lane instead; one exact reference cannot belong to multiple lanes.
3. Run `bash scripts/security/discover-base-images.sh --matrix` from the repository root. Check the returned `lane`, `image`, and `category` entries against the intended scan roles.

Repeat validation after moving or reordering a base-image source and update its bindings. The helper rejects unmapped, stale, duplicate, or ambiguous bindings rather than omitting a scan. Retain the lane ID when a source moves without changing its role. If two sources assigned to one lane diverge, review the roles and give a distinct role a new ID; do not select one reference arbitrarily.

## 🔗 Related Resources

- [Contributing security review](../contributing/security-review.md): Contributor security checklist for pull requests
- [Azure security documentation](https://learn.microsoft.com/azure/security/): Authoritative security guidance for Azure services
- [AKS baseline architecture](https://learn.microsoft.com/azure/architecture/reference-architectures/containers/aks/baseline-aks): Production-ready AKS security patterns

---

<!-- markdownlint-disable MD036 -->
*🤖 Crafted with precision by ✨Copilot following brilliant human instruction,
then carefully refined by our team of discerning human reviewers.*
<!-- markdownlint-enable MD036 -->
