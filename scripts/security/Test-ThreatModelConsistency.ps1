#!/usr/bin/env pwsh
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#Requires -Version 7.0

<#
.SYNOPSIS
    Validates the registry-backed component and aggregate threat-model contract.

.DESCRIPTION
    Checks identity, metadata, model shape, STRIDE coverage, IDs, references,
    risk derivation, relative links, planned ownership, and historical migration
    coverage. PASS means structural consistency only; it does not establish
    threat completeness, control effectiveness, risk acceptance, deployment
    posture, AI/ML fitness, or physical safety.

.PARAMETER RepositoryRoot
    Repository root containing the registry and threat models. Defaults to the
    repository that contains this script.

.PARAMETER FailOnViolation
    Return exit code 1 when contract violations are found. Input and parse
    failures always return exit code 2.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [string]$RepositoryRoot = '',

    [Parameter(Mandatory = $false)]
    [switch]$FailOnViolation
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$script:ThreatModelCanonicalProfiles = @(
    'DP-LOCAL-DIRECT',
    'DP-LOCAL-K3S',
    'DP-CLOUD-MANAGED',
    'DP-EDGE-GITOPS',
    'DP-MULTISITE-ARC',
    'DP-FLEET-INTELLIGENCE-PLANNED'
)
$script:ThreatModelCanonicalCapabilities = @(
    'CAP-AVOPS-A2',
    'CAP-VLM-JUDGE',
    'CAP-GPU-OFFLOAD',
    'CAP-HIL-ACTUATION',
    'CAP-T5-AUTONOMY'
)
$script:ThreatModelThreatStatuses = @('open', 'partial', 'mitigated', 'accepted', 'resolved', 'not-applicable')
$script:ThreatModelEvidenceStates = @(
    'source-observed',
    'reference-configured',
    'provider-inherited',
    'deployment-verified',
    'operator-required',
    'planned-design',
    'not-assessed'
)
$script:ThreatModelComponentStatuses = @('aggregate', 'active', 'partial', 'planned', 'exempt', 'pending')
$script:ThreatModelReviewStatuses = @('draft', 'reviewed-reference')
$script:ThreatModelReviewVerdicts = @('pending', 'PASS', 'INCOMPLETE')
$script:ThreatModelRequiredSections = @(
    'Scope and Status',
    'Runtime and Data Flows',
    'Profiles and Evidence',
    'Assets and Adversaries',
    'Threat Registry',
    'Control and Evidence Register',
    'AI/ML and Physical-Safety Overlay',
    'Gaps and Residual Risk',
    'Review and Limitations'
)
$script:ThreatModelStrideCategories = @(
    'Spoofing',
    'Tampering',
    'Repudiation',
    'Information Disclosure',
    'Denial of Service',
    'Elevation of Privilege'
)
$script:ThreatModelRiskMatrix = @{
    'High|Low'    = 'Low'
    'High|Medium' = 'High'
    'High|High'   = 'Critical'
    'Medium|Low'  = 'Low'
    'Medium|Medium' = 'Medium'
    'Medium|High' = 'High'
    'Low|Low'     = 'Informational'
    'Low|Medium'  = 'Low'
    'Low|High'    = 'Low'
}
$script:ThreatModelLegacyIds = @(
    'S-1', 'S-2', 'T-1', 'T-2', 'T-3', 'R-1', 'I-1', 'I-2', 'I-3', 'I-4', 'I-5',
    'D-1', 'D-2', 'D-3', 'D-4', 'E-1', 'E-2', 'E-3', 'E-4'
)

function Add-ThreatModelViolation {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [System.Collections.IList]$Violations,

        [Parameter(Mandatory = $true)]
        [string]$Root,

        [Parameter(Mandatory = $true)]
        [string]$File,

        [Parameter(Mandatory = $true)]
        [string]$Rule,

        [Parameter(Mandatory = $true)]
        [string]$Message
    )

    $displayFile = $File
    if ([System.IO.Path]::IsPathRooted($File)) {
        $displayFile = [System.IO.Path]::GetRelativePath($Root, $File)
    }
    $displayFile = $displayFile.Replace('\', '/')
    [void]$Violations.Add([pscustomobject]@{
        File    = $displayFile
        Rule    = $Rule
        Message = $Message
    })
}

function Get-ThreatModelRepositoryPath {
    [CmdletBinding()]
    [OutputType([string])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Root,

        [Parameter(Mandatory = $true)]
        [string]$RelativePath,

        [Parameter(Mandatory = $false)]
        [switch]$AllowMissing
    )

    if ([string]::IsNullOrWhiteSpace($RelativePath)) {
        throw [System.IO.InvalidDataException]::new('A repository-relative path is required.')
    }
    if ([System.IO.Path]::IsPathRooted($RelativePath) -or $RelativePath -match '(^|[\\/])\.\.([\\/]|$)') {
        throw [System.IO.InvalidDataException]::new("Path escapes or is not relative to the repository: $RelativePath")
    }
    $combined = Join-Path $Root ($RelativePath.Replace('/', [System.IO.Path]::DirectorySeparatorChar))
    $fullPath = [System.IO.Path]::GetFullPath($combined)
    $fullRoot = [System.IO.Path]::GetFullPath($Root).TrimEnd([System.IO.Path]::DirectorySeparatorChar)
    $prefix = $fullRoot + [System.IO.Path]::DirectorySeparatorChar
    if (-not $fullPath.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw [System.IO.InvalidDataException]::new("Path escapes the repository root: $RelativePath")
    }
    if (-not $AllowMissing -and -not (Test-Path -LiteralPath $fullPath)) {
        throw [System.IO.FileNotFoundException]::new("Required repository path does not exist: $RelativePath", $fullPath)
    }
    return $fullPath
}

