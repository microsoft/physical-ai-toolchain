// Platform module conditional resource tests
// Validates should_* boolean variables control resource creation correctly

mock_provider "azurerm" {}
mock_provider "azuread" {}
mock_provider "azapi" {}
mock_provider "random" {}

override_data {
  target = data.azurerm_client_config.current
  values = {
    tenant_id = "00000000-0000-0000-0000-000000000000"
  }
}

override_resource {
  target          = azurerm_machine_learning_workspace.main
  override_during = plan
  values = {
    id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-test-dev-001/providers/Microsoft.MachineLearningServices/workspaces/mlw-test-dev-001"
  }
}

variables {
  current_user_oid                   = "00000000-0000-0000-0000-000000000001"
  aml_managed_network_isolation_mode = "Disabled"
}

run "setup" {
  module {
    source = "./tests/setup"
  }
}

// ============================================================
// NAT Gateway Conditionals
// ============================================================

run "nat_gateway_enabled" {
  command = plan

  variables {
    resource_prefix           = run.setup.resource_prefix
    environment               = run.setup.environment
    instance                  = run.setup.instance
    location                  = run.setup.location
    resource_group            = run.setup.resource_group
    current_user_oid          = run.setup.current_user_oid
    should_enable_nat_gateway = true
  }

  assert {
    condition     = length(azurerm_nat_gateway.main) == 1
    error_message = "NAT Gateway should be created when enabled"
  }

  assert {
    condition     = length(azurerm_public_ip.nat_gateway) == 1
    error_message = "NAT Gateway public IP should be created when enabled"
  }

  assert {
    condition     = azurerm_subnet.main.default_outbound_access_enabled == false
    error_message = "Main subnet outbound access should be disabled when NAT Gateway is enabled"
  }
}

run "nat_gateway_disabled" {
  command = plan

  variables {
    resource_prefix           = run.setup.resource_prefix
    environment               = run.setup.environment
    instance                  = run.setup.instance
    location                  = run.setup.location
    resource_group            = run.setup.resource_group
    current_user_oid          = run.setup.current_user_oid
    should_enable_nat_gateway = false
  }

  assert {
    condition     = length(azurerm_nat_gateway.main) == 0
    error_message = "NAT Gateway should not be created when disabled"
  }

  assert {
    condition     = azurerm_subnet.main.default_outbound_access_enabled == true
    error_message = "Main subnet outbound access should be enabled when NAT Gateway is disabled"
  }
}

// ============================================================
// Private Endpoint Conditionals
// ============================================================

run "private_endpoints_enabled" {
  command = plan

  variables {
    resource_prefix                = run.setup.resource_prefix
    environment                    = run.setup.environment
    instance                       = run.setup.instance
    location                       = run.setup.location
    resource_group                 = run.setup.resource_group
    current_user_oid               = run.setup.current_user_oid
    should_enable_private_endpoint = true
  }

  assert {
    condition     = length(azurerm_subnet.private_endpoints) == 1
    error_message = "PE subnet should be created when PE is enabled"
  }

  assert {
    condition     = length(azurerm_private_endpoint.acr) == 1
    error_message = "ACR PE should be created when PE is enabled"
  }

  assert {
    condition     = length(azurerm_private_endpoint.key_vault) == 1
    error_message = "Key Vault PE should be created when PE is enabled"
  }

  assert {
    condition     = length(azurerm_private_endpoint.storage_blob) == 1
    error_message = "Storage blob PE should be created when PE is enabled"
  }

  assert {
    condition     = length(azurerm_private_endpoint.storage_file) == 1
    error_message = "Storage file PE should be created when PE is enabled"
  }

  assert {
    condition     = length(azurerm_private_endpoint.azureml_api) == 1
    error_message = "ML API PE should be created when PE is enabled"
  }

  assert {
    condition     = one(azurerm_private_endpoint.azureml_api[0].private_service_connection).private_connection_resource_id == azurerm_machine_learning_workspace.main.id
    error_message = "ML API PE should target the AzureML workspace"
  }
}

