/**
 * # Robotics Blueprint Variables
 *
 * Input variables for robotics infrastructure deployment.
 * Variables are organized by functional grouping with required variables first.
 */

/*
 * Core Variables - Required
 */

variable "environment" {
  type        = string
  description = "Environment for all resources in this module: dev, test, or prod"
}

variable "location" {
  type        = string
  description = "Location for all resources in this module"
}

variable "resource_prefix" {
  type        = string
  description = "Prefix for all resources in this module"

  validation {
    condition     = can(regex("^[a-z0-9]+$", var.resource_prefix))
    error_message = "resource_prefix must contain only lowercase letters and digits."
  }

  validation {
    condition     = length("st${var.resource_prefix}${var.environment}${var.instance}") <= 24
    error_message = "resource_prefix is too long for the primary storage-account name."
  }

  validation {
    condition     = !var.should_create_data_lake_storage || length("stdl${var.resource_prefix}${var.environment}${var.instance}") <= 24
    error_message = "resource_prefix is too long for the data-lake storage-account name."
  }
}

/*
 * Core Variables - Optional
 */

variable "instance" {
  type        = string
  description = "Instance identifier for naming resources: 001, 002, etc"
  default     = "001"
}

variable "tags" {
  type        = map(string)
  description = "Tags to apply to all resources"
  default     = {}
}

/*
 * Infrastructure Creation Flags - Optional
 */

variable "should_create_resource_group" {
  type        = bool
  description = "Whether to create the resource group for the robotics infrastructure"
  default     = true
}

variable "should_add_current_user_key_vault_admin" {
  type        = bool
  description = "Whether to add the current user as Key Vault Secrets Officer"
  default     = true
}

variable "should_add_current_user_storage_blob" {
  type        = bool
  description = "Whether to add the current user as Storage Blob Data Contributor"
  default     = true
}

variable "should_assign_cluster_admin" {
  type        = bool
  description = "Whether to assign Azure Kubernetes Service RBAC Cluster Admin on the AKS cluster to the operator principal"
  default     = true
}

variable "operator_principal_id" {
  type        = string
  description = "Object ID of the principal that receives operator role assignments (Key Vault, storage, Grafana, AKS cluster admin). When null, the signed-in user is resolved through Microsoft Graph /me. Set this for non-interactive service principal or managed identity deployments"
  default     = null

  validation {
    condition     = var.operator_principal_id == null || can(regex("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", var.operator_principal_id))
    error_message = "operator_principal_id must be null or a UUID object ID."
  }
}

variable "should_enable_purge_protection" {
  type        = bool
  description = "Whether to enable purge protection on Key Vault. Set to false for dev/test to allow easy cleanup. WARNING: Once enabled, purge protection cannot be disabled"
  default     = false
}

/*
 * Storage Lifecycle Management
 */

variable "should_create_data_lake_storage" {
  type        = bool
  description = "Whether to create a dedicated ADLS Gen2 storage account with hierarchical namespace for domain data (datasets, model checkpoints)"
  default     = false
}

variable "should_enable_raw_bags_lifecycle_policy" {
  type        = bool
  description = "Whether to enable lifecycle policy for raw ROS bags (auto-delete after retention period)"
  default     = true
}

variable "raw_bags_retention_days" {
  type        = number
  description = "Number of days to retain raw ROS bags before automatic deletion. Set to -1 to disable deletion"
  default     = 30

  validation {
    condition     = var.raw_bags_retention_days == -1 || (var.raw_bags_retention_days >= 0 && var.raw_bags_retention_days <= 99999)
    error_message = "raw_bags_retention_days must be -1 (disabled) or between 0 and 99999"
  }
}

variable "should_enable_converted_datasets_lifecycle_policy" {
  type        = bool
  description = "Whether to enable lifecycle policy for converted LeRobot datasets (auto-tier to cool storage)"
  default     = true
}

variable "converted_datasets_cool_tier_days" {
  type        = number
  description = "Number of days before tiering converted datasets to cool storage. Set to -1 to disable tiering"
  default     = 90

  validation {
    condition     = var.converted_datasets_cool_tier_days == -1 || (var.converted_datasets_cool_tier_days >= 0 && var.converted_datasets_cool_tier_days <= 99999)
    error_message = "converted_datasets_cool_tier_days must be -1 (disabled) or between 0 and 99999"
  }
}