function Get-ThreatModelFrontmatter {
    [CmdletBinding()]
    [OutputType([hashtable])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$FilePath
    )

    $lines = (Get-Content -LiteralPath $FilePath -Raw -ErrorAction Stop) -split "\r?\n"
    if ($lines.Count -lt 3 -or $lines[0].Trim() -ne '---') {
        throw [System.IO.InvalidDataException]::new("Missing YAML frontmatter in $FilePath")
    }
    $end = -1
    for ($index = 1; $index -lt $lines.Count; $index++) {
        if ($lines[$index].Trim() -eq '---') {
            $end = $index
            break
        }
    }
    if ($end -lt 1) {
        throw [System.IO.InvalidDataException]::new("Unclosed YAML frontmatter in $FilePath")
    }

    $result = @{}
    for ($index = 1; $index -lt $end; $index++) {
        $line = $lines[$index]
        if ([string]::IsNullOrWhiteSpace($line)) {
            continue
        }
        if ($line -notmatch '^([a-z_]+):\s*(.*)$') {
            throw [System.IO.InvalidDataException]::new("Unsupported frontmatter line in ${FilePath}: $line")
        }
        $key = $Matches[1]
        $raw = $Matches[2].Trim()
        if ($raw -eq '') {
            $items = @()
            while ($index + 1 -lt $end -and $lines[$index + 1] -match '^\s+-\s+(.+)$') {
                $index++
                $items += (ConvertFrom-ThreatModelYamlScalar $Matches[1])
            }
            $result[$key] = @($items)
        }
        elseif ($raw -eq '[]') {
            $result[$key] = [object[]]@()
        }
        else {
            $result[$key] = ConvertFrom-ThreatModelYamlScalar $raw
        }
    }
    return $result
}

function ConvertFrom-ThreatModelYamlScalar {
    [CmdletBinding()]
    [OutputType([object])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Value
    )

    $trimmed = $Value.Trim()
    if ($trimmed -eq 'null') {
        return $null
    }
    if ($trimmed -eq 'true') {
        return $true
    }
    if ($trimmed -eq 'false') {
        return $false
    }
    if ($trimmed -match '^\[(.*)\]$') {
        $inner = $Matches[1].Trim()
        if ([string]::IsNullOrWhiteSpace($inner)) {
            return @()
        }
        $items = @($inner -split ',' | ForEach-Object { ConvertFrom-ThreatModelYamlScalar $_ })
        return $items
    }
    if ($trimmed -match '^"(.*)"$' -or $trimmed -match "^'(.*)'$") {
        return $Matches[1]
    }
    if ($trimmed -match '^\d+$') {
        return [int]$trimmed
    }
    return $trimmed
}

function Test-ThreatModelArrayExact {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [object]$Value,

        [Parameter(Mandatory = $true)]
        [string[]]$Expected
    )

    if ($Value -isnot [System.Collections.IEnumerable] -or $Value -is [string]) {
        return $false
    }
    $actual = @($Value | ForEach-Object { [string]$_ })
    if ($actual.Count -ne $Expected.Count) {
        return $false
    }
    for ($index = 0; $index -lt $Expected.Count; $index++) {
        if ($actual[$index] -cne $Expected[$index]) {
            return $false
        }
    }
    return $true
}

function Test-ThreatModelNullableValue {
    [CmdletBinding()]
    [OutputType([bool])]
    param(
        [Parameter(Mandatory = $true)]
        [AllowNull()]
        [object]$Value,

        [Parameter(Mandatory = $true)]
        [ValidateSet('string', 'integer')]
        [string]$Kind
    )

    if ($null -eq $Value) {
        return $true
    }
    if ($Kind -eq 'string') {
        return $Value -is [string]
    }
    return $Value -is [int] -or $Value -is [long]
}

function Get-ThreatModelRegistry {
    [CmdletBinding()]
    [OutputType([hashtable])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Root,

        [Parameter(Mandatory = $true)]
        [System.Collections.IList]$Violations
    )

    $registryPath = Get-ThreatModelRepositoryPath -Root $Root -RelativePath 'scripts/security/threat-model-components.json'
    try {
        $registry = Get-Content -LiteralPath $registryPath -Raw -ErrorAction Stop | ConvertFrom-Json -AsHashtable -ErrorAction Stop
    }
    catch {
        throw [System.IO.InvalidDataException]::new("Cannot parse scripts/security/threat-model-components.json: $($_.Exception.Message)")
    }
    if ($registry -isnot [hashtable]) {
        throw [System.IO.InvalidDataException]::new('Threat-model registry root must be a JSON object.')
    }

    $required = @(
        'schemaVersion', 'deploymentProfiles', 'capabilities', 'threatStatuses',
        'evidenceStates', 'components'
    )
    foreach ($field in $required) {
        if (-not $registry.ContainsKey($field)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $registryPath -Rule 'registry.required-field' -Message "Missing required field '$field'."
        }
    }
    if ($registry.ContainsKey('schemaVersion') -and $registry.schemaVersion -ne 1) {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $registryPath -Rule 'registry.schema-version' -Message "schemaVersion must be 1, found '$($registry.schemaVersion)'."
    }
    $setChecks = @(
        @{ Field = 'deploymentProfiles'; Expected = $script:ThreatModelCanonicalProfiles },
        @{ Field = 'capabilities'; Expected = $script:ThreatModelCanonicalCapabilities },
        @{ Field = 'threatStatuses'; Expected = $script:ThreatModelThreatStatuses },
        @{ Field = 'evidenceStates'; Expected = $script:ThreatModelEvidenceStates }
    )
    foreach ($check in $setChecks) {
        if ($registry.ContainsKey($check.Field) -and -not (Test-ThreatModelArrayExact -Value $registry[$check.Field] -Expected $check.Expected)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $registryPath -Rule "registry.$($check.Field)" -Message "$($check.Field) must exactly match the canonical contract."
        }
    }
    if ($registry.ContainsKey('components') -and $registry.components -isnot [System.Collections.IEnumerable]) {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $registryPath -Rule 'registry.components' -Message 'components must be an array.'
    }
    return $registry
}