run "private_endpoints_disabled" {
  command = plan

  variables {
    resource_prefix                = run.setup.resource_prefix
    environment                    = run.setup.environment
    instance                       = run.setup.instance
    location                       = run.setup.location
    resource_group                 = run.setup.resource_group
    current_user_oid               = run.setup.current_user_oid
    should_enable_private_endpoint = false
  }

  assert {
    condition     = length(azurerm_subnet.private_endpoints) == 0
    error_message = "PE subnet should not be created when PE is disabled"
  }

  assert {
    condition     = length(azurerm_private_endpoint.acr) == 0
    error_message = "ACR PE should not exist when PE is disabled"
  }

  assert {
    condition     = length(azurerm_private_endpoint.key_vault) == 0
    error_message = "Key Vault PE should not exist when PE is disabled"
  }
}

// ============================================================
// Grafana Conditional
// ============================================================

run "grafana_enabled" {
  command = plan

  variables {
    resource_prefix       = run.setup.resource_prefix
    environment           = run.setup.environment
    instance              = run.setup.instance
    location              = run.setup.location
    resource_group        = run.setup.resource_group
    current_user_oid      = run.setup.current_user_oid
    should_deploy_grafana = true
  }

  assert {
    condition     = length(azurerm_dashboard_grafana.main) == 1
    error_message = "Grafana should be created when enabled"
  }
}

run "grafana_disabled" {
  command = plan

  variables {
    resource_prefix       = run.setup.resource_prefix
    environment           = run.setup.environment
    instance              = run.setup.instance
    location              = run.setup.location
    resource_group        = run.setup.resource_group
    current_user_oid      = run.setup.current_user_oid
    should_deploy_grafana = false
  }

  assert {
    condition     = length(azurerm_dashboard_grafana.main) == 0
    error_message = "Grafana should not be created when disabled"
  }
}

// ============================================================
// Monitor Workspace Conditional
// ============================================================

run "monitor_workspace_enabled" {
  command = plan

  variables {
    resource_prefix                 = run.setup.resource_prefix
    environment                     = run.setup.environment
    instance                        = run.setup.instance
    location                        = run.setup.location
    resource_group                  = run.setup.resource_group
    current_user_oid                = run.setup.current_user_oid
    should_deploy_monitor_workspace = true
  }

  assert {
    condition     = length(azurerm_monitor_workspace.main) == 1
    error_message = "Monitor workspace should be created when enabled"
  }
}

run "monitor_workspace_disabled" {
  command = plan

  variables {
    resource_prefix                 = run.setup.resource_prefix
    environment                     = run.setup.environment
    instance                        = run.setup.instance
    location                        = run.setup.location
    resource_group                  = run.setup.resource_group
    current_user_oid                = run.setup.current_user_oid
    should_deploy_monitor_workspace = false
  }

  assert {
    condition     = length(azurerm_monitor_workspace.main) == 0
    error_message = "Monitor workspace should not be created when disabled"
  }
}

// ============================================================
// DCE Conditional
// ============================================================

run "dce_enabled" {
  command = plan

  variables {
    resource_prefix   = run.setup.resource_prefix
    environment       = run.setup.environment
    instance          = run.setup.instance
    location          = run.setup.location
    resource_group    = run.setup.resource_group
    current_user_oid  = run.setup.current_user_oid
    should_deploy_dce = true
  }

  assert {
    condition     = length(azurerm_monitor_data_collection_endpoint.main) == 1
    error_message = "DCE should be created when enabled"
  }
}

run "dce_disabled" {
  command = plan

  variables {
    resource_prefix   = run.setup.resource_prefix
    environment       = run.setup.environment
    instance          = run.setup.instance
    location          = run.setup.location
    resource_group    = run.setup.resource_group
    current_user_oid  = run.setup.current_user_oid
    should_deploy_dce = false
  }

  assert {
    condition     = length(azurerm_monitor_data_collection_endpoint.main) == 0
    error_message = "DCE should not be created when disabled"
  }
}

// ============================================================
// AMPLS Conditional (requires PE to be on)
// ============================================================

