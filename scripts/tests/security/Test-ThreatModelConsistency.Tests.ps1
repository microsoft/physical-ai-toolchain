#Requires -Modules Pester

# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT

BeforeAll {
    . (Join-Path $PSScriptRoot '../../security/Test-ThreatModelConsistency.ps1')

    $script:ValidatorPath = Join-Path $PSScriptRoot '../../security/Test-ThreatModelConsistency.ps1'
    $script:RepositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../..'))

    function New-ThreatModelComponent {
        param(
            [string]$Id,
            [string]$Status,
            [string]$ModelPath,
            [string]$ModelAuthority,
            [string[]]$ScopePaths,
            [string]$ExemptionReason = ''
        )
        return @{
            id = $Id
            name = "Component $Id"
            status = $Status
            scopePaths = @($ScopePaths)
            modelPath = $ModelPath
            modelAuthority = $ModelAuthority
            ownerRoles = @('component owner')
            deploymentProfiles = @('DP-LOCAL-DIRECT')
            capabilities = @()
            requiredReviewRoles = @('component owner', 'security reviewer')
            reviewStatus = 'draft'
            reviewVerdict = 'pending'
            lastReviewedRevision = $null
            assessmentDate = $null
            redirects = @()
            issueNumber = $null
            exemptionReason = if ($ExemptionReason) { $ExemptionReason } else { $null }
        }
    }

    function Write-ThreatModelLocalModel {
        param(
            [string]$Root,
            [hashtable]$Component
        )
        $lines = @(
            '---',
            "component_id: $($Component.id)",
            'model_version: 1',
            "status: $($Component.status)",
            'review_status: draft',
            'review_verdict: pending',
            'last_reviewed_revision: null',
            'assessment_date: null',
            'deployment_profiles:',
            '  - DP-LOCAL-DIRECT',
            'capabilities: []',
            'required_review_roles:',
            '  - component owner',
            '  - security reviewer',
            '---', '',
            "# $($Component.id) Model", '',
            'Draft reference model.', '',
            '## Scope and Status', '',
            '| Field | Value |', '|-------|-------|', '| Component | test |', '',
            '## Runtime and Data Flows', '',
            '| Flow | Source | Target | Trust boundary crossing | Data or asset category | Transport | Encryption | Authentication | Authorization | Profile or capability | Evidence owner and state | Linked threats |',
            '|------|--------|--------|-------------------------|------------------------|-----------|------------|----------------|---------------|------------------------|-------------------------|----------------|',
            '| `F-B1-001` | Client | Server | Test boundary | Asset | TCP | TLS | Token | Role | `DP-LOCAL-DIRECT` | Owner; `source-observed` | `T-B1-001` |', '',
            '## Profiles and Evidence', '', 'Reference evidence only.', '',
            '## Assets and Adversaries', '',
            '| Asset | Protection objective | Adversary |', '|-------|----------------------|-----------|', '| Asset | Integrity | Actor |', '',
            '## Trust Bucket B1: Test', '',
            '### Spoofing', '', 'Scenario.', '',
            '### Tampering', '', 'Scenario.', '',
            '### Repudiation', '', 'Scenario.', '',
            '### Information Disclosure', '', 'Scenario.', '',
            '### Denial of Service', '', 'Scenario.', '',
            '### Elevation of Privilege', '', 'Scenario.', '',
            '## Threat Registry', '',
            '| Threat ID | STRIDE category | Title and attack scenario | Target flow or bucket | Affected asset, profile, and capability | Likelihood | Impact | Derived risk | Threat status | Evidence state | Linked controls and evidence | Residual gap | Owner |',
            '|-----------|-----------------|--------------------------|-----------------------|------------------------------------------|------------|--------|--------------|---------------|---------------|------------------------------|--------------|-------|',
            '| `T-B1-001` | Spoofing | Actor changes state | `F-B1-001` | Asset; `DP-LOCAL-DIRECT` | Medium | Medium | Medium | `partial` | `source-observed` | `C-B1-001`, `EV-B1-001` | `G-TEST-1` | Owner |', '',
            '## Control and Evidence Register', '',
            '| Control ID | Purpose | Owner | Linked threats | Implementation location | Evidence IDs and state | Residual effect | Linked gaps |',
            '|------------|---------|-------|----------------|-------------------------|------------------------|-----------------|-------------|',
            '| `C-B1-001` | Limit access | Owner | `T-B1-001` | Checked-in source | `EV-B1-001`; `source-observed` | Residual | `G-TEST-1` |', '',
            '| Evidence ID | Claim | Source, revision, or location | Owner | Date | Applicable profile | State |',
            '|-------------|-------|-------------------------------|-------|------|--------------------|-------|',
            '| `EV-B1-001` | Control exists | Source at current revision | Owner | 2026-12-09 | `DP-LOCAL-DIRECT` | `source-observed` |', '',
            '## AI/ML and Physical-Safety Overlay', '', 'Not applicable to this minimal fixture.', '',
            '## Gaps and Residual Risk', '',
            '| Gap ID | Affected threats or controls | Missing or disputed evidence | Residual consequence | Owner | Next evidence or decision |',
            '|--------|-------------------------------|------------------------------|----------------------|-------|---------------------------|',
            '| `G-TEST-1` | `T-B1-001`, `C-B1-001` | Live evidence | Residual | Owner | Evidence |', '',
            '## Review and Limitations', '', 'Draft only. Structural pass is not approval.'
        )
        $file = Join-Path $Root ($Component.modelPath.Replace('/', [IO.Path]::DirectorySeparatorChar))
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $file) | Out-Null
        Set-Content -LiteralPath $file -Value ($lines -join "`n") -Encoding utf8NoBOM
    }

    function Write-ThreatModelAggregate {
        param([string]$Root)

        $lines = @(
            '# Fixture Aggregate', '', 'Draft aggregate for validator fixtures.', '',
            '## Executive Summary', '', 'Summary.', '',
            '## Authority and Assessment Inventory', '',
            'TM-01 through TM-11 are registered. `TM-01/T-B1-001` is aggregate-owned.', '',
            '## Deployment Profiles and Capability Axes', '', 'Profiles are canonical.', '',
            '## System Description and Trust Context', '', 'System.', '',
            '## Cross-Component Data and Control Flows', '',
            '| Flow | Source | Target | Trust boundary crossing | Data or asset category | Transport | Encryption | Authentication | Authorization | Profile or capability | Evidence owner and state | Linked threats |',
            '|------|--------|--------|-------------------------|------------------------|-----------|------------|----------------|---------------|------------------------|-------------------------|----------------|',
            '| `F-X-001` | TM-02 | TM-03 | Cross | Asset | TCP | TLS | Token | Role | `DP-CLOUD-MANAGED` | Owner; `source-observed` | `T-B1-001`, `T-X-001` |', '',
            '## Trust Bucket B1: Repository and CI', '',
            '### Spoofing', '', 'Scenario.', '',
            '### Tampering', '', 'Scenario.', '',
            '### Repudiation', '', 'Scenario.', '',
            '### Information Disclosure', '', 'Scenario.', '',
            '### Denial of Service', '', 'Scenario.', '',
            '### Elevation of Privilege', '', 'Scenario.', '',
            '## Aggregate Threat Registry', '',
            '| Threat ID | STRIDE category | Title and attack scenario | Target flow or bucket | Affected asset, profile, and capability | Likelihood | Impact | Derived risk | Threat status | Evidence state | Linked controls and evidence | Residual gap | Owner |',
            '|-----------|-----------------|--------------------------|-----------------------|------------------------------------------|------------|--------|--------------|---------------|---------------|------------------------------|--------------|-------|',
            '| `T-B1-001` | Elevation of Privilege | Repository actor changes state | `F-X-001` | Asset; all profiles | Medium | Medium | Medium | `partial` | `source-observed` | `C-B1-001`, `EV-B1-001` | `G-REPO-1` | Owner |',
            '| `T-X-001` | Tampering | Cross-component state changes | `F-X-001` | Asset; all profiles | High | High | Critical | `open` | `not-assessed` | `C-X-001`, `EV-X-001` | `G-X-1` | Owner |', '',
            '## Aggregate Control and Evidence Register', '',
            '| Control ID | Purpose | Owner | Linked threats | Implementation or required location | Evidence IDs and state | Residual effect | Linked gaps |',
            '|------------|---------|-------|----------------|--------------------------------------|------------------------|-----------------|-------------|',
            '| `C-B1-001` | Limit repo authority | Owner | `T-B1-001` | Source | `EV-B1-001`; `source-observed` | Residual | `G-REPO-1` |',
            '| `C-X-001` | Limit cross flow | Owner | `T-X-001` | Component controls | `EV-X-001`; `not-assessed` | Residual | `G-X-1` |', '',
            '| Evidence ID | Claim | Source or location | Owner | Date | Profile | State |',
            '|-------------|-------|--------------------|-------|------|---------|-------|',
            '| `EV-B1-001` | Claim | Source | Owner | 2026-12-09 | All | `source-observed` |',
            '| `EV-X-001` | Claim | Source | Owner | 2026-12-09 | All | `not-assessed` |', '',
            '## Unique Risk Rollup', '', 'Two aggregate threats plus component models.', '',
            '## Aggregate Gaps and Residual Risk', '',
            '| Gap ID | Scope | Affected owner gaps/threats | Residual consequence | Owner | Required next evidence |',
            '|--------|-------|-----------------------------|----------------------|-------|------------------------|',
            '| `G-REPO-1` | Repo | `T-B1-001`, `C-B1-001` | Residual | Owner | Evidence |',
            '| `G-X-1` | Cross | `T-X-001`, `C-X-001` | Residual | Owner | Evidence |', '',
            '## Historical Migration Ledger', '',
            '| Legacy ID | Legacy title | New owner and reference | Disposition | Reassessment evidence and rationale | Legacy status carried forward? |',
            '|-----------|--------------|-------------------------|-------------|-------------------------------------|-------------------------------|'
        )
        $legacyIds = @('S-1','S-2','T-1','T-2','T-3','R-1','I-1','I-2','I-3','I-4','I-5','D-1','D-2','D-3','D-4','E-1','E-2','E-3','E-4')
        $index = 1
        foreach ($legacyId in $legacyIds) {
            $reference = if ($legacyId -eq 'E-4') { '`TM-01/T-B1-001`' } else { 'TM-02' }
            $lines += "| ``$legacyId`` | Legacy $index | $reference | ``not-reassessed`` | Current owner and source are retained for later review. | No |"
            $index++
        }
        $lines += @(
            '',
            '## Planned Design: TM-10 and TM-11', '',
            'TM-10 and TM-11 remain `planned-design` and aggregate-owned.', '',
            '## Accepted and Transferred Risks', '', 'None.', '',
            '## Assurance and Review State', '', 'Draft only.', '',
            '## Remediation Roadmap', '', 'Prioritized follow-up.', '',
            '## Metrics', '', 'Coverage measured structurally.'
        )
        $file = Join-Path $Root 'docs/security/threat-model.md'
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $file) | Out-Null
        Set-Content -LiteralPath $file -Value ($lines -join "`n") -Encoding utf8NoBOM
    }

    function New-ThreatModelFixture {
        param([string]$Name = ('fixture-' + [guid]::NewGuid().ToString('N')))

        $root = Join-Path $TestDrive $Name
        New-Item -ItemType Directory -Force -Path $root | Out-Null
        $components = @(
            (New-ThreatModelComponent -Id 'TM-01' -Status 'aggregate' -ModelPath 'docs/security/threat-model.md' -ModelAuthority 'aggregate' -ScopePaths @('.github/', 'scripts/', 'shared/', 'workflows/', 'docs/security/')),
            (New-ThreatModelComponent -Id 'TM-02' -Status 'active' -ModelPath 'infrastructure/SECURITY.md' -ModelAuthority 'component' -ScopePaths @('infrastructure/')),
            (New-ThreatModelComponent -Id 'TM-03' -Status 'active' -ModelPath 'data-pipeline/SECURITY.md' -ModelAuthority 'component' -ScopePaths @('data-pipeline/')),
            (New-ThreatModelComponent -Id 'TM-04' -Status 'active' -ModelPath 'data-management/SECURITY.md' -ModelAuthority 'component' -ScopePaths @('data-management/')),
            (New-ThreatModelComponent -Id 'TM-05' -Status 'active' -ModelPath 'training/SECURITY.md' -ModelAuthority 'component' -ScopePaths @('training/')),
            (New-ThreatModelComponent -Id 'TM-06' -Status 'active' -ModelPath 'evaluation/SECURITY.md' -ModelAuthority 'component' -ScopePaths @('evaluation/')),
            (New-ThreatModelComponent -Id 'TM-07' -Status 'partial' -ModelPath 'fleet-deployment/SECURITY.md' -ModelAuthority 'component' -ScopePaths @('fleet-deployment/') -ExemptionReason 'Partial implementation'),
            (New-ThreatModelComponent -Id 'TM-08' -Status 'active' -ModelPath 'gpu-offload/SECURITY.md' -ModelAuthority 'component' -ScopePaths @('gpu-offload/')),
            (New-ThreatModelComponent -Id 'TM-09' -Status 'active' -ModelPath 'AVOPS/SECURITY.md' -ModelAuthority 'component' -ScopePaths @('AVOPS/')),
            (New-ThreatModelComponent -Id 'TM-10' -Status 'planned' -ModelPath 'docs/security/threat-model.md' -ModelAuthority 'aggregate' -ScopePaths @('synthetic-data/') -ExemptionReason 'No runtime'),
            (New-ThreatModelComponent -Id 'TM-11' -Status 'planned' -ModelPath 'docs/security/threat-model.md' -ModelAuthority 'aggregate' -ScopePaths @('fleet-intelligence/') -ExemptionReason 'No runtime')
        )
        $registry = @{
            schemaVersion = 1
            deploymentProfiles = @('DP-LOCAL-DIRECT', 'DP-LOCAL-K3S', 'DP-CLOUD-MANAGED', 'DP-EDGE-GITOPS', 'DP-MULTISITE-ARC', 'DP-FLEET-INTELLIGENCE-PLANNED')
            capabilities = @('CAP-AVOPS-A2', 'CAP-VLM-JUDGE', 'CAP-GPU-OFFLOAD', 'CAP-HIL-ACTUATION', 'CAP-T5-AUTONOMY')
            threatStatuses = @('open', 'partial', 'mitigated', 'accepted', 'resolved', 'not-applicable')
            evidenceStates = @('source-observed', 'reference-configured', 'provider-inherited', 'deployment-verified', 'operator-required', 'planned-design', 'not-assessed')
            components = $components
        }
        $registryFile = Join-Path $root 'scripts/security/threat-model-components.json'
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $registryFile) | Out-Null
        $registry | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $registryFile -Encoding utf8NoBOM
        foreach ($component in $components) {
            if ($component.modelAuthority -eq 'component') {
                Write-ThreatModelLocalModel -Root $root -Component $component
            }
        }
        Write-ThreatModelAggregate -Root $root
        return $root
    }

    function Update-ThreatModelFixtureRegistry {
        param(
            [string]$Root,
            [scriptblock]$Mutation
        )
        $file = Join-Path $Root 'scripts/security/threat-model-components.json'
        $registry = Get-Content -LiteralPath $file -Raw | ConvertFrom-Json -AsHashtable
        & $Mutation $registry
        $registry | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $file -Encoding utf8NoBOM
    }

    function Update-ThreatModelFixtureText {
        param(
            [string]$Path,
            [scriptblock]$Mutation
        )
        $content = Get-Content -LiteralPath $Path -Raw
        $updated = & $Mutation $content
        Set-Content -LiteralPath $Path -Value $updated -Encoding utf8NoBOM
    }
}