variable "should_enable_reports_lifecycle_policy" {
  type        = bool
  description = "Whether to enable lifecycle policy for validation reports (auto-tier to cool then archive)"
  default     = true
}

variable "reports_cool_tier_days" {
  type        = number
  description = "Number of days before tiering validation reports to cool storage"
  default     = 30

  validation {
    condition     = var.reports_cool_tier_days >= 0 && var.reports_cool_tier_days <= 99999
    error_message = "reports_cool_tier_days must be between 0 and 99999"
  }
}

variable "reports_archive_tier_days" {
  type        = number
  description = "Number of days before tiering validation reports to archive storage. Must be greater than reports_cool_tier_days"
  default     = 180

  validation {
    condition     = var.reports_archive_tier_days >= 0 && var.reports_archive_tier_days <= 99999
    error_message = "reports_archive_tier_days must be between 0 and 99999"
  }
}

/*
 * PostgreSQL Configuration
 */

variable "should_deploy_postgresql" {
  type        = bool
  description = "Whether to deploy PostgreSQL Flexible Server component"
  default     = true
}

variable "postgresql_databases" {
  type = map(object({
    collation = string
    charset   = string
  }))
  description = "Map of databases to create with collation and charset"
  default = {
    osmo = {
      collation = "en_US.utf8"
      charset   = "utf8"
    }
  }
}

variable "postgresql_location" {
  type        = string
  description = "Location for PostgreSQL Flexible Server. Defaults to the main location. Set to a different region when PostgreSQL provisioning is restricted in the primary location"
  default     = null
}

variable "postgresql_sku_name" {
  type        = string
  description = "SKU name for PostgreSQL server"
  default     = "GP_Standard_D2s_v3"
}

variable "postgresql_storage_mb" {
  type        = number
  description = "Storage size in megabytes for PostgreSQL"
  default     = 32768
}

variable "postgresql_version" {
  type        = string
  description = "PostgreSQL server version"
  default     = "16"
}

variable "postgresql_zone" {
  type        = string
  description = "Primary availability zone for PostgreSQL. Set to null for Azure auto-selection"
  default     = null
}

variable "postgresql_high_availability" {
  type = object({
    should_enable             = bool
    standby_availability_zone = optional(string)
  })
  description = "PostgreSQL high availability configuration. Set should_enable=false to deploy without HA"
  default = {
    should_enable             = false
    standby_availability_zone = null
  }
}

/*
 * Azure Managed Redis Configuration - Optional
 */

variable "should_deploy_redis" {
  type        = bool
  description = "Whether to deploy Azure Managed Redis component"
  default     = true
}

variable "redis_sku_name" {
  type        = string
  description = "SKU name for Azure Managed Redis cache. Format: {Tier}_{Size} (e.g., Balanced_B10, Memory_M20, Compute_X10)"
  default     = "Balanced_B10"
}

variable "redis_clustering_policy" {
  type        = string
  description = "Clustering policy for Redis cache (OSSCluster or EnterpriseCluster). EnterpriseCluster recommended for clients that don't support Redis Cluster MOVED redirects"
  default     = "EnterpriseCluster"

  validation {
    condition     = contains(["OSSCluster", "EnterpriseCluster"], var.redis_clustering_policy)
    error_message = "Clustering policy must be either OSSCluster or EnterpriseCluster."
  }
}

variable "should_enable_redis_high_availability" {
  type        = bool
  description = "Enable high availability for Redis. Increases cost but provides zone redundancy"
  default     = false
}

/*
 * OSMO Workload Identity Configuration
 */

variable "osmo_config" {
  description = "OSMO configuration including workload identity and secret settings"
  type = object({
    should_enable_identity   = bool
    should_federate_identity = bool
    should_create_secret     = bool
    control_plane_namespace  = string
    operator_namespace       = string
    workflows_namespace      = string
  })
  default = {
    should_enable_identity   = true
    should_federate_identity = true
    should_create_secret     = true
    control_plane_namespace  = "osmo-control-plane"
    operator_namespace       = "osmo-operator"
    workflows_namespace      = "osmo-workflows"
  }
}