function Test-ThreatModelRegistryComponents {
    [CmdletBinding()]
    [OutputType([hashtable])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Root,

        [Parameter(Mandatory = $true)]
        [hashtable]$Registry,

        [Parameter(Mandatory = $true)]
        [System.Collections.IList]$Violations
    )

    $registryPath = Get-ThreatModelRepositoryPath -Root $Root -RelativePath 'scripts/security/threat-model-components.json'
    $expectedInventory = @{
        'TM-01' = @{ Status = 'aggregate'; Authority = 'aggregate'; ModelPath = 'docs/security/threat-model.md' }
        'TM-02' = @{ Status = 'active'; Authority = 'component'; ModelPath = 'infrastructure/SECURITY.md' }
        'TM-03' = @{ Status = 'active'; Authority = 'component'; ModelPath = 'data-pipeline/SECURITY.md' }
        'TM-04' = @{ Status = 'active'; Authority = 'component'; ModelPath = 'data-management/SECURITY.md' }
        'TM-05' = @{ Status = 'active'; Authority = 'component'; ModelPath = 'training/SECURITY.md' }
        'TM-06' = @{ Status = 'active'; Authority = 'component'; ModelPath = 'evaluation/SECURITY.md' }
        'TM-07' = @{ Status = 'partial'; Authority = 'component'; ModelPath = 'fleet-deployment/SECURITY.md' }
        'TM-08' = @{ Status = 'active'; Authority = 'component'; ModelPath = 'gpu-offload/SECURITY.md' }
        'TM-09' = @{ Status = 'active'; Authority = 'component'; ModelPath = 'AVOPS/SECURITY.md' }
        'TM-10' = @{ Status = 'planned'; Authority = 'aggregate'; ModelPath = 'docs/security/threat-model.md' }
        'TM-11' = @{ Status = 'planned'; Authority = 'aggregate'; ModelPath = 'docs/security/threat-model.md' }
    }
    $componentsById = @{}
    $modelPaths = @{}
    $redirectOwners = @{}
    $required = @(
        'id', 'name', 'status', 'scopePaths', 'modelPath', 'modelAuthority', 'ownerRoles',
        'deploymentProfiles', 'capabilities', 'requiredReviewRoles', 'reviewStatus',
        'reviewVerdict', 'lastReviewedRevision', 'assessmentDate', 'redirects', 'issueNumber', 'exemptionReason'
    )
    if (-not $Registry.ContainsKey('components')) {
        return $componentsById
    }
    foreach ($component in @($Registry.components)) {
        if ($component -isnot [hashtable]) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $registryPath -Rule 'registry.component-shape' -Message 'Every component must be a JSON object.'
            continue
        }
        $id = if ($component.ContainsKey('id')) { [string]$component.id } else { '<missing-id>' }
        $componentFile = "scripts/security/threat-model-components.json:$id"
        foreach ($field in $required) {
            if (-not $component.ContainsKey($field)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.component-required-field' -Message "Missing required component field '$field'."
            }
        }
        if ($id -notmatch '^TM-\d{2}$') {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.component-id' -Message "Invalid component ID '$id'; expected TM-nn."
            continue
        }
        if ($componentsById.ContainsKey($id)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.component-duplicate' -Message "Duplicate component ID '$id'."
            continue
        }
        $componentsById[$id] = $component
        if (-not $expectedInventory.ContainsKey($id)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.component-unknown' -Message "Unknown component ID '$id'."
        }
        else {
            $expected = $expectedInventory[$id]
            if ($component.status -ne $expected.Status) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.component-status-contract' -Message "Component '$id' must use status '$($expected.Status)'."
            }
            if ($component.modelAuthority -ne $expected.Authority) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.component-authority-contract' -Message "Component '$id' must use modelAuthority '$($expected.Authority)'."
            }
            if ($component.modelPath -ne $expected.ModelPath) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.component-model-contract' -Message "Component '$id' must use modelPath '$($expected.ModelPath)'."
            }
        }
        if (-not $component.scopePaths -or -not ($component.scopePaths -is [System.Collections.IEnumerable])) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.scope-paths' -Message 'scopePaths must be a nonempty array.'
        }
        if ([string]::IsNullOrWhiteSpace([string]$component.modelPath)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.model-path' -Message 'modelPath must be nonempty.'
        }
        else {
            try {
                $modelFullPath = Get-ThreatModelRepositoryPath -Root $Root -RelativePath ([string]$component.modelPath) -AllowMissing
                if (-not (Test-Path -LiteralPath $modelFullPath)) {
                    Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.model-path-missing' -Message "modelPath '$($component.modelPath)' does not exist."
                }
            }
            catch {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.model-path-invalid' -Message $_.Exception.Message
            }
            if ($component.status -in @('active', 'partial') -and $component.modelAuthority -ne 'component') {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.authority' -Message "Active/partial component '$id' must use modelAuthority 'component'."
            }
            if ($component.status -in @('aggregate', 'planned') -and $component.modelAuthority -ne 'aggregate') {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.authority' -Message "Aggregate/planned component '$id' must use modelAuthority 'aggregate'."
            }
            if ($component.status -in @('active', 'partial', 'aggregate') -and $modelPaths.ContainsKey([string]$component.modelPath) -and $component.status -ne 'aggregate') {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.model-path-duplicate' -Message "modelPath '$($component.modelPath)' is already owned by '$($modelPaths[[string]$component.modelPath])'."
            }
            $modelPaths[[string]$component.modelPath] = $id
        }
        if ($component.status -notin $script:ThreatModelComponentStatuses) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.status' -Message "Unknown component status '$($component.status)'."
        }
        if ($component.reviewStatus -notin $script:ThreatModelReviewStatuses) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.review-status' -Message "Unknown reviewStatus '$($component.reviewStatus)'."
        }
        if ($component.reviewVerdict -notin $script:ThreatModelReviewVerdicts) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.review-verdict' -Message "Unknown reviewVerdict '$($component.reviewVerdict)'."
        }
        if ($component.reviewStatus -eq 'draft') {
            if ($component.reviewVerdict -ne 'pending' -or $null -ne $component.lastReviewedRevision -or $null -ne $component.assessmentDate) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.review-draft' -Message 'draft requires reviewVerdict pending and null reviewed revision/date.'
            }
        }
        elseif ($component.reviewStatus -eq 'reviewed-reference') {
            $revision = [string]$component.lastReviewedRevision
            if ($revision -notmatch '^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$') {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.review-revision' -Message 'reviewed-reference requires a full 40- or 64-hex lastReviewedRevision.'
            }
            $dateValue = [string]$component.assessmentDate
            [datetime]$parsedDate = [datetime]::MinValue
            if (-not [datetime]::TryParseExact($dateValue, 'yyyy-MM-dd', $null, [Globalization.DateTimeStyles]::None, [ref]$parsedDate)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.review-date' -Message 'reviewed-reference requires an ISO calendar assessmentDate.'
            }
            if ($component.reviewVerdict -notin @('PASS', 'INCOMPLETE')) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.review-verdict' -Message 'reviewed-reference requires reviewVerdict PASS or INCOMPLETE.'
            }
        }
        foreach ($dimension in @(@{ Name = 'deploymentProfiles'; Allowed = $script:ThreatModelCanonicalProfiles }, @{ Name = 'capabilities'; Allowed = $script:ThreatModelCanonicalCapabilities })) {
            $values = @($component[$dimension.Name])
            foreach ($value in $values) {
                if ([string]$value -notin $dimension.Allowed) {
                    Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule "registry.$($dimension.Name)" -Message "Unknown $($dimension.Name) value '$value'."
                }
            }
        }
        if (-not (Test-ThreatModelNullableValue -Value $component.issueNumber -Kind integer)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.issue-number' -Message 'issueNumber must be null or an integer.'
        }
        if (-not (Test-ThreatModelNullableValue -Value $component.exemptionReason -Kind string)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.exemption-reason' -Message 'exemptionReason must be null or a string.'
        }
        if ($component.status -in @('planned', 'exempt', 'pending') -and [string]::IsNullOrWhiteSpace([string]$component.exemptionReason)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.classification-reason' -Message "Status '$($component.status)' requires a nonempty exemptionReason."
        }
        foreach ($redirect in @($component.redirects)) {
            $redirectId = if ($redirect -is [hashtable] -and $redirect.ContainsKey('id')) { [string]$redirect.id } else { [string]$redirect }
            if ($redirectId -notmatch '^TM-\d{2}$') {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.redirect-id' -Message "Invalid redirect ID '$redirectId'."
            }
            elseif ($redirectOwners.ContainsKey($redirectId)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $componentFile -Rule 'registry.redirect-duplicate' -Message "Redirect '$redirectId' is owned by more than one component."
            }
            else {
                $redirectOwners[$redirectId] = $id
            }
        }
    }
    foreach ($expectedId in @($expectedInventory.Keys | Sort-Object)) {
        if (-not $componentsById.ContainsKey($expectedId)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $registryPath -Rule 'registry.component-missing' -Message "Required component '$expectedId' is missing."
        }
    }
    foreach ($redirectId in @($redirectOwners.Keys)) {
        if ($componentsById.ContainsKey($redirectId)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $registryPath -Rule 'registry.redirect-collision' -Message "Redirect '$redirectId' collides with an active component ID."
        }
    }
    foreach ($id in @('TM-10', 'TM-11')) {
        if ($componentsById.ContainsKey($id)) {
            $component = $componentsById[$id]
            if ($component.status -ne 'planned' -or $component.modelAuthority -ne 'aggregate' -or $component.modelPath -ne 'docs/security/threat-model.md') {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $registryPath -Rule 'registry.planned-ownership' -Message "$id must remain planned and aggregate-owned in docs/security/threat-model.md until runtime exists."
            }
        }
    }
    return $componentsById
}