Describe 'Test-ThreatModelConsistency fixtures' -Tag 'Unit' {
    It 'accepts a valid minimal full contract' {
        $root = New-ThreatModelFixture
        @(Test-ThreatModelConsistency -Root $root) | Should -BeNullOrEmpty
    }

    It 'parses supported YAML scalars and exact ordered arrays' {
        @(ConvertFrom-ThreatModelYamlScalar -Value '[]').Count | Should -Be 0
        ConvertFrom-ThreatModelYamlScalar -Value 'true' | Should -BeTrue
        ConvertFrom-ThreatModelYamlScalar -Value 'false' | Should -BeFalse
        ConvertFrom-ThreatModelYamlScalar -Value '"quoted"' | Should -BeExactly 'quoted'

        $values = @(ConvertFrom-ThreatModelYamlScalar -Value '[true, false, 7, "quoted"]')
        $values.Count | Should -Be 4
        $values[0] | Should -BeTrue
        $values[1] | Should -BeFalse
        $values[2] | Should -Be 7
        $values[3] | Should -BeExactly 'quoted'

        Test-ThreatModelArrayExact -Value @('first', 'second') -Expected @('first', 'second') | Should -BeTrue
        Test-ThreatModelArrayExact -Value @('first') -Expected @('first', 'second') | Should -BeFalse
        Test-ThreatModelArrayExact -Value @('second', 'first') -Expected @('first', 'second') | Should -BeFalse
        Test-ThreatModelArrayExact -Value 'first' -Expected @('first') | Should -BeFalse
    }
    It 'rejects unsafe and missing repository paths' {
        $root = New-ThreatModelFixture

        { Get-ThreatModelRepositoryPath -Root $root -RelativePath '   ' } |
            Should -Throw -ExceptionType ([System.IO.InvalidDataException])
        { Get-ThreatModelRepositoryPath -Root $root -RelativePath '../outside.md' } |
            Should -Throw -ExceptionType ([System.IO.InvalidDataException])
        { Get-ThreatModelRepositoryPath -Root $root -RelativePath 'missing/path.md' } |
            Should -Throw -ExceptionType ([System.IO.FileNotFoundException])
    }
    It 'accepts CRLF-authored models and the aggregate' {
        $root = New-ThreatModelFixture
        Get-ChildItem -LiteralPath $root -Recurse -File -Filter '*.md' | ForEach-Object {
            $content = Get-Content -LiteralPath $_.FullName -Raw
            Set-Content -LiteralPath $_.FullName -Value ($content -replace "\r?\n", "`r`n") -Encoding utf8NoBOM
        }

        @(Test-ThreatModelConsistency -Root $root) | Should -BeNullOrEmpty
    }

    It 'resolves Docusaurus pathname links to repository files' {
        $root = New-ThreatModelFixture
        $aggregate = Join-Path $root 'docs/security/threat-model.md'
        Update-ThreatModelFixtureText -Path $aggregate -Mutation {
            param($content)
            return $content + "`n[Infrastructure model](pathname://../../infrastructure/SECURITY.md)`n"
        }

        @(Test-ThreatModelConsistency -Root $root) | Should -BeNullOrEmpty
    }

    It 'rejects missing Docusaurus pathname link targets' {
        $root = New-ThreatModelFixture
        $aggregate = Join-Path $root 'docs/security/threat-model.md'
        Update-ThreatModelFixtureText -Path $aggregate -Mutation {
            param($content)
            return $content + "`n[Missing model](pathname://../../missing/SECURITY.md)`n"
        }

        $rules = @((Test-ThreatModelConsistency -Root $root) | ForEach-Object Rule)
        $rules | Should -Contain 'markdown.link-target'
    }

    It 'rejects duplicate and unknown component IDs' {
        $root = New-ThreatModelFixture
        Update-ThreatModelFixtureRegistry -Root $root -Mutation {
            param($registry)
            $registry.components += ($registry.components[1] | ConvertTo-Json -Depth 12 | ConvertFrom-Json -AsHashtable)
            $registry.components[2].id = 'TM-99'
        }
        $rules = @((Test-ThreatModelConsistency -Root $root) | ForEach-Object Rule)
        $rules | Should -Contain 'registry.component-duplicate'
        $rules | Should -Contain 'registry.component-unknown'
    }

    It 'rejects a missing or mismatched model path and missing required component' {
        $root = New-ThreatModelFixture
        Update-ThreatModelFixtureRegistry -Root $root -Mutation {
            param($registry)
            $registry.components = @($registry.components | Where-Object id -ne 'TM-03')
            $registry.components[1].modelPath = 'data-pipeline/SECURITY.md'
        }
        $rules = @((Test-ThreatModelConsistency -Root $root) | ForEach-Object Rule)
        $rules | Should -Contain 'registry.component-missing'
        $rules | Should -Contain 'registry.component-model-contract'
    }

    It 'rejects duplicate flow, threat, control, and evidence IDs' {
        $root = New-ThreatModelFixture
        $model = Join-Path $root 'infrastructure/SECURITY.md'
        Update-ThreatModelFixtureText -Path $model -Mutation {
            param($content)
            foreach ($id in @('F-B1-001', 'T-B1-001', 'C-B1-001', 'EV-B1-001')) {
                $prefix = '| `' + $id + '` |'
                $line = @($content -split "`n" | Where-Object { $_.StartsWith($prefix) })[0]
                if ([string]::IsNullOrWhiteSpace($line)) {
                    throw "Fixture row not found for $id"
                }
                $content += "`n$line"
            }
            return $content
        }
        $violations = @(Test-ThreatModelConsistency -Root $root)
        @($violations | Where-Object Rule -eq 'id.duplicate').Count | Should -BeGreaterOrEqual 4
    }

    It 'rejects invalid enum, risk derivation, and draft review state' {
        $root = New-ThreatModelFixture
        Update-ThreatModelFixtureRegistry -Root $root -Mutation {
            param($registry)
            $registry.components[1].status = 'unknown-status'
            $registry.components[1].reviewVerdict = 'PASS'
        }
        $model = Join-Path $root 'infrastructure/SECURITY.md'
        Update-ThreatModelFixtureText -Path $model -Mutation {
            param($content)
            return $content.Replace('| Medium | Medium | Medium | `partial` |', '| Medium | Medium | High | `partial` |')
        }
        $rules = @((Test-ThreatModelConsistency -Root $root) | ForEach-Object Rule)
        $rules | Should -Contain 'registry.component-status-contract'
        $rules | Should -Contain 'registry.status'
        $rules | Should -Contain 'registry.review-draft'
        $rules | Should -Contain 'risk.derivation'
    }

    It 'rejects orphan target, control, and evidence links' {
        $root = New-ThreatModelFixture
        $model = Join-Path $root 'infrastructure/SECURITY.md'
        Update-ThreatModelFixtureText -Path $model -Mutation {
            param($content)
            $content = $content.Replace('| `F-B1-001` | Asset; `DP-LOCAL-DIRECT`', '| `F-B1-999` | Asset; `DP-LOCAL-DIRECT`')
            $content = $content.Replace('`C-B1-001`, `EV-B1-001` | `G-TEST-1`', '`C-B1-999`, `EV-B1-999` | `G-TEST-1`')
            return $content
        }
        $rules = @((Test-ThreatModelConsistency -Root $root) | ForEach-Object Rule)
        $rules | Should -Contain 'reference.threat-flow'
        $rules | Should -Contain 'reference.threat-control'
        $rules | Should -Contain 'reference.threat-evidence'
    }

    It 'rejects invalid reviewed-reference metadata' {
        $root = New-ThreatModelFixture
        Update-ThreatModelFixtureRegistry -Root $root -Mutation {
            param($registry)
            $registry.components[1].reviewStatus = 'reviewed-reference'
            $registry.components[1].reviewVerdict = 'INCOMPLETE'
            $registry.components[1].lastReviewedRevision = 'abc1234'
            $registry.components[1].assessmentDate = '2026-02-31'
        }
        $rules = @((Test-ThreatModelConsistency -Root $root) | ForEach-Object Rule)
        $rules | Should -Contain 'registry.review-revision'
        $rules | Should -Contain 'registry.review-date'
    }

    It 'rejects a missing STRIDE heading and missing no-control rationale' {
        $root = New-ThreatModelFixture
        $model = Join-Path $root 'infrastructure/SECURITY.md'
        Update-ThreatModelFixtureText -Path $model -Mutation {
            param($content)
            $content = $content.Replace("### Tampering`n`nScenario.`n`n", '')
            $content = $content.Replace('`C-B1-001`, `EV-B1-001` | `G-TEST-1`', 'No applicable control | `G-TEST-1`')
            return $content
        }
        $rules = @((Test-ThreatModelConsistency -Root $root) | ForEach-Object Rule)
        $rules | Should -Contain 'model.stride-heading'
        $rules | Should -Contain 'threat.control-rationale'
    }

    It 'rejects unresolved composite and duplicate aggregate ownership' {
        $root = New-ThreatModelFixture
        $aggregate = Join-Path $root 'docs/security/threat-model.md'
        Update-ThreatModelFixtureText -Path $aggregate -Mutation {
            param($content)
            $row = '| `T-B2-001` | Spoofing | Copied component threat | `F-X-001` | Asset; all | Medium | Medium | Medium | `partial` | `source-observed` | `C-B1-001`, `EV-B1-001` | `G-REPO-1` | Owner |'
            return "TM-02/T-B1-999`n$content`n$row"
        }
        $rules = @((Test-ThreatModelConsistency -Root $root) | ForEach-Object Rule)
        $rules | Should -Contain 'aggregate.composite-reference'
        $rules | Should -Contain 'aggregate.duplicate-local-ownership'
    }

    It 'rejects incomplete and duplicate legacy migration coverage' {
        $root = New-ThreatModelFixture
        $aggregate = Join-Path $root 'docs/security/threat-model.md'
        Update-ThreatModelFixtureText -Path $aggregate -Mutation {
            param($content)
            $all = @($content -split "`n")
            $s1 = @($all | Where-Object { $_.StartsWith('| `S-1` |') })[0]
            if ([string]::IsNullOrWhiteSpace($s1)) {
                throw 'Legacy S-1 fixture row not found'
            }
            $updated = @($all | Where-Object { -not $_.StartsWith('| `T-3` |') })
            $updated += $s1
            return $updated -join "`n"
        }
        $rules = @((Test-ThreatModelConsistency -Root $root) | ForEach-Object Rule)
        $rules | Should -Contain 'migration.duplicate'
        $rules | Should -Contain 'migration.missing'
        $rules | Should -Contain 'migration.count'
    }

    It 'returns exit code 2 for malformed input' {
        $root = New-ThreatModelFixture
        Set-Content -LiteralPath (Join-Path $root 'scripts/security/threat-model-components.json') -Value '{invalid' -Encoding utf8NoBOM
        $pwsh = (Get-Process -Id $PID).Path
        & $pwsh -NoProfile -File $script:ValidatorPath -RepositoryRoot $root -FailOnViolation *> $null
        $LASTEXITCODE | Should -Be 2
    }
}

Describe 'Repository threat-model contract integration' -Tag 'Unit' {
    It 'passes the real repository contract' {
        @(Test-ThreatModelConsistency -Root $script:RepositoryRoot) | Should -BeNullOrEmpty
    }
}
