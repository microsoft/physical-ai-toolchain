---
title: Infrastructure as Code
description: Terraform configuration for Azure resources including AKS, Azure ML, storage, and OSMO backend services
author: Microsoft Robotics-AI Team
ms.date: 2026-12-05
ms.topic: how-to
keywords:
  - terraform
  - infrastructure
  - aks
---

Terraform configuration for the robotics reference architecture. Deploys Azure resources including AKS with GPU node pools, Azure ML workspace, storage, and OSMO backend services.

> [!NOTE]
> Complete configuration reference, architecture diagrams, and troubleshooting are in the [Infrastructure Deployment](../../docs/infrastructure/infrastructure.md) guide.

<!-- markdownlint-disable MD028 -->

> [!IMPORTANT]
> Private AKS clusters require VPN connectivity. Deploy [VPN Gateway](vpn/) before accessing cluster resources.

<!-- markdownlint-enable MD028 -->

## 🚀 Quick Start

```bash
cd infrastructure/terraform
source prerequisites/az-sub-init.sh
cp terraform.tfvars.example terraform.tfvars
terraform init && terraform apply
```

## ⚙️ AzureML network controls

Set `should_enable_aml_diagnostic_logs = true` in `terraform.tfvars` to create an AML workspace diagnostic setting that sends all AML resource logs to the platform Log Analytics workspace. The default is `false`.

Set `aml_managed_network_isolation_mode` explicitly for the AzureML workspace managed network. Allowed values are `Disabled`, `AllowInternetOutbound`, and `AllowOnlyApprovedOutbound`. This setting is independent from `should_enable_private_endpoint`, which still controls Azure private endpoints, private DNS zones, and related network topology.

Treat changes to `aml_managed_network_isolation_mode` as AzureML redeploy operations. AzureML does not support disabling managed network isolation after it is enabled, or switching between `AllowInternetOutbound` and `AllowOnlyApprovedOutbound` in place. Delete and recreate managed compute resources when enabling managed networking on an existing workspace; recreate the workspace for unsupported mode transitions.

```hcl
should_enable_aml_diagnostic_logs = true
aml_managed_network_isolation_mode = "AllowOnlyApprovedOutbound"
```

## 🔐 Non-interactive deployments and remote state

Local deployments with `az login` and local `terraform.tfstate` need none of the settings in this section. Use them when a pipeline deploys with a service principal or managed identity, including workload identity federation, and keeps state in a shared backend.

### Operator identity

By default, Terraform looks up the signed-in user through Microsoft Graph `/me` and grants that user Key Vault Secrets Officer, Storage Blob Data Contributor, Grafana Admin, and AKS RBAC Cluster Admin. Service principals and managed identities can't call `/me`, so either name the principal that should receive those roles or turn the assignments off:

```hcl
// Object ID of the deploying principal (or another operator)
operator_principal_id = "00000000-0000-0000-0000-000000000000"

// Or skip operator role assignments entirely
// should_add_current_user_key_vault_admin = false
// should_add_current_user_storage_blob    = false
// should_assign_cluster_admin             = false
```

Terraform skips the Graph lookup when `operator_principal_id` is set or when no operator role assignment is requested. Grafana Admin also uses the operator principal, so set `operator_principal_id` when `should_deploy_grafana` stays `true`.

### Remote state

Add a backend override file next to `main.tf`. Files named `*_override.tf` are gitignored, so local deployments keep using local state:

```hcl
// backend_override.tf
terraform {
  backend "azurerm" {}
}
```

Pass the backend settings at init time:

```bash
terraform init \
  -backend-config="resource_group_name=<state-resource-group>" \
  -backend-config="storage_account_name=<state-storage-account>" \
  -backend-config="container_name=tfstate" \
  -backend-config="key=<environment>.terraform.tfstate" \
  -backend-config="use_azuread_auth=true"
```

`use_azuread_auth = true` authenticates to the state container with Microsoft Entra ID instead of storage account keys; the deploying principal needs Storage Blob Data Contributor on that container. The backend uses the same credentials as the provider: the current Azure CLI session or `ARM_*` environment variables such as `ARM_USE_OIDC=true` for workload identity federation.

The scripts in [Cluster Setup](../setup/) read outputs from either local state or an initialized backend, so run `terraform init` in this directory first. They require `kubelogin` because the AKS cluster disables local accounts. When the deploy host can't reach Key Vault, `03-deploy-osmo.sh` falls back to the sensitive `osmo_admin_password`, `postgresql_admin_password`, and `redis_primary_key` outputs.

## 📖 Documentation

| Guide                                                                             | Description                                          |
|-----------------------------------------------------------------------------------|------------------------------------------------------|
| [Infrastructure Deployment](../../docs/infrastructure/infrastructure.md)          | Configuration, variables, and deployment walkthrough |
| [Infrastructure Reference](../../docs/infrastructure/infrastructure-reference.md) | Architecture, module structure, and troubleshooting  |
| [Terraform Reference](TERRAFORM.md)                                               | Auto-generated inputs, outputs, and resources        |

## ➡️ Next Step

Deploy [VPN Gateway](vpn/) or proceed to [Cluster Setup](../setup/).

<!-- markdownlint-disable MD036 -->
*🤖 Crafted with precision by ✨Copilot following brilliant human instruction,
then carefully refined by our team of discerning human reviewers.*
<!-- markdownlint-enable MD036 -->