run "ampls_with_pe" {
  command = plan

  variables {
    resource_prefix                = run.setup.resource_prefix
    environment                    = run.setup.environment
    instance                       = run.setup.instance
    location                       = run.setup.location
    resource_group                 = run.setup.resource_group
    current_user_oid               = run.setup.current_user_oid
    should_deploy_ampls            = true
    should_enable_private_endpoint = true
  }

  assert {
    condition     = length(azurerm_monitor_private_link_scope.main) == 1
    error_message = "AMPLS should be created when both AMPLS and PE are enabled"
  }
}

run "ampls_without_pe" {
  command = plan

  variables {
    resource_prefix                = run.setup.resource_prefix
    environment                    = run.setup.environment
    instance                       = run.setup.instance
    location                       = run.setup.location
    resource_group                 = run.setup.resource_group
    current_user_oid               = run.setup.current_user_oid
    should_deploy_ampls            = true
    should_enable_private_endpoint = false
  }

  assert {
    condition     = length(azurerm_monitor_private_link_scope.main) == 0
    error_message = "AMPLS should not be created when PE is disabled even if AMPLS flag is true"
  }
}

// AMPLS + DCE scoped service link
run "ampls_dce_pe_triple" {
  command = plan

  variables {
    resource_prefix                = run.setup.resource_prefix
    environment                    = run.setup.environment
    instance                       = run.setup.instance
    location                       = run.setup.location
    resource_group                 = run.setup.resource_group
    current_user_oid               = run.setup.current_user_oid
    should_deploy_ampls            = true
    should_deploy_dce              = true
    should_enable_private_endpoint = true
  }

  assert {
    condition     = length(azurerm_monitor_private_link_scoped_service.dce) == 1
    error_message = "DCE scoped service link should be created when AMPLS, DCE, and PE are all enabled"
  }
}

run "ampls_dce_pe_missing_dce" {
  command = plan

  variables {
    resource_prefix                = run.setup.resource_prefix
    environment                    = run.setup.environment
    instance                       = run.setup.instance
    location                       = run.setup.location
    resource_group                 = run.setup.resource_group
    current_user_oid               = run.setup.current_user_oid
    should_deploy_ampls            = true
    should_deploy_dce              = false
    should_enable_private_endpoint = true
  }

  assert {
    condition     = length(azurerm_monitor_private_link_scoped_service.dce) == 0
    error_message = "DCE scoped service link should not exist when DCE is disabled"
  }
}

// ============================================================
// PostgreSQL Conditional
// ============================================================

run "postgresql_enabled" {
  command = plan

  override_resource {
    target          = azurerm_private_dns_zone.postgresql[0]
    override_during = plan
    values = {
      id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-test-dev-001/providers/Microsoft.Network/privateDnsZones/privatelink.postgres.database.azure.com"
    }
  }

  variables {
    resource_prefix          = run.setup.resource_prefix
    environment              = run.setup.environment
    instance                 = run.setup.instance
    location                 = run.setup.location
    resource_group           = run.setup.resource_group
    current_user_oid         = run.setup.current_user_oid
    should_deploy_postgresql = true
  }

  assert {
    condition     = length(azurerm_postgresql_flexible_server.main) == 1
    error_message = "PostgreSQL should be created when enabled"
  }

  assert {
    condition     = length(random_password.postgresql) == 1
    error_message = "PostgreSQL random password should be created when PostgreSQL is enabled"
  }

  assert {
    condition     = azurerm_private_dns_zone_virtual_network_link.postgresql[0].private_dns_zone_id == azurerm_private_dns_zone.postgresql[0].id
    error_message = "PostgreSQL VNet link must reference its private DNS zone ID"
  }
}

run "postgresql_disabled" {
  command = plan

  variables {
    resource_prefix          = run.setup.resource_prefix
    environment              = run.setup.environment
    instance                 = run.setup.instance
    location                 = run.setup.location
    resource_group           = run.setup.resource_group
    current_user_oid         = run.setup.current_user_oid
    should_deploy_postgresql = false
  }

  assert {
    condition     = length(azurerm_postgresql_flexible_server.main) == 0
    error_message = "PostgreSQL should not be created when disabled"
  }
}