/*
 * Resource Name Overrides - Optional
 */

variable "resource_group_name" {
  type        = string
  description = "Existing resource group name containing foundational and ML resources (Otherwise 'rg-{resource_prefix}-{environment}-{instance}')"
  default     = null
}

/*
 * Networking Configuration - Optional
 */

variable "should_enable_nat_gateway" {
  type        = bool
  description = "Whether to deploy NAT Gateway for explicit outbound connectivity. When true, subnets use NAT Gateway; when false, subnets use Azure default outbound access"
  default     = true
}

// WARNING: Changing zones on an existing deployment forces replacement of both the
// NAT Gateway and its Public IP. This causes a brief outbound connectivity interruption
// while Azure provisions new resources. Plan changes during a maintenance window.
variable "nat_gateway_zones" {
  type        = list(string)
  description = "Availability zones for NAT Gateway and its public IP. Set to [\"1\"] in regions with AZ support. Leave empty for regions without AZ support (e.g. westus)"
  default     = ["1"]

  validation {
    condition     = alltrue([for z in var.nat_gateway_zones : contains(["1", "2", "3"], z)])
    error_message = "Each zone must be \"1\", \"2\", or \"3\""
  }

  validation {
    condition     = length(var.nat_gateway_zones) == length(distinct(var.nat_gateway_zones))
    error_message = "nat_gateway_zones must not contain duplicates"
  }
}

variable "should_create_vm_subnet" {
  type        = bool
  description = "Whether to create a dedicated subnet for virtual machines in the platform virtual network"
  default     = false
}

variable "virtual_network_config" {
  type = object({
    address_space                  = string
    subnet_address_prefix          = string
    subnet_address_prefix_vm       = optional(string, "10.0.4.0/24")
    subnet_address_prefix_pe       = optional(string, "10.0.2.0/24")
    subnet_address_prefix_resolver = optional(string, "10.0.9.0/28")
  })
  description = "Configuration for the virtual network including address space and subnet prefixes. PE subnet prefix is required when private endpoints are enabled. Resolver subnet enables DNS resolution for VPN clients and on-premises networks"
  default = {
    address_space                  = "10.0.0.0/16"
    subnet_address_prefix          = "10.0.1.0/24"
    subnet_address_prefix_vm       = "10.0.4.0/24"
    subnet_address_prefix_pe       = "10.0.2.0/24"
    subnet_address_prefix_resolver = "10.0.9.0/28"
  }
  validation {
    condition = (
      can(cidrhost(var.virtual_network_config.address_space, 0)) &&
      can(cidrhost(var.virtual_network_config.subnet_address_prefix, 0)) &&
      can(cidrhost(var.virtual_network_config.subnet_address_prefix_vm, 0))
    )
    error_message = "address_space, subnet_address_prefix, and subnet_address_prefix_vm must be valid CIDR blocks."
  }
}

variable "subnet_address_prefixes_aks" {
  type        = list(string)
  description = "Address prefixes for the AKS subnet"
  default     = ["10.0.5.0/24"]
}

variable "subnet_address_prefixes_aks_pod" {
  type        = list(string)
  description = "Address prefixes for the AKS pod subnet"
  default     = ["10.0.6.0/24"]
}

/*
 * AKS System Node Pool Configuration - Optional
 */

variable "system_node_pool_vm_size" {
  type        = string
  description = "VM size for the AKS system node pool"
  default     = "Standard_D8ds_v5"
}

variable "system_node_pool_node_count" {
  type        = number
  description = "Number of nodes for the AKS system node pool"
  default     = 1
}

variable "should_enable_system_node_pool_auto_scaling" {
  type        = bool
  description = "Enable auto-scaling for the AKS system node pool"
  default     = false
}

variable "system_node_pool_min_count" {
  type        = number
  description = "Minimum node count for AKS system node pool when auto-scaling is enabled (0-1000)"
  default     = null
}

variable "system_node_pool_max_count" {
  type        = number
  description = "Maximum node count for AKS system node pool when auto-scaling is enabled (0-1000)"
  default     = null
}