function Split-ThreatModelMarkdownRow {
    [CmdletBinding()]
    [OutputType([string[]])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Line
    )

    $trimmed = $Line.Trim()
    if ($trimmed.StartsWith('|')) {
        $trimmed = $trimmed.Substring(1)
    }
    if ($trimmed.EndsWith('|')) {
        $trimmed = $trimmed.Substring(0, $trimmed.Length - 1)
    }
    return @($trimmed -split '\|' | ForEach-Object { $_.Trim() })
}

function Get-ThreatModelRowIds {
    [CmdletBinding()]
    [OutputType([string[]])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Text,

        [Parameter(Mandatory = $true)]
        [ValidateSet('flow', 'threat', 'control', 'evidence', 'gap')]
        [string]$Kind
    )

    $pattern = switch ($Kind) {
        'flow' { '(?<![A-Z0-9-])F-(?:B\d+|X)-\d{3}(?![A-Z0-9-])' }
        'threat' { '(?<![A-Z0-9-])T-(?:B\d+(?:-(?:AI|SAF))?|X)-\d{3}(?![A-Z0-9-])' }
        'control' { '(?<![A-Z0-9-])C-(?:B\d+|X)-\d{3}(?![A-Z0-9-])' }
        'evidence' { '(?<![A-Z0-9-])EV-(?:B\d+|X)-\d{3}(?![A-Z0-9-])' }
        'gap' { '(?<![A-Z0-9-])G-[A-Z0-9]+(?:-[A-Z0-9]+)*-\d+(?![A-Z0-9-])' }
    }
    return @([regex]::Matches($Text, $pattern) | ForEach-Object Value | Sort-Object -Unique)
}

function Test-ThreatModelIdSyntax {
    [CmdletBinding()]
    [OutputType([bool])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Id,

        [Parameter(Mandatory = $true)]
        [bool]$AllowCross
    )

    $bucket = if ($AllowCross) { '(?:B\d+|X)' } else { 'B\d+' }
    if ($Id -match "^F-$bucket-\d{3}$") { return $true }
    if ($Id -match "^C-$bucket-\d{3}$") { return $true }
    if ($Id -match "^EV-$bucket-\d{3}$") { return $true }
    if ($Id -match "^T-$bucket(?:-(?:AI|SAF))?-\d{3}$") { return $true }
    if ($Id -match '^G-[A-Z0-9]+(?:-[A-Z0-9]+)*-\d+$') { return $true }
    return $false
}

function Get-ThreatModelKind {
    [CmdletBinding()]
    [OutputType([string])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Id
    )

    if ($Id -like 'F-*') { return 'flow' }
    if ($Id -like 'T-B*' -or $Id -like 'T-X*') { return 'threat' }
    if ($Id -like 'C-*') { return 'control' }
    if ($Id -like 'EV-*') { return 'evidence' }
    if ($Id -like 'G-*') { return 'gap' }
    return ''
}

