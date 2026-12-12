#Requires -Version 7.0
#Requires -Modules @{ ModuleName = 'Pester'; ModuleVersion = '5.0' }
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
# cspell:ignore rocm sbsa

# Behavioral coverage for the CI namespace and GPU stack options of
# data-pipeline/setup/edge/05-connect-arc-kubernetes.sh. az, kubectl, and sudo are stubs:
# kubectl records every applied manifest and returns STUB_NODES for node listings, so the
# tests check the exact RBAC the script grants without a cluster or Azure session.

BeforeDiscovery {
    $script:ToolsPresent = [bool](Get-Command bash -ErrorAction SilentlyContinue)
}

BeforeAll {
    Import-Module (Resolve-Path (Join-Path $PSScriptRoot '../Mocks/BashScriptHarness.psm1')) -Force
    $script:ScriptPath = (Resolve-Path (Join-Path $PSScriptRoot '../../../data-pipeline/setup/edge/05-connect-arc-kubernetes.sh')).Path
    $script:ArtifactsRoot = Join-Path $PSScriptRoot '.artifacts/connect-arc-kubernetes'
    New-Item -ItemType Directory -Path $script:ArtifactsRoot -Force | Out-Null

    $script:CiObjectId = '0f1e2d3c-4b5a-6978-8a9b-acbdcedf0123'
    $script:RequiredArgs = @(
        '--subscription-id', '00000000-0000-0000-0000-000000000000',
        '--tenant-id', '00000000-0000-0000-0000-000000000001',
        '--resource-group', 'rg-edge',
        '--location', 'westus2',
        '--cluster-name', 'edge-k3s',
        '--kubeconfig', '/protected/k3s.yaml'
    )

    $script:KubectlStub = @'
case " $* " in
  *" get nodes "*) printf '%s' "$STUB_NODES" ;;
  *" apply -f - "*) cat >> "$STUB_MANIFESTS"; printf -- '---\n' >> "$STUB_MANIFESTS" ;;