variable "system_node_pool_zones" {
  type        = list(string)
  description = "Availability zones for AKS system node pool. Set to null or empty for regional deployment (no zone constraint)"
  default     = null
}

/*
 * GPU Node Pool Configuration - Optional
 */

variable "node_pools" {
  type = map(object({
    node_count                 = optional(number, null)
    vm_size                    = string
    subnet_address_prefixes    = optional(list(string), [])
    subnet_pool_key            = optional(string, null)
    node_taints                = optional(list(string), [])
    node_labels                = optional(map(string), {})
    should_enable_auto_scaling = optional(bool, false)
    min_count                  = optional(number, null)
    max_count                  = optional(number, null)
    priority                   = optional(string, "Regular")
    zones                      = optional(list(string), null)
    eviction_policy            = optional(string, "Deallocate")
    gpu_driver                 = optional(string, null)
    undrainable_node_behavior  = optional(string, null)
    max_surge                  = optional(string, null)
    max_unavailable            = optional(string, null)
    os_sku                     = optional(string, null)
  }))
  description = "Additional node pools for the AKS cluster. Map key is used as the node pool name. Each entry either owns a subnet through subnet_address_prefixes or shares another entry's subnet through subnet_pool_key. Non-Spot entries can set undrainable_node_behavior (Cordon or Schedule) and one of max_surge or max_unavailable; max_surge defaults to 10% when neither is set. os_sku pins the node OS (Ubuntu, Ubuntu2204, Ubuntu2404, AzureLinux, or AzureLinux3); null keeps the AKS default for the Kubernetes version. Note: Pod subnets are not used with Azure CNI Overlay mode"
  default = {
    gpu = {
      vm_size                    = "Standard_NV36ads_A10_v5"
      subnet_address_prefixes    = ["10.0.7.0/24"]
      node_taints                = ["nvidia.com/gpu:NoSchedule", "kubernetes.azure.com/scalesetpriority=spot:NoSchedule"]
      gpu_driver                 = "Install"
      priority                   = "Spot"
      should_enable_auto_scaling = true
      min_count                  = 1
      max_count                  = 1
      zones                      = []
      eviction_policy            = "Delete"
    }
  }
}

/*
 * Private Endpoints Configuration - Optional
 */

variable "should_enable_private_endpoint" {
  type        = bool
  description = "Whether to enable private endpoints across resources for secure connectivity"
  default     = true
}

variable "should_enable_private_aks_cluster" {
  type        = bool
  description = "Whether the AKS cluster API endpoint is private. When true, requires VPN for kubectl access. Can be set independently from should_enable_private_endpoint to allow private Azure services with a public AKS control plane."
  default     = true
}

/*
 *  Public Network Access Configuration - Optional
 */

variable "should_enable_public_network_access" {
  type        = bool
  description = "Whether to enable public network access on platform resources: ACR, Azure ML workspace, Key Vault, storage accounts, PostgreSQL, Redis, Log Analytics, Application Insights, Grafana, Monitor workspace, and data collection endpoint. public_network_access_overrides can change individual resources"
  default     = true
}

variable "public_network_access_overrides" {
  type        = map(bool)
  description = "Per-resource public network access that overrides should_enable_public_network_access. Keys: acr, azureml_workspace, key_vault, storage_account, data_lake_storage_account, postgresql, redis, log_analytics, application_insights, grafana, monitor_workspace, data_collection_endpoint"
  default     = {}
}

variable "should_enable_storage_shared_access_key" {
  type        = bool
  description = "Whether to enable Shared Key (SAS token) authorization for the storage account. When false, all requests must use Azure AD authentication (RBAC)"
  default     = false
}

variable "should_enable_microsoft_defender" {
  type        = bool
  description = "Whether to enable Microsoft Defender for Containers on the AKS cluster"
  default     = false
}

variable "aks_sku_tier" {
  type        = string
  description = "AKS cluster SKU tier: Free, Standard, or Premium. AKS long-term support requires Premium"
  default     = "Standard"
}

variable "aks_support_plan" {
  type        = string
  description = "AKS support plan: KubernetesOfficial or AKSLongTermSupport. AKSLongTermSupport requires aks_sku_tier = Premium and keeps a Kubernetes version supported after community support ends"
  default     = "KubernetesOfficial"
}