run "postgresql_pe" {
  command = plan

  variables {
    resource_prefix                = run.setup.resource_prefix
    environment                    = run.setup.environment
    instance                       = run.setup.instance
    location                       = run.setup.location
    resource_group                 = run.setup.resource_group
    current_user_oid               = run.setup.current_user_oid
    should_deploy_postgresql       = true
    should_enable_private_endpoint = true
  }

  assert {
    condition     = length(azurerm_private_endpoint.postgresql) == 1
    error_message = "PostgreSQL PE should be created when both PostgreSQL and PE are enabled"
  }
}

run "postgresql_no_pe" {
  command = plan

  variables {
    resource_prefix                = run.setup.resource_prefix
    environment                    = run.setup.environment
    instance                       = run.setup.instance
    location                       = run.setup.location
    resource_group                 = run.setup.resource_group
    current_user_oid               = run.setup.current_user_oid
    should_deploy_postgresql       = true
    should_enable_private_endpoint = false
  }

  assert {
    condition     = length(azurerm_private_endpoint.postgresql) == 0
    error_message = "PostgreSQL PE should not exist when PE is disabled"
  }
}

// ============================================================
// Redis Conditional
// ============================================================

run "redis_enabled" {
  command = plan

  variables {
    resource_prefix     = run.setup.resource_prefix
    environment         = run.setup.environment
    instance            = run.setup.instance
    location            = run.setup.location
    resource_group      = run.setup.resource_group
    current_user_oid    = run.setup.current_user_oid
    should_deploy_redis = true
  }

  assert {
    condition     = length(azurerm_managed_redis.main) == 1
    error_message = "Redis should be created when enabled"
  }

  assert {
    condition     = length(azapi_resource.redis_primary_key) == 1
    error_message = "Redis primary key secret should be created via ARM control plane (azapi_resource) when enabled"
  }

  assert {
    condition     = azapi_resource.redis_primary_key[0].type == "Microsoft.KeyVault/vaults/secrets@2025-05-01"
    error_message = "Redis primary key secret should use Microsoft.KeyVault/vaults/secrets@2025-05-01"
  }

  assert {
    condition     = azapi_resource.redis_primary_key[0].name == "redis-primary-key"
    error_message = "Redis primary key secret name should remain redis-primary-key"
  }

  assert {
    condition     = output.redis_secret_name == "redis-primary-key"
    error_message = "redis_secret_name output should expose redis-primary-key when Redis is enabled"
  }
}

run "redis_disabled" {
  command = plan

  variables {
    resource_prefix     = run.setup.resource_prefix
    environment         = run.setup.environment
    instance            = run.setup.instance
    location            = run.setup.location
    resource_group      = run.setup.resource_group
    current_user_oid    = run.setup.current_user_oid
    should_deploy_redis = false
  }

  assert {
    condition     = length(azurerm_managed_redis.main) == 0
    error_message = "Redis should not be created when disabled"
  }

  assert {
    condition     = length(azapi_resource.redis_primary_key) == 0
    error_message = "Redis primary key secret should not be created when Redis is disabled"
  }

  assert {
    condition     = output.redis_secret_name == null
    error_message = "redis_secret_name output should be null when Redis is disabled"
  }
}

run "redis_pe_dns" {
  command = plan

  override_resource {
    target          = azurerm_private_dns_zone.redis[0]
    override_during = plan
    values = {
      id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-test-dev-001/providers/Microsoft.Network/privateDnsZones/privatelink.redis.azure.net"
    }
  }

  variables {
    resource_prefix                = run.setup.resource_prefix
    environment                    = run.setup.environment
    instance                       = run.setup.instance
    location                       = run.setup.location
    resource_group                 = run.setup.resource_group
    current_user_oid               = run.setup.current_user_oid
    should_deploy_redis            = true
    should_enable_private_endpoint = true
  }

  assert {
    condition     = length(azurerm_private_dns_zone.redis) == 1
    error_message = "Redis DNS zone should be created when Redis and PE are enabled"
  }

  assert {
    condition     = length(azurerm_private_endpoint.redis) == 1
    error_message = "Redis PE should be created when Redis and PE are enabled"
  }

  assert {
    condition     = azurerm_private_dns_zone_virtual_network_link.redis[0].private_dns_zone_id == azurerm_private_dns_zone.redis[0].id
    error_message = "Redis VNet link must reference its private DNS zone ID"
  }
}

