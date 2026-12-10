---
description: 'Maintain registry-backed component and aggregate STRIDE threat models'
applyTo: 'infrastructure/**,data-pipeline/**,data-management/**,training/**,evaluation/**,fleet-deployment/**,gpu-offload/**,AVOPS/**,synthetic-data/**,fleet-intelligence/**,docs/security/threat-model.md,docs/security/README.md,scripts/**,workflows/**,shared/**,.github/workflows/**,.github/pull_request_template.md,docs/contributing/security-review.md'
---

# Threat-Model Maintenance

Maintain component threat models and the repository aggregate as one reference system. Use the canonical registry to determine identity, scope, authority, profiles, capabilities, and review metadata.

## Authority

* Treat [scripts/security/threat-model-components.json](../../scripts/security/threat-model-components.json) as the identity and classification authority. It does not own threat meaning.
* Treat a registered component `SECURITY.md` file as authoritative for component-local flows, threats, controls, evidence, gaps, assets, adversaries, and residual risk.
* Treat [docs/security/threat-model.md](../../docs/security/threat-model.md) as authoritative for repository and CI/CD concerns, deployment profiles, cross-component relationships, planned-only entries, migration lineage, unique risk rollup, assurance, and remediation.
* Do not repurpose or alter the root [SECURITY.md](../../SECURITY.md) vulnerability-reporting policy.
* Keep one semantic owner for each threat, control, evidence item, and gap. Reference stable IDs across models instead of copying tables.

## Registered Boundaries

Apply the split and merge rule only when independent deployment, identity, control ownership, or review ownership creates a materially distinct boundary. Preserve stable IDs and redirects when a boundary changes; never reuse an ID for a different semantic owner.

| ID      | Component boundary                                      | Local model                                                          |
|---------|---------------------------------------------------------|----------------------------------------------------------------------|
| `TM-01` | Repository, CI/CD, release, and shared security tooling | [docs/security/threat-model.md](../../docs/security/threat-model.md) |
| `TM-02` | Cloud and local platform orchestration                  | `infrastructure/SECURITY.md`                                         |
| `TM-03` | Edge data capture and transfer pipeline                 | `data-pipeline/SECURITY.md`                                          |
| `TM-04` | Data management and Dataviewer                          | `data-management/SECURITY.md`                                        |
| `TM-05` | Training and model packaging                            | `training/SECURITY.md`                                               |
| `TM-06` | Evaluation and VLM judging                              | `evaluation/SECURITY.md`                                             |
| `TM-07` | Fleet delivery and robot inference                      | `fleet-deployment/SECURITY.md`                                       |
| `TM-08` | GPU-offload remote inference                            | `gpu-offload/SECURITY.md`                                            |
| `TM-09` | AVOPS synthetic data generation                         | `AVOPS/SECURITY.md`                                                  |
| `TM-10` | Planned synthetic-data framework                        | Aggregate-owned until a runtime exists                               |
| `TM-11` | Planned fleet intelligence                              | Aggregate-owned until a runtime exists                               |

## Frontmatter Contract

Begin each component model with this YAML shape. Use the values and enums from the registry and keep them identical to the component's registry entry.

```yaml
---
component_id: TM-02
model_version: 1
status: active
review_status: draft
review_verdict: pending
last_reviewed_revision: null
assessment_date: null
deployment_profiles: []
capabilities: []
required_review_roles: []
---
```

Keep `draft`, `reviewed-reference`, deployment evidence, and semantic completeness independent.

* `review_status: draft` uses `review_verdict: pending` and keeps revision and assessment date null.
* `review_status: reviewed-reference` requires a full 40- or 64-hex `last_reviewed_revision`, an ISO calendar date, and `review_verdict: PASS` or `INCOMPLETE`.
* `review_verdict: INCOMPLETE` cites every unresolved gap or review-gap ID.
* `reviewed-reference` describes the exact reviewed source revision. It does not mean a deployed environment was verified, a control was effective, or a risk was accepted.

Allowed threat statuses are `open`, `partial`, `mitigated`, `accepted`, `resolved`, and `not-applicable`. Allowed evidence states are `source-observed`, `reference-configured`, `provider-inherited`, `deployment-verified`, `operator-required`, `planned-design`, and `not-assessed`. Threat status and evidence state are separate fields.

## Required Model Structure

Start every component model with one H1 and an opening paragraph. Include these H2 sections in this order:

1. `Scope and Status`
2. `Runtime and Data Flows`
3. `Profiles and Evidence`
4. `Assets and Adversaries`
5. One or more `Trust Bucket Bn` sections
6. `Threat Registry`
7. `Control and Evidence Register`
8. `AI/ML and Physical-Safety Overlay`
9. `Gaps and Residual Risk`
10. `Review and Limitations`

Every trust bucket contains these H3 sections exactly once:

* `Spoofing`
* `Tampering`
* `Repudiation`
* `Information Disclosure`
* `Denial of Service`
* `Elevation of Privilege`

Record a result for every STRIDE category. If a category is not applicable, name the reason and do not omit it. Keep AI/ML and physical-safety consequences as overlays on these six categories, not as a seventh STRIDE category.

## Stable Identifiers

Use these component-local identifiers:

| Object                | Format          | Example        |
|-----------------------|-----------------|----------------|
| Flow                  | `F-Bn-NNN`      | `F-B1-001`     |
| Threat                | `T-Bn-NNN`      | `T-B1-001`     |
| Distinct AI cause     | `T-Bn-AI-NNN`   | `T-B1-AI-001`  |
| Distinct safety cause | `T-Bn-SAF-NNN`  | `T-B1-SAF-001` |
| Control               | `C-Bn-NNN`      | `C-B1-001`     |
| Evidence              | `EV-Bn-NNN`     | `EV-B1-001`    |
| Gap                   | `G-{TOKEN}-{N}` | `G-SPOOFING-1` |

Use aggregate-owned cross-component identifiers only in the aggregate: `F-X-NNN`, `T-X-NNN`, `C-X-NNN`, and `EV-X-NNN`. Aggregate references to component-local objects use the component prefix, for example `TM-02/T-B1-001`, `TM-02/F-B1-001`, `TM-02/C-B1-001`, `TM-02/EV-B1-001`, or `TM-02/G-SPOOFING-1`.

Count a shared cause once. Link an alias or companion AI/safety attribute to its owning threat instead of creating a duplicate count. Every local ID must resolve to its target flow, threat bucket, control, evidence record, or gap.

## Flow, Threat, Control, and Evidence Tables

A flow row contains source, target, trust-boundary crossing, data or asset category, transport, encryption, authentication, authorization, profile or capability, evidence owner and state, and linked threat IDs. Keep those fields separate; do not imply that one setting proves another.

A threat row contains ID, STRIDE category, title or attack scenario, target flow or trust bucket, affected asset, profile and capability, likelihood, impact, derived risk, threat status, evidence state, linked controls and evidence, residual gap, and owner. A threat ID is invalid when it has no resolvable target. A threat with no control or no applicable control includes an explicit rationale.

Rate likelihood and impact as Low, Medium, or High. Derive risk from this matrix:

| Likelihood / Impact | Low           | Medium | High     |
|---------------------|---------------|--------|----------|
| High                | Low           | High   | Critical |
| Medium              | Low           | Medium | High     |
| Low                 | Informational | Low    | Low      |

A control row contains purpose, owner, linked threat IDs, implementation location, linked evidence and its state, residual effect, and linked gaps. An evidence row contains the claim, source or revision location, owner, date, applicable profile, and evidence state. Never copy credentials, tokens, kubeconfigs, tenant or resource identifiers, endpoints, Terraform state, or live deployment values into evidence.

A gap row contains the gap ID, affected threats or controls, missing or disputed evidence, risk consequence, owner, and next evidence or decision. Make missing deployment evidence explicit as `not-assessed` or `operator-required`; do not convert source or reference configuration into `deployment-verified`.

## Profiles and Evidence Semantics

Use the canonical deployment profile IDs from the registry:

* `DP-LOCAL-DIRECT`
* `DP-LOCAL-K3S`
* `DP-CLOUD-MANAGED`
* `DP-EDGE-GITOPS`
* `DP-MULTISITE-ARC`
* `DP-FLEET-INTELLIGENCE-PLANNED`

Use capability IDs independently of profile when behavior crosses the profile boundary: `CAP-AVOPS-A2`, `CAP-VLM-JUDGE`, `CAP-GPU-OFFLOAD`, `CAP-HIL-ACTUATION`, and `CAP-T5-AUTONOMY`.

Evidence states mean:

| State                  | Meaning                                                                                        |
|------------------------|------------------------------------------------------------------------------------------------|
| `source-observed`      | Repository code, configuration, or implementation shows the claim at the referenced revision   |
| `reference-configured` | Checked-in reference deployment configuration expresses the claim; live application is unknown |
| `provider-inherited`   | A named provider service control applies only when its deployment prerequisite is stated       |
| `deployment-verified`  | An environment owner supplied and identified deploy-time evidence for the exact claim          |
| `operator-required`    | Correct operation depends on an owner action not proven in repository evidence                 |
| `planned-design`       | Design intent is recorded without implemented runtime evidence                                 |
| `not-assessed`         | Required evidence was not reviewed or is unavailable                                           |

## Same-Change Updates

When a change affects runtime behavior, identity, a trust boundary, data or control flow, an asset or threat, a control, profile, capability, dependency, evidence, actuation, remote control, AI/ML behavior, or physical-safety behavior:

1. Update the affected component model and registry entry in the same change.
2. Update affected aggregate composite references and cross-component facts in the same change.
3. Preserve the ID and alias history when ownership changes.
4. Name the affected component IDs in the pull request.
5. If no model change is required, state why and link an issue or cite an explicit `not-applicable` or registered exemption reason.

A runtime-only change is not exempt because the model uses broad language. A structural pass does not prove threat completeness, control effectiveness, risk acceptance, semantic correctness, or live posture.

## Review Ownership

Keep required reviewer roles specific to the component and evidence. Obtain role-qualified semantic, security, AI/ML, privacy, supply-chain, platform, environment, and robotics-safety review where applicable. Record disagreement, unavailable expertise, and unsupported deployment claims as gaps rather than resolving them through prose certainty.

Agent-authored analysis remains `draft` until qualified humans review the exact full Git revision. CI validates shape and consistency only; it does not perform risk acceptance, control approval, or live-environment assurance.
