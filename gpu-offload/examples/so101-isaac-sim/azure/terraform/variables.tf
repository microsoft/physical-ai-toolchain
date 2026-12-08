# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT

variable "subscription_id" {
  description = "Subscription to deploy into; empty uses the Azure CLI's current subscription."
  type        = string
  default     = ""
}

variable "location" {
  description = "Azure region. It must offer the NVadsA10_v5 sizes and your subscription needs quota for them."
  type        = string
  default     = "westus3"
}

variable "name_prefix" {
  description = "Prefix for every resource name; also the resource group name with -rg appended."
  type        = string
  default     = "xavierdemo"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,20}$", var.name_prefix))
    error_message = "name_prefix must be 3-21 lowercase letters, digits, or dashes, starting with a letter."
  }
}

variable "admin_username" {
  description = "Login user on all three VMs."
  type        = string
  default     = "azureuser"
}

variable "ssh_public_keys" {
  description = "OpenSSH public keys allowed to log in to every VM."
  type        = list(string)
  validation {
    condition     = length(var.ssh_public_keys) > 0
    error_message = "Provide at least one SSH public key."
  }
}

variable "robot_vm_size" {
  description = "Simulation node: renders Isaac Sim, so it needs an RT-core GPU. Kubernetes control plane."
  type        = string
  default     = "Standard_NV36ads_A10_v5"
}

variable "offload_vm_size" {
  description = "Policy-serving node inside the cluster."
  type        = string
  default     = "Standard_NV18ads_A10_v5"
}

variable "overflow_vm_size" {
  description = "Overflow server outside the cluster (Docker only)."
  type        = string
  default     = "Standard_NV18ads_A10_v5"
}

variable "robot_os_disk_gb" {
  description = "OS disk of the simulation node; the Isaac Sim images need well over 100 GB."
  type        = number
  default     = 256
}

variable "server_os_disk_gb" {
  description = "OS disk of the offload and overflow nodes."
  type        = number
  default     = 128
}

variable "grid_driver_url" {
  description = "Microsoft's GRID driver for NVadsA10_v5 (vGPU 18.8). Only change with a version Azure lists for this series."
  type        = string
  default     = "https://download.microsoft.com/download/5e213ec5-834f-4b0a-87f7-772751353b06/NVIDIA-Linux-x86_64-570.237-grid-azure.run"
}

variable "k3s_version" {
  description = "k3s release for the two-node cluster."
  type        = string
  default     = "v1.36.3+k3s1"
}

variable "k3s_installer_sha256" {
  description = "sha256 of the k3s install.sh at the k3s_version tag."
  type        = string
  default     = "46177d4c99440b4c0311b67233823a8e8a2fc09693f6c89af1a7161e152fbfad"
}

variable "allow_corpnet" {
  description = "Admit the Microsoft corporate network (the CorpNetPublic service tag, available in Microsoft tenants only) to SSH and the browser view, with no CIDRs or just-in-time requests. Pair with enable_jit_policy = false: a JIT deny rule would override it."
  type        = bool
  default     = false
}

variable "first_party_usage_tag" {
  description = "FirstPartyUsage IP tag on the public IPs, e.g. /NonProd, which Microsoft-internal subscriptions require for compliance. Empty: no tag."
  type        = string
  default     = ""
}

variable "view_allowed_cidrs" {
  description = "Source ranges allowed to open the fleet's browser view (TCP view_node_port on the simulation node), besides CorpNet when allow_corpnet is set. The view has no authentication."
  type        = list(string)
  default     = []
  validation {
    condition     = length(var.view_allowed_cidrs) > 0 || var.allow_corpnet
    error_message = "Provide a CIDR for the browser view or set allow_corpnet; use the range Azure sees for your network."
  }
}

variable "view_node_port" {
  description = "NodePort of the browser view; must match the sim-fleet chart's view.nodePort."
  type        = number
  default     = 30211
}

variable "view_port_count" {
  description = "Consecutive NodePorts opened for browser views, from view_node_port: one per robot in the one-pod-per-robot layout."
  type        = number
  default     = 8
}

variable "enable_jit_policy" {
  description = "Create a Defender for Cloud just-in-time policy for SSH (needs Defender for Servers plan 2 on the subscription). When false, ssh_allowed_cidrs get a standing SSH rule instead."
  type        = bool
  default     = true
}

variable "ssh_allowed_cidrs" {
  description = "Standing SSH sources, used only when enable_jit_policy is false."
  type        = list(string)
  default     = []
}

variable "lab_overflow_port" {
  description = "Port of the overflow VM's second server, the one a lab cluster uses (DEMO.md); opened to CorpNet with allow_corpnet and to overflow_allowed_cidrs."
  type        = number
  default     = 30003
}

variable "overflow_allowed_cidrs" {
  description = "Sources (a lab cluster's outbound NAT range) allowed to reach lab_overflow_port on the overflow VM, besides CorpNet when allow_corpnet is set."
  type        = list(string)
  default     = []
}

variable "zenoh_router_port" {
  description = "NodePort of the Zenoh router in the k3s cluster (TLS) that a lab cluster's router joins (DEMO.md); opened on the robot VM like lab_overflow_port."
  type        = number
  default     = 31448
}

variable "vnet_cidr" {
  description = "Address space of the demo network."
  type        = string
  default     = "10.70.0.0/16"
}

variable "subnet_cidr" {
  description = "Subnet of the three VMs; their private addresses are host 10, 11 and 12 in it."
  type        = string
  default     = "10.70.1.0/24"
}

variable "tags" {
  description = "Extra tags on every resource."
  type        = map(string)
  default     = {}
}