run "redis_no_pe" {
  command = plan

  variables {
    resource_prefix                = run.setup.resource_prefix
    environment                    = run.setup.environment
    instance                       = run.setup.instance
    location                       = run.setup.location
    resource_group                 = run.setup.resource_group
    current_user_oid               = run.setup.current_user_oid
    should_deploy_redis            = true
    should_enable_private_endpoint = false
  }

  assert {
    condition     = length(azurerm_private_dns_zone.redis) == 0
    error_message = "Redis DNS zone should not exist when PE is disabled"
  }
}

// ============================================================
// OSMO Identity Conditional
// ============================================================

run "osmo_identity_enabled" {
  command = plan

  variables {
    resource_prefix             = run.setup.resource_prefix
    environment                 = run.setup.environment
    instance                    = run.setup.instance
    location                    = run.setup.location
    resource_group              = run.setup.resource_group
    current_user_oid            = run.setup.current_user_oid
    should_enable_osmo_identity = true
  }

  assert {
    condition     = length(azurerm_user_assigned_identity.osmo) == 1
    error_message = "OSMO identity should be created when enabled"
  }

  assert {
    condition     = length(azurerm_role_assignment.osmo_storage_blob_contributor) == 1
    error_message = "OSMO storage blob role assignment should be created when OSMO identity is enabled"
  }

  assert {
    condition     = length(azurerm_role_assignment.osmo_acr_pull) == 1
    error_message = "OSMO ACR pull role assignment should be created when OSMO identity is enabled"
  }

  assert {
    condition     = length(azurerm_role_assignment.osmo_kv_secrets_user) == 1
    error_message = "OSMO KV secrets user role assignment should be created when OSMO identity is enabled"
  }

  assert {
    condition     = azurerm_role_assignment.osmo_ml_data_scientist[0].scope == azurerm_machine_learning_workspace.main.id
    error_message = "OSMO AzureML role assignment should target the AzureML workspace"
  }
}

run "osmo_identity_disabled" {
  command = plan

  variables {
    resource_prefix             = run.setup.resource_prefix
    environment                 = run.setup.environment
    instance                    = run.setup.instance
    location                    = run.setup.location
    resource_group              = run.setup.resource_group
    current_user_oid            = run.setup.current_user_oid
    should_enable_osmo_identity = false
  }

  assert {
    condition     = length(azurerm_user_assigned_identity.osmo) == 0
    error_message = "OSMO identity should not be created when disabled"
  }
}

// ============================================================
// AML Diagnostic Logs Conditional
// ============================================================

run "aml_diagnostic_logs_enabled" {
  command = plan

  variables {
    resource_prefix                   = run.setup.resource_prefix
    environment                       = run.setup.environment
    instance                          = run.setup.instance
    location                          = run.setup.location
    resource_group                    = run.setup.resource_group
    current_user_oid                  = run.setup.current_user_oid
    should_enable_aml_diagnostic_logs = true
  }

  assert {
    condition     = length(azurerm_monitor_diagnostic_setting.ml_workspace_logs) == 1
    error_message = "AML diagnostic setting should be created when enabled"
  }

  assert {
    condition     = azurerm_monitor_diagnostic_setting.ml_workspace_logs[0].name == "diag-mlw-${run.setup.resource_prefix}-${run.setup.environment}-${run.setup.instance}"
    error_message = "AML diagnostic setting should use the standard diagnostic setting name"
  }

  assert {
    condition     = one(azurerm_monitor_diagnostic_setting.ml_workspace_logs[0].enabled_log).category_group == "allLogs"
    error_message = "AML diagnostic setting should enable all AML log categories"
  }

  assert {
    condition     = azurerm_monitor_diagnostic_setting.ml_workspace_logs[0].target_resource_id == azurerm_machine_learning_workspace.main.id
    error_message = "AML diagnostic setting should target the AzureML workspace"
  }
}