variable "aks_auto_scaler_profile" {
  type = object({
    expander               = optional(string)
    new_pod_scale_up_delay = optional(string)
  })
  description = "Optional AKS cluster autoscaler settings. expander: least-waste, most-pods, priority, or random. new_pod_scale_up_delay: how old a pending pod must be before it can trigger a scale-up, in whole seconds such as 0s, 120s, or 600s (AKS rejects other units). Null leaves the cluster's autoscaler profile unchanged"
  default     = null
}

/*
 * Observability Feature Flags - Optional
 */

variable "should_deploy_grafana" {
  type        = bool
  description = "Whether to deploy Azure Managed Grafana dashboard"
  default     = true
}

variable "grafana_major_version" {
  type        = string
  description = "Azure Managed Grafana major version. Only \"12\" is valid for the Standard SKU with the current azurerm provider."
  default     = "12"

  validation {
    condition     = contains(["12"], var.grafana_major_version)
    error_message = "grafana_major_version must be \"12\" (the only version valid for the Grafana Standard SKU with the current azurerm provider)."
  }
}

variable "should_deploy_monitor_workspace" {
  type        = bool
  description = "Whether to deploy Azure Monitor Workspace for Prometheus metrics"
  default     = true
}

variable "should_deploy_ampls" {
  type        = bool
  description = "Whether to deploy Azure Monitor Private Link Scope and its private endpoint"
  default     = true
}

variable "should_deploy_dce" {
  type        = bool
  description = "Whether to deploy Data Collection Endpoint for observability"
  default     = true
}

/*
 * AzureML Compute Configuration - Optional
 */

variable "should_deploy_aks" {
  type        = bool
  description = "Whether to deploy AKS cluster (SiL module). Set to false for AzureML managed compute only"
  default     = true
}

variable "should_enable_aml_diagnostic_logs" {
  type        = bool
  description = "Whether to enable AML workspace diagnostic logs in Log Analytics"
  default     = false
}

variable "aml_managed_network_isolation_mode" {
  type        = string
  description = "AzureML workspace managed network isolation mode. This is independent from should_enable_private_endpoint and governs the AzureML workspace managed network only"
  default     = "AllowOnlyApprovedOutbound"

  validation {
    condition     = contains(["Disabled", "AllowInternetOutbound", "AllowOnlyApprovedOutbound"], var.aml_managed_network_isolation_mode)
    error_message = "aml_managed_network_isolation_mode must be one of: Disabled, AllowInternetOutbound, AllowOnlyApprovedOutbound"
  }
}

variable "workspace_name_suffix" {
  type        = string
  description = "Optional suffix appended to the AML workspace name to avoid soft-delete naming conflicts on redeploy"
  default     = ""
}

variable "aml_compute_clusters" {
  type = map(object({
    vm_size                   = string
    vm_priority               = string
    min_node_count            = optional(number, 0)
    max_node_count            = optional(number, 1)
    scale_down_after_idle     = optional(string, "PT5M")
    subnet_id                 = optional(string)
    node_public_ip_enabled    = optional(bool)
    ssh_public_access_enabled = optional(bool)
    identity_type             = optional(string)
    location                  = optional(string)
  }))
  description = "AzureML managed compute clusters keyed by Azure ML compute cluster name. Empty map deploys no clusters."
  default     = {}

  validation {
    condition = alltrue([
      for cluster_name, _ in var.aml_compute_clusters : can(regex("^[A-Za-z0-9][A-Za-z0-9-]{0,22}[A-Za-z0-9]$", cluster_name))
    ])
    error_message = "aml_compute_clusters keys must be 2-24 characters, start and end with an alphanumeric character, and contain only letters, numbers, and hyphens."
  }

  validation {
    condition = alltrue([
      for _, cluster in var.aml_compute_clusters : contains(["Dedicated", "LowPriority"], cluster.vm_priority)
    ])
    error_message = "aml_compute_clusters vm_priority values must be either Dedicated or LowPriority."
  }

  validation {
    condition = alltrue([
      for _, cluster in var.aml_compute_clusters : cluster.min_node_count >= 0 && cluster.max_node_count >= 0 && cluster.min_node_count <= cluster.max_node_count
    ])
    error_message = "aml_compute_clusters min_node_count and max_node_count must be greater than or equal to 0, and min_node_count must be less than or equal to max_node_count."
  }

  validation {
    condition = alltrue([
      for _, cluster in var.aml_compute_clusters : cluster.identity_type == null || contains(["SystemAssigned", "UserAssigned"], cluster.identity_type)
    ])
    error_message = "aml_compute_clusters identity_type values must be either SystemAssigned or UserAssigned."
  }

  validation {
    condition = alltrue([
      for _, cluster in var.aml_compute_clusters : can(regex("^PT([0-9]+H([0-9]+M)?([0-9]+S)?|[0-9]+M([0-9]+S)?|[0-9]+S)$", cluster.scale_down_after_idle))
    ])
    error_message = "aml_compute_clusters scale_down_after_idle must be an ISO 8601 time duration, such as PT30S, PT5M, PT1H, or PT1H30M."
  }
}