function Test-ThreatModelMarkdownLinks {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Root,

        [Parameter(Mandatory = $true)]
        [string]$FilePath,

        [Parameter(Mandatory = $true)]
        [string]$Content,

        [Parameter(Mandatory = $true)]
        [System.Collections.IList]$Violations
    )

    $baseDirectory = Split-Path -Parent $FilePath
    foreach ($match in [regex]::Matches($Content, '!?(?:\[[^\]]*\])\((?<target>[^)]+)\)')) {
        $target = $match.Groups['target'].Value.Trim()
        if ($target -match '^(?:https?://|mailto:|#)') {
            continue
        }
        $pathOnly = $target -replace '\s+["''][^"'']+["'']\s*$', ''
        if ($pathOnly.StartsWith('pathname://', [System.StringComparison]::Ordinal)) {
            $pathOnly = $pathOnly.Substring('pathname://'.Length)
        }
        $pathOnly = ($pathOnly -split '#', 2)[0]
        if ([string]::IsNullOrWhiteSpace($pathOnly)) {
            continue
        }
        try {
            $decoded = [uri]::UnescapeDataString($pathOnly.Replace('/', [System.IO.Path]::DirectorySeparatorChar))
            $candidate = [System.IO.Path]::GetFullPath((Join-Path $baseDirectory $decoded))
            $fullRoot = [System.IO.Path]::GetFullPath($Root).TrimEnd([System.IO.Path]::DirectorySeparatorChar)
            if (-not $candidate.StartsWith($fullRoot + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase) -and -not $candidate.Equals($fullRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'markdown.link-escape' -Message "Relative link escapes the repository: $target"
            }
            elseif (-not (Test-Path -LiteralPath $candidate)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'markdown.link-target' -Message "Relative link target does not exist: $target"
            }
        }
        catch {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'markdown.link-parse' -Message "Cannot resolve relative link '$target': $($_.Exception.Message)"
        }
    }
}

function Test-ThreatModelTrustBuckets {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Root,

        [Parameter(Mandatory = $true)]
        [string]$FilePath,

        [Parameter(Mandatory = $true)]
        [string]$Content,

        [Parameter(Mandatory = $true)]
        [System.Collections.IList]$Violations
    )

    $buckets = @([regex]::Matches($Content, '(?m)^## Trust Bucket (?<bucket>B\d+):[^\r\n]*\r?$'))
    if ($buckets.Count -eq 0) {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'model.trust-buckets' -Message 'At least one `## Trust Bucket Bn` section is required.'
        return @()
    }
    $seen = @{}
    for ($bucketIndex = 0; $bucketIndex -lt $buckets.Count; $bucketIndex++) {
        $bucket = $buckets[$bucketIndex]
        $bucketId = $bucket.Groups['bucket'].Value
        if ($seen.ContainsKey($bucketId)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'model.trust-bucket-duplicate' -Message "Duplicate trust bucket '$bucketId'."
        }
        $seen[$bucketId] = $true
        $start = $bucket.Index
        $end = if ($bucketIndex + 1 -lt $buckets.Count) { $buckets[$bucketIndex + 1].Index } else { $Content.Length }
        $body = $Content.Substring($start, $end - $start)
        $nextH2Index = $body.IndexOf("`n## ", 1)
        if ($nextH2Index -ge 0) {
            $body = $body.Substring(0, $nextH2Index)
        }
        foreach ($category in $script:ThreatModelStrideCategories) {
            $count = [regex]::Matches($body, "(?m)^### $([regex]::Escape($category))[ \t]*\r?$").Count
            if ($count -ne 1) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'model.stride-heading' -Message "Trust bucket '$bucketId' must contain exactly one '### $category' heading; found $count."
            }
        }
    }
    return @($seen.Keys | Sort-Object)
}

function Test-ThreatModelRequiredHeadings {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Root,

        [Parameter(Mandatory = $true)]
        [string]$FilePath,

        [Parameter(Mandatory = $true)]
        [string]$Content,

        [Parameter(Mandatory = $true)]
        [System.Collections.IList]$Violations
    )

    if ([regex]::Matches($Content, '(?m)^# [^#]').Count -ne 1) {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'model.h1' -Message 'Model must contain exactly one H1.'
    }
    foreach ($section in $script:ThreatModelRequiredSections) {
        $count = [regex]::Matches($Content, "(?m)^## $([regex]::Escape($section))[ \t]*\r?$").Count
        if ($count -ne 1) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'model.required-section' -Message "Missing or duplicate required H2 '$section'; found $count."
        }
    }
}