run "aml_diagnostic_logs_disabled" {
  command = plan

  variables {
    resource_prefix                   = run.setup.resource_prefix
    environment                       = run.setup.environment
    instance                          = run.setup.instance
    location                          = run.setup.location
    resource_group                    = run.setup.resource_group
    current_user_oid                  = run.setup.current_user_oid
    should_enable_aml_diagnostic_logs = false
  }

  assert {
    condition     = length(azurerm_monitor_diagnostic_setting.ml_workspace_logs) == 0
    error_message = "AML diagnostic setting should not be created when disabled"
  }
}

// ============================================================
// AML Compute Conditional
// ============================================================

run "aml_compute_one_cluster" {
  command = plan

  variables {
    resource_prefix  = run.setup.resource_prefix
    environment      = run.setup.environment
    instance         = run.setup.instance
    location         = run.setup.location
    resource_group   = run.setup.resource_group
    current_user_oid = run.setup.current_user_oid
    aml_compute_clusters = {
      gpu-cluster = {
        vm_size               = "Standard_NC4as_T4_v3"
        vm_priority           = "LowPriority"
        min_node_count        = 0
        max_node_count        = 1
        scale_down_after_idle = "PT5M"
      }
    }
  }

  assert {
    condition     = length(azurerm_machine_learning_compute_cluster.gpu) == 1
    error_message = "AML compute cluster map should create one cluster"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].name == "gpu-cluster"
    error_message = "AML compute cluster should use the configured map key as its name"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].vm_size == "Standard_NC4as_T4_v3"
    error_message = "AML compute cluster should use the configured VM size"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].vm_priority == "LowPriority"
    error_message = "AML compute cluster should use the configured VM priority"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].node_public_ip_enabled == false
    error_message = "AML compute cluster should disable node public IPs by default"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].ssh_public_access_enabled == false
    error_message = "AML compute cluster should disable SSH public access by default"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].identity[0].type == "UserAssigned"
    error_message = "AML compute cluster should default to the platform user-assigned identity"
  }

  assert {
    condition     = length(azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].identity[0].identity_ids) == 1
    error_message = "AML compute cluster should attach one platform user-assigned identity"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].location == run.setup.location
    error_message = "AML compute cluster should inherit the workspace location when cluster location is omitted"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].machine_learning_workspace_id == azurerm_machine_learning_workspace.main.id
    error_message = "AML compute cluster should target the AzureML workspace"
  }
}

run "aml_compute_empty_map" {
  command = plan

  variables {
    resource_prefix      = run.setup.resource_prefix
    environment          = run.setup.environment
    instance             = run.setup.instance
    location             = run.setup.location
    resource_group       = run.setup.resource_group
    current_user_oid     = run.setup.current_user_oid
    aml_compute_clusters = {}
  }

  assert {
    condition     = length(azurerm_machine_learning_compute_cluster.gpu) == 0
    error_message = "AML compute cluster map should create no clusters when empty"
  }
}

run "aml_compute_multiple_clusters" {
  command = plan

  variables {
    resource_prefix  = run.setup.resource_prefix
    environment      = run.setup.environment
    instance         = run.setup.instance
    location         = run.setup.location
    resource_group   = run.setup.resource_group
    current_user_oid = run.setup.current_user_oid
    aml_compute_clusters = {
      gpu-training = {
        vm_size               = "Standard_NC4as_T4_v3"
        vm_priority           = "LowPriority"
        min_node_count        = 0
        max_node_count        = 2
        scale_down_after_idle = "PT5M"
      }
      gpu-eval = {
        vm_size               = "Standard_NC8as_T4_v3"
        vm_priority           = "Dedicated"
        min_node_count        = 1
        max_node_count        = 3
        scale_down_after_idle = "PT10M"
      }
    }
  }

  assert {
    condition     = length(azurerm_machine_learning_compute_cluster.gpu) == 2
    error_message = "AML compute cluster map should create one resource per configured cluster"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-training"].name == "gpu-training"
    error_message = "AML compute should create the gpu-training cluster"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-eval"].name == "gpu-eval"
    error_message = "AML compute should create the gpu-eval cluster"
  }
}