esac
exit 0
'@

    # Run the script against stubbed Azure and Kubernetes commands.
    function Invoke-ConnectArc {
        param(
            [string[]]$ExtraArgs = @(),
            [string]$Nodes = 'edge-node-1'
        )

        $workDir = Join-Path $script:ArtifactsRoot ([System.Guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $workDir -Force | Out-Null
        $manifests = Join-Path $workDir 'manifests.yaml'
        $envVars = @{ NO_COLOR = '1'; STUB_NODES = $Nodes; STUB_MANIFESTS = $manifests }
        $stubs = @{ az = 'exit 0'; kubectl = $script:KubectlStub; sudo = 'exit 0' }

        $result = Invoke-BashEntryScript -ScriptPath $script:ScriptPath -WorkDir $workDir -EnvVars $envVars `
            -Stubs $stubs -ScriptArgs ($script:RequiredArgs + $ExtraArgs)
        $result | Add-Member -NotePropertyName Manifests -NotePropertyValue $(
            if (Test-Path $manifests) { Get-Content -Path $manifests -Raw } else { '' })
        $result
    }
}

Describe '05-connect-arc-kubernetes.sh CI namespace preview' -Tag 'Unit' -Skip:(-not $script:ToolsPresent) {
    It 'Keeps the existing preview when no CI options are passed' {
        $result = Invoke-ConnectArc -ExtraArgs @('--config-preview')

        $result.ExitCode | Should -Be 0
        $result.StdOut | Should -Match 'CI Namespace:\s+not provisioned'
        $result.StdOut | Should -Match 'GPU Stack Label:\s+not set'
        $result.Calls | Should -BeNullOrEmpty
    }

    It 'Reports normalized, deduplicated CI identities and the GPU stack label' {
        $upper = $script:CiObjectId.ToUpperInvariant()
        $result = Invoke-ConnectArc -ExtraArgs @(
            '--ci-namespace-object-id', $upper, '--ci-namespace-object-id', $script:CiObjectId,
            '--gpu-stack-label', 'l4t-cu126', '--config-preview')

        $result.ExitCode | Should -Be 0
        $result.StdOut | Should -Match "CI Namespace:\s+ci-edge-verify \(job runners: $($script:CiObjectId)\)\s*\r?\n"
        $result.StdOut | Should -Match 'GPU Stack Label:\s+l4t-cu126 on the only node'
        $result.Calls | Should -BeNullOrEmpty
    }

    It 'Reports a custom namespace and explicit node' {
        $result = Invoke-ConnectArc -ExtraArgs @(
            '--ci-namespace-object-id', $script:CiObjectId, '--ci-namespace', 'arc-ci',
            '--gpu-stack-label', 'amd64-cu130', '--node-name', 'gpu-host.lab', '--config-preview')

        $result.ExitCode | Should -Be 0
        $result.StdOut | Should -Match 'CI Namespace:\s+arc-ci '
        $result.StdOut | Should -Match 'GPU Stack Label:\s+amd64-cu130 on gpu-host\.lab'
    }
}

Describe '05-connect-arc-kubernetes.sh CI option validation' -Tag 'Unit' -Skip:(-not $script:ToolsPresent) {
    It 'Rejects <Name>' -ForEach @(
        @{ Name = 'a non-GUID CI identity'; Options = @('--ci-namespace-object-id', 'ci-bot'); Message = 'requires a Microsoft Entra object ID' }
        @{ Name = 'an uppercase namespace'; Options = @('--ci-namespace-object-id', '0f1e2d3c-4b5a-6978-8a9b-acbdcedf0123', '--ci-namespace', 'CI'); Message = 'lowercase DNS label' }
        @{ Name = 'a namespace without a CI identity'; Options = @('--ci-namespace', 'arc-ci'); Message = 'requires at least one --ci-namespace-object-id' }
        @{ Name = 'an unknown GPU stack'; Options = @('--gpu-stack-label', 'rocm'); Message = 'must be one of: none l4t-cu126 sbsa-cu130 amd64-cu130' }
        @{ Name = 'a node name without a GPU stack'; Options = @('--node-name', 'edge-node-1'); Message = 'requires --gpu-stack-label' }
        @{ Name = 'an invalid node name'; Options = @('--gpu-stack-label', 'none', '--node-name', 'Edge_Node'); Message = 'lowercase Kubernetes node name' }
        @{ Name = 'a missing option value'; Options = @('--ci-namespace-object-id'); Message = '--ci-namespace-object-id requires a value' }
        @{ Name = 'an option in place of a value'; Options = @('--gpu-stack-label', '--config-preview'); Message = '--gpu-stack-label requires a value' }
    ) {
        $result = Invoke-ConnectArc -ExtraArgs $Options

        $result.ExitCode | Should -Not -Be 0
        $result.StdErr | Should -Match ([regex]::Escape($Message))
        $result.Calls | Should -BeNullOrEmpty
    }
}

Describe '05-connect-arc-kubernetes.sh CI namespace provisioning' -Tag 'Unit' -Skip:(-not $script:ToolsPresent) {
    BeforeAll {
        $script:Provisioned = Invoke-ConnectArc -ExtraArgs @('--ci-namespace-object-id', $script:CiObjectId.ToUpperInvariant())
    }

    It 'Succeeds and reports the CI namespace' {
        $script:Provisioned.ExitCode | Should -Be 0
        $script:Provisioned.StdOut | Should -Match 'CI Namespace:\s+ci-edge-verify \(job runners:'
    }

    It 'Creates the namespace with baseline enforcement and restricted warnings' {
        $script:Provisioned.Manifests | Should -Match '(?ms)kind: Namespace\s+metadata:\s+name: ci-edge-verify\s+labels:\s+pod-security\.kubernetes\.io/enforce: baseline\s+pod-security\.kubernetes\.io/warn: restricted'
    }

    It 'Bounds the namespace with a ResourceQuota and LimitRange' {
        $script:Provisioned.Manifests | Should -Match '(?ms)kind: ResourceQuota.*pods: "4".*limits\.memory: 16Gi'
        $script:Provisioned.Manifests | Should -Match '(?ms)kind: LimitRange.*defaultRequest:\s+cpu: 250m\s+memory: 256Mi'
    }

    It 'Grants only job, pod, event, and log access' {
        $role = ($script:Provisioned.Manifests -split '(?m)^---\s*$' | Where-Object { $_ -match '(?m)^kind: Role\s*$' })
        $role | Should -Match 'resources: \["jobs"\]\s+verbs: \["create", "get", "list", "watch", "delete"\]'
        $role | Should -Match 'resources: \["pods", "events"\]\s+verbs: \["get", "list", "watch"\]'
        $role | Should -Match 'resources: \["pods/log"\]\s+verbs: \["get"\]'
        $script:Provisioned.Manifests | Should -Not -Match 'secrets'
    }

    It 'Binds the Role to the lowercase object ID in the namespace' {
        $script:Provisioned.Manifests | Should -Match "(?ms)kind: RoleBinding\s+metadata:\s+name: arc-ci-job-runner-user-$($script:CiObjectId)\s+namespace: ci-edge-verify.*kind: User\s+name: $($script:CiObjectId)"
    }

    It 'Never creates a ClusterRoleBinding or touches node labels' {
        @($script:Provisioned.Calls | Where-Object { $_ -match 'clusterrolebinding|label node' }) | Should -HaveCount 0
        $script:Provisioned.Manifests | Should -Not -Match 'ClusterRole'
    }
}

Describe '05-connect-arc-kubernetes.sh GPU stack labeling' -Tag 'Unit' -Skip:(-not $script:ToolsPresent) {
    It 'Labels the only node when no node is named' {
        $result = Invoke-ConnectArc -ExtraArgs @('--gpu-stack-label', 'l4t-cu126') -Nodes 'orin-node'

        $result.ExitCode | Should -Be 0
        $result.Calls | Should -Contain 'kubectl --kubeconfig /protected/k3s.yaml --context physical-ai-edge label node orin-node physical-ai.microsoft.com/gpu-stack=l4t-cu126 --overwrite'
    }

    It 'Labels the named node without listing nodes' {
        $result = Invoke-ConnectArc -ExtraArgs @('--gpu-stack-label', 'sbsa-cu130', '--node-name', 'spark-node') -Nodes 'a b'

        $result.ExitCode | Should -Be 0
        @($result.Calls | Where-Object { $_ -match ' get nodes ' }) | Should -HaveCount 0
        $result.Calls | Should -Contain 'kubectl --kubeconfig /protected/k3s.yaml --context physical-ai-edge label node spark-node physical-ai.microsoft.com/gpu-stack=sbsa-cu130 --overwrite'
    }

    It 'Refuses to guess among <Count> nodes' -ForEach @(
        @{ Count = 0; Nodes = '' }
        @{ Count = 2; Nodes = 'node-a node-b' }
    ) {
        $result = Invoke-ConnectArc -ExtraArgs @('--gpu-stack-label', 'none') -Nodes $Nodes

        $result.ExitCode | Should -Not -Be 0
        $result.StdErr | Should -Match "Found $Count nodes; pass --node-name"
        @($result.Calls | Where-Object { $_ -match 'label node' }) | Should -HaveCount 0
    }
}