function Test-ThreatModelRows {
    [CmdletBinding()]
    [OutputType([hashtable])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Root,

        [Parameter(Mandatory = $true)]
        [string]$FilePath,

        [Parameter(Mandatory = $true)]
        [string]$Content,

        [Parameter(Mandatory = $true)]
        [bool]$AllowCross,

        [Parameter(Mandatory = $true)]
        [System.Collections.IList]$Violations,

        [Parameter(Mandatory = $true)]
        [AllowEmptyCollection()]
        [string[]]$BucketIds
    )

    $index = @{
        flow = @{}
        threat = @{}
        control = @{}
        evidence = @{}
        gap = @{}
    }
    $expectedFields = @{ flow = 12; threat = 13; control = 8; evidence = 7; gap = 6 }
    foreach ($line in ($Content -split "\r?\n")) {
        if ($line -notmatch '^\|\s*`(?<id>[^`]+)`\s*\|') {
            continue
        }
        $id = $Matches['id']
        $kind = Get-ThreatModelKind -Id $id
        if (-not $kind) {
            continue
        }
        if ($id -match '^T-[0-9]') {
            continue
        }
        if (-not (Test-ThreatModelIdSyntax -Id $id -AllowCross $AllowCross)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'id.syntax' -Message "Invalid $kind ID '$id'."
            continue
        }
        $cells = @(Split-ThreatModelMarkdownRow -Line $line)
        if ($cells.Count -ne $expectedFields[$kind]) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'table.field-count' -Message "$kind '$id' has $($cells.Count) fields; expected $($expectedFields[$kind])."
        }
        if ($index[$kind].ContainsKey($id)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'id.duplicate' -Message "Duplicate $kind ID '$id'."
        }
        else {
            $index[$kind][$id] = $cells
        }
    }

    foreach ($id in @($index.flow.Keys)) {
        $cells = $index.flow[$id]
        if ($cells.Count -ge 12) {
            foreach ($threatId in @(Get-ThreatModelRowIds -Text $cells[11] -Kind threat)) {
                if (-not $index.threat.ContainsKey($threatId)) {
                    Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'reference.flow-threat' -Message "Flow '$id' references unresolved threat '$threatId'."
                }
            }
        }
    }
    foreach ($id in @($index.threat.Keys)) {
        $cells = $index.threat[$id]
        if ($cells.Count -lt 13) { continue }
        $target = $cells[3]
        $targetedBucket = @([regex]::Matches($target, '(?<![A-Z0-9])B\d+(?![A-Z0-9])') | ForEach-Object Value | Sort-Object -Unique)
        $targetedFlow = @(Get-ThreatModelRowIds -Text $target -Kind flow)
        if ($targetedBucket.Count -eq 0 -and $targetedFlow.Count -eq 0) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'reference.threat-target' -Message "Threat '$id' must resolve to a trust bucket or existing flow."
        }
        foreach ($bucket in $targetedBucket) {
            if ($bucket -notin $BucketIds) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'reference.threat-bucket' -Message "Threat '$id' targets unknown trust bucket '$bucket'."
            }
        }
        foreach ($flowId in $targetedFlow) {
            if (-not $index.flow.ContainsKey($flowId)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'reference.threat-flow' -Message "Threat '$id' references unresolved flow '$flowId'."
            }
        }
        $likelihood = $cells[5].Trim('`')
        $impact = $cells[6].Trim('`')
        $rating = $cells[7].Trim('`')
        $riskKey = "$likelihood|$impact"
        if (-not $script:ThreatModelRiskMatrix.ContainsKey($riskKey)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'risk.input' -Message "Threat '$id' has invalid likelihood/impact '$likelihood/$impact'."
        }
        elseif ($rating -ne $script:ThreatModelRiskMatrix[$riskKey]) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'risk.derivation' -Message "Threat '$id' derives '$rating' for $likelihood/$impact; expected '$($script:ThreatModelRiskMatrix[$riskKey])'."
        }
        $status = $cells[8].Trim('`')
        $evidenceState = $cells[9].Trim('`')
        if ($status -notin $script:ThreatModelThreatStatuses) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'threat.status' -Message "Threat '$id' has unknown status '$status'."
        }
        if ($evidenceState -notin $script:ThreatModelEvidenceStates) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'threat.evidence-state' -Message "Threat '$id' has unknown evidence state '$evidenceState'."
        }
        if ($status -eq 'not-applicable' -and $line -notmatch '(?i)not applicable|rationale|reason') {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'threat.not-applicable-rationale' -Message "Threat '$id' is not-applicable without an explicit rationale."
        }
        $linkedControls = @(Get-ThreatModelRowIds -Text $cells[10] -Kind control)
        $linkedEvidence = @(Get-ThreatModelRowIds -Text $cells[10] -Kind evidence)
        foreach ($controlId in $linkedControls) {
            if (-not $index.control.ContainsKey($controlId)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'reference.threat-control' -Message "Threat '$id' references unresolved control '$controlId'."
            }
        }
        foreach ($evidenceId in $linkedEvidence) {
            if (-not $index.evidence.ContainsKey($evidenceId)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'reference.threat-evidence' -Message "Threat '$id' references unresolved evidence '$evidenceId'."
            }
        }
        if ($linkedControls.Count -eq 0 -and $cells[10] -notmatch '(?i)no (?:applicable )?control.*rationale') {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'threat.control-rationale' -Message "Threat '$id' has no linked control and no explicit no-control rationale."
        }
        $gaps = @(Get-ThreatModelRowIds -Text $cells[11] -Kind gap)
        foreach ($gapId in $gaps) {
            if (-not $index.gap.ContainsKey($gapId)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'reference.threat-gap' -Message "Threat '$id' references unresolved gap '$gapId'."
            }
        }
    }
    foreach ($id in @($index.control.Keys)) {
        $cells = $index.control[$id]
        if ($cells.Count -lt 8) { continue }
        foreach ($threatId in @(Get-ThreatModelRowIds -Text $cells[3] -Kind threat)) {
            if (-not $index.threat.ContainsKey($threatId)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'reference.control-threat' -Message "Control '$id' references unresolved threat '$threatId'."
            }
        }
        foreach ($evidenceId in @(Get-ThreatModelRowIds -Text $cells[5] -Kind evidence)) {
            if (-not $index.evidence.ContainsKey($evidenceId)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'reference.control-evidence' -Message "Control '$id' references unresolved evidence '$evidenceId'."
            }
        }
        foreach ($gapId in @(Get-ThreatModelRowIds -Text $cells[7] -Kind gap)) {
            if (-not $index.gap.ContainsKey($gapId)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'reference.control-gap' -Message "Control '$id' references unresolved gap '$gapId'."
            }
        }
    }
    foreach ($id in @($index.gap.Keys)) {
        $cells = $index.gap[$id]
        if ($cells.Count -lt 2) { continue }
        $linkedThreats = @(Get-ThreatModelRowIds -Text $cells[1] -Kind threat)
        $linkedControls = @(Get-ThreatModelRowIds -Text $cells[1] -Kind control)
        foreach ($threatId in $linkedThreats) {
            if (-not $index.threat.ContainsKey($threatId)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'reference.gap-threat' -Message "Gap '$id' references unresolved threat '$threatId'."
            }
        }
        foreach ($controlId in $linkedControls) {
            if (-not $index.control.ContainsKey($controlId)) {
                Add-ThreatModelViolation -Violations $Violations -Root $Root -File $FilePath -Rule 'reference.gap-control' -Message "Gap '$id' references unresolved control '$controlId'."
            }
        }
    }
    return $index
}