run "aml_compute_system_assigned_with_location_override" {
  command = plan

  variables {
    resource_prefix  = run.setup.resource_prefix
    environment      = run.setup.environment
    instance         = run.setup.instance
    location         = run.setup.location
    resource_group   = run.setup.resource_group
    current_user_oid = run.setup.current_user_oid
    aml_compute_clusters = {
      gpu-cluster = {
        vm_size                   = "Standard_NC4as_T4_v3"
        vm_priority               = "LowPriority"
        min_node_count            = 0
        max_node_count            = 1
        scale_down_after_idle     = "PT5M"
        identity_type             = "SystemAssigned"
        node_public_ip_enabled    = true
        ssh_public_access_enabled = false
        location                  = "eastus"
      }
    }
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].identity[0].type == "SystemAssigned"
    error_message = "AML compute cluster should allow overriding identity type to system-assigned"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].identity[0].identity_ids == null
    error_message = "AML compute cluster should not attach user-assigned identity IDs when system-assigned identity is selected"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].node_public_ip_enabled == true
    error_message = "AML compute cluster should allow enabling node public IPs independently"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].ssh_public_access_enabled == false
    error_message = "AML compute cluster should keep SSH public access disabled when only node public IPs are enabled"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].location == "eastus"
    error_message = "AML compute cluster should allow overriding the cluster location"
  }
}

run "aml_compute_ssh_public_access_override" {
  command = plan

  variables {
    resource_prefix  = run.setup.resource_prefix
    environment      = run.setup.environment
    instance         = run.setup.instance
    location         = run.setup.location
    resource_group   = run.setup.resource_group
    current_user_oid = run.setup.current_user_oid
    aml_compute_clusters = {
      gpu-cluster = {
        vm_size                   = "Standard_NC4as_T4_v3"
        vm_priority               = "LowPriority"
        min_node_count            = 0
        max_node_count            = 1
        scale_down_after_idle     = "PT5M"
        node_public_ip_enabled    = false
        ssh_public_access_enabled = true
      }
    }
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].node_public_ip_enabled == false
    error_message = "AML compute cluster should keep node public IPs disabled when only SSH public access is enabled"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].ssh_public_access_enabled == true
    error_message = "AML compute cluster should allow enabling SSH public access independently"
  }
}

run "aml_compute_disabled_managed_network_uses_custom_subnet" {
  command = plan

  variables {
    resource_prefix                    = run.setup.resource_prefix
    environment                        = run.setup.environment
    instance                           = run.setup.instance
    location                           = run.setup.location
    resource_group                     = run.setup.resource_group
    current_user_oid                   = run.setup.current_user_oid
    aml_managed_network_isolation_mode = "Disabled"
    aml_compute_clusters = {
      gpu-cluster = {
        vm_size               = "Standard_NC4as_T4_v3"
        vm_priority           = "LowPriority"
        min_node_count        = 0
        max_node_count        = 1
        scale_down_after_idle = "PT5M"
        subnet_id             = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-test/providers/Microsoft.Network/virtualNetworks/vnet-test/subnets/snet-aml"
      }
    }
  }

  assert {
    condition     = one(azurerm_machine_learning_workspace.main.managed_network).isolation_mode == "Disabled"
    error_message = "AML workspace managed network isolation mode should be disabled"
  }

  assert {
    condition     = length(azurerm_machine_learning_compute_cluster.gpu) == 1
    error_message = "AML compute should be created when managed network isolation is disabled and a custom subnet is configured"
  }

  assert {
    condition     = azurerm_machine_learning_compute_cluster.gpu["gpu-cluster"].subnet_resource_id == "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-test/providers/Microsoft.Network/virtualNetworks/vnet-test/subnets/snet-aml"
    error_message = "AML compute should use the configured custom subnet when managed network isolation is disabled"
  }
}