/*
 * DNS Zone Feature Flags - Optional
 */

variable "should_include_aks_dns_zone" {
  type        = bool
  description = "Whether to include the AKS private DNS zone in core DNS zones"
  default     = true
}

/*
 * Conversion Pipeline Configuration - Optional
 *
 * The conversion pipeline module is opt-in. When should_deploy_conversion_pipeline
 * is false (default), no conversion-pipeline resources are created and the
 * conversion_pipeline_config object's fields go unused. When true, the module
 * provisions an Event Grid system topic + subscription on the platform-owned
 * data-lake account, an in-account dead-letter container, the Microsoft Fabric
 * capacity + workspace, and Fabric SP RBAC. Durable storage (raw -> converted)
 * lives on the platform module's data-lake account; should_create_data_lake_storage
 * must be true (enforced by a precondition on the conversion-pipeline module).
 */

variable "should_deploy_conversion_pipeline" {
  type        = bool
  description = "Whether to deploy the conversion-pipeline module (raw -> converted ingest with Event Grid + Fabric)"
  default     = false
}

variable "conversion_pipeline_config" {
  type = object({
    should_enable_event_grid_dead_letter = optional(bool, true)
    raw_blob_suffix_filters              = optional(list(string), [".bag", ".bag.zst", ".mcap"])
    conversion_subscriber_url            = optional(string, null)
    should_create_fabric_capacity        = optional(bool, true)
    should_create_fabric_workspace       = optional(bool, true)
    fabric_capacity_sku                  = optional(string, "F2")
    fabric_admin_members                 = optional(list(string), [])
    fabric_workspace_sp_object_id        = optional(string, null)
  })
  description = "Conversion pipeline module configuration. Only consumed when should_deploy_conversion_pipeline is true"
  default     = {}
}

/*
 * Dataviewer Configuration - Optional
 *
 * The dataviewer module is opt-in. When should_deploy_dataviewer is true, the module
 * deploys the dataviewer backend and frontend on Azure Container Apps in a delegated
 * subnet, with a managed identity for registry pulls and workspace storage access.
 * data-management/setup/deploy-dataviewer.sh reads the dataviewer output to build and
 * roll out images.
 */

variable "should_deploy_dataviewer" {
  type        = bool
  description = "Whether to deploy the dataviewer application on Azure Container Apps"
  default     = false
}

variable "dataviewer_config" {
  type = object({
    subnet_address_prefix        = optional(string, "10.0.16.0/21")
    should_enable_internal       = optional(bool, true)
    backend_image                = optional(string, "")
    frontend_image               = optional(string, "")
    storage_dataset_container    = optional(string, "datasets")
    storage_annotation_container = optional(string, "annotations")
    should_deploy_auth           = optional(bool, false)
    redirect_uris                = optional(list(string), ["http://localhost:5173/", "http://localhost:5174/"])
  })
  description = "Dataviewer Container Apps configuration: delegated subnet, internal (VNet-only) or public access, container images, storage containers, and Entra ID auth. Leave image fields empty to provision with a placeholder image that deploy-dataviewer.sh replaces. The default subnet 10.0.16.0/21 must not overlap node pool or other VNet subnets. Only consumed when should_deploy_dataviewer is true"
  default     = {}
}