function Test-ThreatModelComponentDocument {
    [CmdletBinding()]
    [OutputType([hashtable])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Root,

        [Parameter(Mandatory = $true)]
        [hashtable]$Component,

        [Parameter(Mandatory = $true)]
        [System.Collections.IList]$Violations
    )

    $filePath = Get-ThreatModelRepositoryPath -Root $Root -RelativePath ([string]$Component.modelPath) -AllowMissing
    if (-not (Test-Path -LiteralPath $filePath)) {
        return @{ flow = @{}; threat = @{}; control = @{}; evidence = @{}; gap = @{} }
    }
    $content = Get-Content -LiteralPath $filePath -Raw -ErrorAction Stop
    $frontmatter = Get-ThreatModelFrontmatter -FilePath $filePath
    $requiredFrontmatter = @(
        'component_id', 'model_version', 'status', 'review_status', 'review_verdict',
        'last_reviewed_revision', 'assessment_date', 'deployment_profiles', 'capabilities', 'required_review_roles'
    )
    foreach ($field in $requiredFrontmatter) {
        if (-not $frontmatter.ContainsKey($field)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'frontmatter.required-field' -Message "Missing frontmatter field '$field'."
        }
    }
    $parity = @(
        @{ Front = 'component_id'; Registry = 'id' },
        @{ Front = 'status'; Registry = 'status' },
        @{ Front = 'review_status'; Registry = 'reviewStatus' },
        @{ Front = 'review_verdict'; Registry = 'reviewVerdict' },
        @{ Front = 'last_reviewed_revision'; Registry = 'lastReviewedRevision' },
        @{ Front = 'assessment_date'; Registry = 'assessmentDate' },
        @{ Front = 'deployment_profiles'; Registry = 'deploymentProfiles' },
        @{ Front = 'capabilities'; Registry = 'capabilities' },
        @{ Front = 'required_review_roles'; Registry = 'requiredReviewRoles' }
    )
    foreach ($pair in $parity) {
        if (-not $frontmatter.ContainsKey($pair.Front) -or -not $Component.ContainsKey($pair.Registry)) {
            continue
        }
        $frontValue = $frontmatter[$pair.Front]
        $registryValue = $Component[$pair.Registry]
        $equal = $true
        if ($frontValue -is [System.Collections.IEnumerable] -and $frontValue -isnot [string] -and
            $registryValue -is [System.Collections.IEnumerable] -and $registryValue -isnot [string]) {
            $equal = $null -eq (Compare-Object -ReferenceObject @($frontValue) -DifferenceObject @($registryValue) -SyncWindow 0)
        }
        else {
            $equal = [string]$frontValue -ceq [string]$registryValue
        }
        if (-not $equal) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'frontmatter.registry-parity' -Message "Frontmatter '$($pair.Front)' differs from registry '$($pair.Registry)'."
        }
    }
    if ($frontmatter.ContainsKey('model_version') -and ([int]$frontmatter.model_version -lt 1)) {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'frontmatter.model-version' -Message 'model_version must be a positive integer.'
    }
    if ($frontmatter.ContainsKey('review_status') -and $frontmatter.review_status -notin $script:ThreatModelReviewStatuses) {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'frontmatter.review-status' -Message "Unknown frontmatter review_status '$($frontmatter.review_status)'."
    }
    if ($frontmatter.ContainsKey('review_verdict') -and $frontmatter.review_verdict -notin $script:ThreatModelReviewVerdicts) {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'frontmatter.review-verdict' -Message "Unknown frontmatter review_verdict '$($frontmatter.review_verdict)'."
    }
    if ([string]$frontmatter.review_verdict -eq 'INCOMPLETE' -and $content -notmatch 'G-[A-Z0-9-]+-\d+') {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'frontmatter.incomplete-gaps' -Message 'review_verdict INCOMPLETE requires cited gap IDs.'
    }

    Test-ThreatModelRequiredHeadings -Root $Root -FilePath $filePath -Content $content -Violations $Violations
    $bucketIds = @(Test-ThreatModelTrustBuckets -Root $Root -FilePath $filePath -Content $content -Violations $Violations)
    Test-ThreatModelMarkdownLinks -Root $Root -FilePath $filePath -Content $content -Violations $Violations
    return Test-ThreatModelRows -Root $Root -FilePath $filePath -Content $content -AllowCross $false -Violations $Violations -BucketIds $bucketIds
}