run "aml_compute_managed_network_without_custom_subnet" {
  command = plan

  variables {
    resource_prefix                    = run.setup.resource_prefix
    environment                        = run.setup.environment
    instance                           = run.setup.instance
    location                           = run.setup.location
    resource_group                     = run.setup.resource_group
    current_user_oid                   = run.setup.current_user_oid
    aml_managed_network_isolation_mode = "AllowOnlyApprovedOutbound"
    aml_compute_clusters = {
      gpu-cluster = {
        vm_size               = "Standard_NC4as_T4_v3"
        vm_priority           = "LowPriority"
        min_node_count        = 0
        max_node_count        = 1
        scale_down_after_idle = "PT5M"
        subnet_id             = null
      }
    }
  }

  assert {
    condition     = one(azurerm_machine_learning_workspace.main.managed_network).isolation_mode == "AllowOnlyApprovedOutbound"
    error_message = "AML workspace should use the configured managed network isolation mode"
  }

  assert {
    condition     = length(azurerm_machine_learning_compute_cluster.gpu) == 1
    error_message = "AML compute should be created when managed network isolation is enabled"
  }

  assert {
    condition     = local.should_attach_aml_compute_to_customer_subnet == false
    error_message = "AML compute should not attach to a customer subnet when managed network isolation is enabled"
  }
}

run "aml_workspace_allow_internet_outbound" {
  command = plan

  variables {
    resource_prefix                    = run.setup.resource_prefix
    environment                        = run.setup.environment
    instance                           = run.setup.instance
    location                           = run.setup.location
    resource_group                     = run.setup.resource_group
    current_user_oid                   = run.setup.current_user_oid
    aml_managed_network_isolation_mode = "AllowInternetOutbound"
  }

  assert {
    condition     = one(azurerm_machine_learning_workspace.main.managed_network).isolation_mode == "AllowInternetOutbound"
    error_message = "AML workspace should use internet outbound managed network isolation when configured"
  }
}

// ============================================================
// Data Lake Storage Conditionals
// ============================================================

run "data_lake_enabled" {
  command = plan

  variables {
    resource_prefix                 = run.setup.resource_prefix
    environment                     = run.setup.environment
    instance                        = run.setup.instance
    location                        = run.setup.location
    resource_group                  = run.setup.resource_group
    current_user_oid                = run.setup.current_user_oid
    should_create_data_lake_storage = true
  }

  assert {
    condition     = length(azurerm_storage_account.data_lake) == 1
    error_message = "Data lake storage account should be created when enabled"
  }

  assert {
    condition     = length(azurerm_storage_container.datasets) == 1
    error_message = "Datasets container should be created when data lake is enabled"
  }

  assert {
    condition     = length(azurerm_storage_container.models) == 1
    error_message = "Models container should be created when data lake is enabled"
  }

  assert {
    condition     = length(azurerm_storage_container.evaluation) == 1
    error_message = "Evaluation container should be created when data lake is enabled"
  }

  assert {
    condition     = length(azurerm_storage_management_policy.data_lake) == 1
    error_message = "Data lake lifecycle policy should be created when data lake is enabled"
  }
}

run "data_lake_disabled" {
  command = plan

  variables {
    resource_prefix                 = run.setup.resource_prefix
    environment                     = run.setup.environment
    instance                        = run.setup.instance
    location                        = run.setup.location
    resource_group                  = run.setup.resource_group
    current_user_oid                = run.setup.current_user_oid
    should_create_data_lake_storage = false
  }

  assert {
    condition     = length(azurerm_storage_account.data_lake) == 0
    error_message = "Data lake storage account should not be created when disabled"
  }

  assert {
    condition     = length(azurerm_storage_container.datasets) == 0
    error_message = "Datasets container should not exist when data lake is disabled"
  }

  assert {
    condition     = length(azurerm_storage_container.models) == 0
    error_message = "Models container should not exist when data lake is disabled"
  }

  assert {
    condition     = length(azurerm_storage_container.evaluation) == 0
    error_message = "Evaluation container should not exist when data lake is disabled"
  }
}
