# Pull Request

## Description

<!-- Brief description of changes. Link related issues using Closes #123 -->

Closes #

## Type of Change
<!-- Mark relevant options with [x] -->

- [ ] 🐛 Bug fix (non-breaking change fixing an issue)
- [ ] ✨ New feature (non-breaking change adding functionality)
- [ ] 💥 Breaking change (fix or feature causing existing functionality to change)
- [ ] 📚 Documentation update
- [ ] 🏗️ Infrastructure change (Terraform/IaC)
- [ ] ♻️ Refactoring (no functional changes)

## Component(s) Affected
<!-- Mark all that apply -->

- [ ] `infrastructure/terraform/prerequisites/` - Azure subscription setup
- [ ] `infrastructure/terraform/` - Terraform infrastructure
- [ ] `infrastructure/setup/` - OSMO control plane / Helm
- [ ] `workflows/` - Training and evaluation workflows
- [ ] `training/` - Training pipelines and scripts
- [ ] `data-pipeline/` - Data capture and serialization
- [ ] `data-management/` - Dataset curation and Dataviewer
- [ ] `evaluation/` - Model and policy evaluation
- [ ] `fleet-deployment/` - Fleet image and deployment delivery
- [ ] `gpu-offload/` - Accelerator offload
- [ ] `AVOPS/`, `synthetic-data/`, or `fleet-intelligence/` - Physical AI extensions
- [ ] `docs/` - Documentation

## Threat Model Impact

Select one. For a change that affects an assessed component, update its local model and the aggregate in this pull request.

- [ ] No runtime behavior, identity, trust boundary, data or control flow, model behavior, control, evidence, profile, capability, dependency, actuation, or remote-control behavior changes.
- [ ] Same-change model updates are included for affected TM IDs: `TM-__`
- [ ] Threat-model debt is deferred through issue `#___` with an explicit owner, scope, and target date; the applicable security reviewer has accepted that issue-backed exemption.

If no same-change update is made, explain why the selected exemption is safe: <!-- Replace with rationale or state not applicable. -->

## Testing Performed
<!-- Describe testing. Check applicable items -->

- [ ] Terraform `plan` reviewed (no unexpected changes)
- [ ] Terraform `apply` tested in dev environment
- [ ] Training scripts tested locally with Isaac Sim
- [ ] OSMO workflow submitted successfully
- [ ] Smoke tests passed (`smoke_test_azure.py`)

## Documentation Impact
<!-- Select one -->

- [ ] No documentation changes needed
- [ ] Documentation updated in this PR
- [ ] Documentation issue filed

## Bug Fix Checklist

*Complete this section for bug fix PRs. Skip for other contribution types.*

- [ ] Linked to issue being fixed
- [ ] Regression test included, OR
- [ ] Justification for no regression test:

## Checklist

- [ ] My code follows the [project conventions](copilot-instructions.md)
- [ ] Commit messages follow [conventional commit format](instructions/commit-message.instructions.md)
- [ ] I have performed a self-review
- [ ] Documentation impact assessed above
- [ ] No new linting warnings introduced
