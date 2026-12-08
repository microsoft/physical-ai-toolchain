#Requires -Version 7.0
#Requires -Modules @{ ModuleName = 'Pester'; ModuleVersion = '5.0' }
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT

# Behavioral coverage for scripts/lib/common.sh contracts used by non-interactive deployments:
# remote Terraform backends, mandatory kubelogin for Entra ID AKS, and Key Vault secret fallback.

BeforeDiscovery {
    $script:ToolsPresent = [bool](Get-Command bash -ErrorAction SilentlyContinue) -and
        [bool](Get-Command jq -ErrorAction SilentlyContinue)
}

BeforeAll {
    Import-Module (Resolve-Path (Join-Path $PSScriptRoot '../Mocks/BashScriptHarness.psm1')) -Force
    $script:RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '../../..')).Path
    $script:ArtifactsRoot = Join-Path $PSScriptRoot '.artifacts/common-ci-contracts'
    New-Item -ItemType Directory -Path $script:ArtifactsRoot -Force | Out-Null

    function Invoke-CommonDriver {
        param(
            [Parameter(Mandatory)][string[]]$Lines,
            [hashtable]$Stubs = @{},
            [hashtable]$EnvVars = @{}
        )

        $workDir = Join-Path $script:ArtifactsRoot ([System.Guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $workDir -Force | Out-Null
        $driver = Join-Path $workDir 'driver.sh'
        $content = @(
            'set -o errexit -o nounset -o pipefail'
            "source '$script:RepoRoot/scripts/lib/common.sh'"
        ) + $Lines
        Set-Content -Path $driver -Value ($content -join "`n") -NoNewline

        Invoke-BashEntryScript -ScriptPath $driver -WorkDir $workDir -Stubs $Stubs -EnvVars $EnvVars
    }
}

Describe 'read_terraform_outputs' -Tag 'Unit' -Skip:(-not $script:ToolsPresent) {
    It 'Reads outputs when <Marker> is present' -ForEach @(
        @{ Marker = 'terraform.tfstate'; Create = 'touch tf/terraform.tfstate' }
        @{ Marker = '.terraform'; Create = 'mkdir -p tf/.terraform' }
    ) {
        $result = Invoke-CommonDriver -Stubs @{ terraform = "echo '{`"resource_group`":{`"value`":{}}}'" } -Lines @(
            'mkdir -p tf'
            $Create
            'read_terraform_outputs tf'
        )

        $result.ExitCode | Should -Be 0
        $result.StdOut | Should -Match '"resource_group"'
        $result.Calls | Should -Contain 'terraform output -json'
    }

    It 'Fails without local state or an initialized backend' {
        $result = Invoke-CommonDriver -Stubs @{ terraform = 'exit 0' } -Lines @(
            'mkdir -p tf'
            'read_terraform_outputs tf'
        )

        $result.ExitCode | Should -Be 1
        $result.StdErr | Should -Match 'no initialized backend'
        $result.Calls | Should -BeNullOrEmpty
    }
}

Describe 'connect_aks' -Tag 'Unit' -Skip:(-not $script:ToolsPresent) {
    It 'Fails before writing credentials when kubelogin is missing' {
        $result = Invoke-CommonDriver -Stubs @{ az = 'exit 0' } -Lines @(
            'mkdir -p empty-bin'
            'PATH="$PWD/empty-bin"'
            'connect_aks rg-test aks-test "$PWD/kube/config" aks-test'
        )

        $result.ExitCode | Should -Be 1
        $result.StdErr | Should -Match 'kubelogin is required'
        $result.Calls | Should -BeNullOrEmpty
    }

    It 'Converts the kubeconfig with Azure CLI credentials when kubelogin is present' {
        $result = Invoke-CommonDriver -Stubs @{ az = 'touch "$KUBECONFIG"'; kubelogin = 'exit 0' } -Lines @(
            'verify_kube_target() { :; }'
            'activate_kube_target() { :; }'
            'connect_aks rg-test aks-test "$PWD/kube/config" aks-test'
        )

        $result.ExitCode | Should -Be 0
        ($result.Calls -join "`n") | Should -Match '(?m)^kubelogin convert-kubeconfig --kubeconfig \S+/kube/config --context aks-test -l azurecli$'
    }
}

Describe 'kv_secret_or_tf_output' -Tag 'Unit' -Skip:(-not $script:ToolsPresent) {
    BeforeAll {
        $script:KvLines = @(
            'value=$(kv_secret_or_tf_output kv-test psql-admin-password "$TF_JSON" postgresql_admin_password.value "PostgreSQL admin password")'
            'printf "value=%s\n" "$value"'
        )
        $script:TfJson = '{"postgresql_admin_password":{"value":"tf-secret"}}'
    }

    It 'Returns the Key Vault secret when Key Vault is reachable' {
        $result = Invoke-CommonDriver -Stubs @{ az = 'echo kv-secret' } -EnvVars @{ TF_JSON = $script:TfJson } -Lines $script:KvLines

        $result.ExitCode | Should -Be 0
        $result.StdOut | Should -Match 'value=kv-secret'
    }

    It 'Falls back to the Terraform output when Key Vault is unreachable' {
        $result = Invoke-CommonDriver -Stubs @{ az = 'exit 1' } -EnvVars @{ TF_JSON = $script:TfJson } -Lines $script:KvLines

        $result.ExitCode | Should -Be 0
        $result.StdOut | Should -Match 'value=tf-secret'
        $result.StdErr | Should -Match 'falling back to terraform output for PostgreSQL admin password'
    }

    It 'Fails when Key Vault is unreachable and the Terraform output is absent' {
        $result = Invoke-CommonDriver -Stubs @{ az = 'exit 1' } -EnvVars @{ TF_JSON = '{}' } -Lines $script:KvLines

        $result.ExitCode | Should -Not -Be 0
        $result.StdErr | Should -Match 'PostgreSQL admin password not found in terraform outputs'
        $result.StdOut | Should -Not -Match 'value='
    }
}