function Test-ThreatModelAggregateDocument {
    [CmdletBinding()]
    [OutputType([hashtable])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Root,

        [Parameter(Mandatory = $true)]
        [hashtable]$ComponentsById,

        [Parameter(Mandatory = $true)]
        [hashtable]$ModelIndices,

        [Parameter(Mandatory = $true)]
        [System.Collections.IList]$Violations
    )

    $filePath = Get-ThreatModelRepositoryPath -Root $Root -RelativePath 'docs/security/threat-model.md'
    $content = Get-Content -LiteralPath $filePath -Raw -ErrorAction Stop
    $required = @(
        'Executive Summary', 'Authority and Assessment Inventory', 'Deployment Profiles and Capability Axes',
        'System Description and Trust Context', 'Cross-Component Data and Control Flows',
        'Aggregate Threat Registry', 'Aggregate Control and Evidence Register', 'Unique Risk Rollup',
        'Aggregate Gaps and Residual Risk', 'Historical Migration Ledger', 'Assurance and Review State',
        'Accepted and Transferred Risks', 'Remediation Roadmap', 'Metrics'
    )
    foreach ($section in $required) {
        if ([regex]::Matches($content, "(?m)^## $([regex]::Escape($section))[ \t]*\r?$").Count -ne 1) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'aggregate.required-section' -Message "Aggregate must contain exactly one H2 '$section'."
        }
    }
    if ([regex]::Matches($content, '(?m)^# [^#]').Count -ne 1) {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'aggregate.h1' -Message 'Aggregate must contain exactly one H1.'
    }
    $bucketIds = @(Test-ThreatModelTrustBuckets -Root $Root -FilePath $filePath -Content $content -Violations $Violations)
    if ('B1' -notin $bucketIds) {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'aggregate.tm01-bucket' -Message 'Aggregate must include the TM-01 B1 trust bucket.'
    }
    Test-ThreatModelMarkdownLinks -Root $Root -FilePath $filePath -Content $content -Violations $Violations
    $index = Test-ThreatModelRows -Root $Root -FilePath $filePath -Content $content -AllowCross $true -Violations $Violations -BucketIds $bucketIds
    if ($index.threat.Keys -notcontains 'T-B1-001') {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'aggregate.tm01-threats' -Message 'Aggregate TM-01 threat table is missing B1 identifiers.'
    }
    if (@($index.threat.Keys | Where-Object { $_ -like 'T-X-*' }).Count -eq 0) {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'aggregate.cross-threats' -Message 'Aggregate must contain cross-component T-X threats.'
    }
    foreach ($localAggregateId in @($index.threat.Keys | Where-Object { $_ -match '^T-B([2-9]|[1-9][0-9]+)-' })) {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'aggregate.duplicate-local-ownership' -Message "Aggregate threat '$localAggregateId' duplicates a component-local bucket instead of using a composite TM-xx reference or aggregate T-X ID."
    }

    $compositePattern = 'TM-(?<component>\d{2})/(?<id>(?:T-B\d+(?:-(?:AI|SAF))?-\d{3}|F-B\d+-\d{3}|C-B\d+-\d{3}|EV-B\d+-\d{3}|G-[A-Z0-9]+(?:-[A-Z0-9]+)*-\d+))'
    foreach ($match in [regex]::Matches($content, $compositePattern)) {
        $componentId = "TM-$($match.Groups['component'].Value)"
        $referencedId = $match.Groups['id'].Value
        if (-not $ComponentsById.ContainsKey($componentId)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'aggregate.composite-component' -Message "Composite reference '$($match.Value)' names an unknown component."
            continue
        }
        $kind = Get-ThreatModelKind -Id $referencedId
        $referenceIndex = if ($componentId -eq 'TM-01') { $index } else { $ModelIndices[$componentId] }
        if ($null -eq $referenceIndex -or -not $referenceIndex.ContainsKey($kind) -or -not $referenceIndex[$kind].ContainsKey($referencedId)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'aggregate.composite-reference' -Message "Composite reference '$($match.Value)' does not resolve in its component model."
        }
    }

    $migrationRows = @{}
    $migrationPattern = '(?m)^\|[ \t]+`(?<id>(?:S-[12]|T-[1-3]|R-1|I-[1-5]|D-[1-4]|E-[1-4]))`[ \t]+\|(?<rest>[^\r\n]*)\r?$'
    foreach ($match in [regex]::Matches($content, $migrationPattern)) {
        $legacyId = $match.Groups['id'].Value
        $line = $match.Value
        $cells = @(Split-ThreatModelMarkdownRow -Line $line)
        if ($migrationRows.ContainsKey($legacyId)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'migration.duplicate' -Message "Legacy ID '$legacyId' has more than one migration row."
        }
        $migrationRows[$legacyId] = $true
        if ($cells.Count -ne 6) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'migration.fields' -Message "Legacy ID '$legacyId' migration row has $($cells.Count) fields; expected 6."
            continue
        }
        $disposition = $cells[3].Trim('`')
        if ($disposition -notin @('migrated', 'superseded', 'not-applicable', 'not-reassessed')) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'migration.disposition' -Message "Legacy ID '$legacyId' has invalid disposition '$disposition'."
        }
        if ([string]::IsNullOrWhiteSpace($cells[2]) -or [string]::IsNullOrWhiteSpace($cells[4])) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'migration.evidence' -Message "Legacy ID '$legacyId' requires owner/reference and reassessment evidence."
        }
        if ($cells[5].Trim() -ne 'No') {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'migration.status-carry' -Message "Legacy ID '$legacyId' must not carry its prior status into current state."
        }
    }
    foreach ($legacyId in $script:ThreatModelLegacyIds) {
        if (-not $migrationRows.ContainsKey($legacyId)) {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'migration.missing' -Message "Legacy ID '$legacyId' is missing from the migration ledger."
        }
    }
    if ($migrationRows.Count -ne 19) {
        Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'migration.count' -Message "Migration ledger must contain exactly 19 rows; found $($migrationRows.Count)."
    }
    foreach ($id in @('TM-10', 'TM-11')) {
        if ($content -notmatch [regex]::Escape($id) -or $content -notmatch 'planned-design') {
            Add-ThreatModelViolation -Violations $Violations -Root $Root -File $filePath -Rule 'aggregate.planned-entry' -Message "Aggregate must retain $id as planned-design."
        }
    }
    return $index
}

function Test-ThreatModelConsistency {
    [CmdletBinding()]
    [OutputType([psobject[]])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Root
    )

    $fullRoot = [System.IO.Path]::GetFullPath($Root)
    if (-not (Test-Path -LiteralPath $fullRoot -PathType Container)) {
        throw [System.IO.DirectoryNotFoundException]::new("Repository root does not exist: $Root")
    }
    $violations = [System.Collections.Generic.List[object]]::new()
    $registry = Get-ThreatModelRegistry -Root $fullRoot -Violations $violations
    $componentsById = Test-ThreatModelRegistryComponents -Root $fullRoot -Registry $registry -Violations $violations
    $modelIndices = @{}
    foreach ($componentId in @($componentsById.Keys | Sort-Object)) {
        $component = $componentsById[$componentId]
        if ($component.modelAuthority -eq 'component') {
            $modelIndices[$componentId] = Test-ThreatModelComponentDocument -Root $fullRoot -Component $component -Violations $violations
        }
    }
    $modelIndices['TM-01'] = Test-ThreatModelAggregateDocument -Root $fullRoot -ComponentsById $componentsById -ModelIndices $modelIndices -Violations $violations
    foreach ($componentId in @($componentsById.Keys)) {
        $component = $componentsById[$componentId]
        if ($component.reviewVerdict -eq 'INCOMPLETE' -and $ModelIndices.ContainsKey($componentId)) {
            $gapCount = @($modelIndices[$componentId].gap.Keys).Count
            if ($gapCount -eq 0) {
                Add-ThreatModelViolation -Violations $violations -Root $fullRoot -File $component.modelPath -Rule 'review.incomplete-gaps' -Message "Registry reviewVerdict INCOMPLETE requires at least one cited gap for '$componentId'."
            }
        }
    }
    return @($violations)
}

function Invoke-ThreatModelConsistencyCheck {
    [CmdletBinding()]
    [OutputType([int])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Root,

        [Parameter(Mandatory = $false)]
        [switch]$FailOnViolation
    )

    try {
        $violations = @(Test-ThreatModelConsistency -Root $Root)
    }
    catch {
        [Console]::Error.WriteLine("Threat-model input/parse failure: $($_.Exception.Message)")
        return 2
    }
    if ($violations.Count -eq 0) {
        Write-Host 'Threat-model consistency PASS (structural contract only; not security or deployment approval).'
        return 0
    }
    foreach ($violation in $violations) {
        Write-Host ("[VIOLATION] {0}: {1}: {2}" -f $violation.File, $violation.Rule, $violation.Message)
    }
    Write-Host "Threat-model consistency found $($violations.Count) violation(s)."
    return $(if ($FailOnViolation) { 1 } else { 0 })
}

if ($MyInvocation.InvocationName -ne '.') {
    if ([string]::IsNullOrWhiteSpace($RepositoryRoot)) {
        $RepositoryRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../..'))
    }
    $exitCode = Invoke-ThreatModelConsistencyCheck -Root $RepositoryRoot -FailOnViolation:$FailOnViolation
    exit $exitCode
}
