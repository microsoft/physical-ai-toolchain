# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# DEMO INFRASTRUCTURE, NOT FOR PRODUCTION. A short-lived environment for the simulated
# SO-101 GPU-offload demo (../README.md), created and destroyed by demo.py. It is separate
# from the repository's infrastructure/terraform (AKS, OSMO) and shares no state with it.
# README.md in this directory lists every resource, the security model, the secrets the
# state holds (k3s join token, inter-node SSH key), cost, and teardown.
#
# Three GPU VMs for the simulated SO-101 offload demo:
#   robots   - Isaac Sim fleet, k3s server (control plane), browser view
#   offload  - k3s agent where the controller places the policy server
#   overflow - Docker host outside the cluster that takes the sessions the server refuses
# All three share one subnet; the overflow is outside Kubernetes, not outside the network.

locals {
  rg_name = "${var.name_prefix}-rg"
  roles = {
    robots = {
      size      = var.robot_vm_size
      disk_gb   = var.robot_os_disk_gb
      host      = 10
      k3s       = "server"
      node_role = "robots"
    }
    offload = {
      size      = var.offload_vm_size
      disk_gb   = var.server_os_disk_gb
      host      = 11
      k3s       = "agent"
      node_role = "offload"
    }
    overflow = {
      size      = var.overflow_vm_size
      disk_gb   = var.server_os_disk_gb
      host      = 12
      k3s       = "none"
      node_role = "overflow"
    }
  }
  private_ips = { for role, cfg in local.roles : role => cidrhost(var.subnet_cidr, cfg.host) }
  tags        = merge({ demo = "xavier-so101-sim-fleet" }, var.tags)
}

resource "azurerm_resource_group" "demo" {
  name     = local.rg_name
  location = var.location
  tags     = local.tags
}

resource "azurerm_virtual_network" "demo" {
  name                = "${var.name_prefix}-vnet"
  location            = azurerm_resource_group.demo.location
  resource_group_name = azurerm_resource_group.demo.name
  address_space       = [var.vnet_cidr]
  tags                = local.tags
}

resource "azurerm_subnet" "nodes" {
  name                 = "nodes"
  resource_group_name  = azurerm_resource_group.demo.name
  virtual_network_name = azurerm_virtual_network.demo.name
  address_prefixes     = [var.subnet_cidr]
}

# Traffic between the VMs (k3s, flannel VXLAN, offload RPC to the overflow) is
# allowed by the default VirtualNetwork rule. Inbound from the internet: the
# browser view only, plus SSH either through just-in-time access or a standing rule.
resource "azurerm_network_security_group" "nodes" {
  name                = "${var.name_prefix}-nsg"
  location            = azurerm_resource_group.demo.location
  resource_group_name = azurerm_resource_group.demo.name
  tags                = local.tags

  dynamic "security_rule" {
    for_each = length(var.view_allowed_cidrs) > 0 ? [1] : []
    content {
      name                       = "fleet-browser-view"
      priority                   = 200
      direction                  = "Inbound"
      access                     = "Allow"
      protocol                   = "Tcp"
      source_port_range          = "*"
      destination_port_range     = "${var.view_node_port}-${var.view_node_port + var.view_port_count - 1}"
      source_address_prefixes    = var.view_allowed_cidrs
      destination_address_prefix = local.private_ips["robots"]
    }
  }

  # Microsoft corporate network: SSH to every node and the view on the robot node
  dynamic "security_rule" {
    for_each = var.allow_corpnet ? [1] : []
    content {
      name                       = "corpnet-ssh"
      priority                   = 210
      direction                  = "Inbound"
      access                     = "Allow"
      protocol                   = "Tcp"
      source_port_range          = "*"
      destination_port_range     = "22"
      source_address_prefix      = "CorpNetPublic"
      destination_address_prefix = "*"
    }
  }

  dynamic "security_rule" {
    for_each = var.allow_corpnet ? [1] : []
    content {
      name                       = "corpnet-browser-view"
      priority                   = 220
      direction                  = "Inbound"
      access                     = "Allow"
      protocol                   = "Tcp"
      source_port_range          = "*"
      destination_port_range     = "${var.view_node_port}-${var.view_node_port + var.view_port_count - 1}"
      source_address_prefix      = "CorpNetPublic"
      destination_address_prefix = local.private_ips["robots"]
    }
  }

  # A lab cluster using the overflow VM as its overflow (DEMO.md) reaches a second
  # server there on its public address; mutual TLS admits only that cluster's pods.
  dynamic "security_rule" {
    for_each = var.allow_corpnet ? [1] : []
    content {
      name                       = "corpnet-lab-overflow"
      priority                   = 230
      direction                  = "Inbound"
      access                     = "Allow"
      protocol                   = "Tcp"
      source_port_range          = "*"
      destination_port_range     = tostring(var.lab_overflow_port)
      source_address_prefix      = "CorpNetPublic"
      destination_address_prefix = local.private_ips["overflow"]
    }
  }

  dynamic "security_rule" {
    for_each = length(var.overflow_allowed_cidrs) > 0 ? [1] : []
    content {
      name                       = "lab-overflow"
      priority                   = 240
      direction                  = "Inbound"
      access                     = "Allow"
      protocol                   = "Tcp"
      source_port_range          = "*"
      destination_port_range     = tostring(var.lab_overflow_port)
      source_address_prefixes    = var.overflow_allowed_cidrs
      destination_address_prefix = local.private_ips["overflow"]
    }
  }

  # The Zenoh router a lab cluster's router joins (LAB_OVERFLOW_TRANSPORT="zenoh"); its
  # listener admits only routers holding a certificate from the lab cluster's CA.
  dynamic "security_rule" {
    for_each = var.allow_corpnet ? [1] : []
    content {
      name                       = "corpnet-zenoh-router"
      priority                   = 250
      direction                  = "Inbound"
      access                     = "Allow"
      protocol                   = "Tcp"
      source_port_range          = "*"
      destination_port_range     = tostring(var.zenoh_router_port)
      source_address_prefix      = "CorpNetPublic"
      destination_address_prefix = local.private_ips["robots"]
    }
  }

  dynamic "security_rule" {
    for_each = length(var.overflow_allowed_cidrs) > 0 ? [1] : []
    content {
      name                       = "lab-zenoh-router"
      priority                   = 260
      direction                  = "Inbound"
      access                     = "Allow"
      protocol                   = "Tcp"
      source_port_range          = "*"
      destination_port_range     = tostring(var.zenoh_router_port)
      source_address_prefixes    = var.overflow_allowed_cidrs
      destination_address_prefix = local.private_ips["robots"]
    }
  }

  dynamic "security_rule" {
    for_each = !var.enable_jit_policy && length(var.ssh_allowed_cidrs) > 0 ? [1] : []
    content {
      name                       = "ssh-standing"
      priority                   = 300
      direction                  = "Inbound"
      access                     = "Allow"
      protocol                   = "Tcp"
      source_port_range          = "*"
      destination_port_range     = "22"
      source_address_prefixes    = var.ssh_allowed_cidrs
      destination_address_prefix = "*"
    }
  }
}

resource "azurerm_subnet_network_security_group_association" "nodes" {
  subnet_id                 = azurerm_subnet.nodes.id
  network_security_group_id = azurerm_network_security_group.nodes.id
}

# The same rules on every NIC: Defender for Cloud can attach an NSG of its own
# elsewhere, and traffic must pass both levels, so both carry the allow rules.
resource "azurerm_network_interface_security_group_association" "node" {
  for_each                  = local.roles
  network_interface_id      = azurerm_network_interface.node[each.key].id
  network_security_group_id = azurerm_network_security_group.nodes.id
}

resource "azurerm_public_ip" "node" {
  for_each            = local.roles
  name                = "${var.name_prefix}-${each.key}-pip"
  location            = azurerm_resource_group.demo.location
  resource_group_name = azurerm_resource_group.demo.name
  allocation_method   = "Static"
  sku                 = "Standard"
  ip_tags             = var.first_party_usage_tag != "" ? { FirstPartyUsage = var.first_party_usage_tag } : {}
  tags                = merge(local.tags, { role = each.key })
}

resource "azurerm_network_interface" "node" {
  for_each            = local.roles
  name                = "${var.name_prefix}-${each.key}-nic"
  location            = azurerm_resource_group.demo.location
  resource_group_name = azurerm_resource_group.demo.name
  tags                = merge(local.tags, { role = each.key })

  ip_configuration {
    name                          = "primary"
    subnet_id                     = azurerm_subnet.nodes.id
    private_ip_address_allocation = "Static"
    private_ip_address            = local.private_ips[each.key]
    public_ip_address_id          = azurerm_public_ip.node[each.key].id
  }
}

# Shared secret for k3s nodes to join, and a key the control-plane node uses to
# reach the other two over the private network during setup. Both live in the
# Terraform state: keep the state local and delete it with the deployment.
resource "random_password" "k3s_token" {
  length  = 48
  special = false
}

resource "tls_private_key" "intra" {
  algorithm = "ED25519"
}

resource "azurerm_linux_virtual_machine" "node" {
  for_each              = local.roles
  name                  = "${var.name_prefix}-${each.key}"
  computer_name         = "${var.name_prefix}-${each.key}"
  location              = azurerm_resource_group.demo.location
  resource_group_name   = azurerm_resource_group.demo.name
  size                  = each.value.size
  admin_username        = var.admin_username
  network_interface_ids = [azurerm_network_interface.node[each.key].id]

  disable_password_authentication = true
  # Microsoft's GRID driver installs an unsigned kernel module: Secure Boot must stay off.
  secure_boot_enabled = false
  vtpm_enabled        = false

  dynamic "admin_ssh_key" {
    for_each = toset(concat(var.ssh_public_keys, [tls_private_key.intra.public_key_openssh]))
    content {
      username   = var.admin_username
      public_key = admin_ssh_key.value
    }
  }

  os_disk {
    name                 = "${var.name_prefix}-${each.key}-osdisk"
    caching              = "ReadWrite"
    storage_account_type = "Premium_LRS"
    disk_size_gb         = each.value.disk_gb
  }

  source_image_reference {
    publisher = "Canonical"
    offer     = "0001-com-ubuntu-server-jammy"
    sku       = "22_04-lts-gen2"
    version   = "latest"
  }

  # replace(): a Windows checkout may have CRLF line endings, which bash cannot run
  custom_data = base64encode(replace(templatefile("${path.module}/bootstrap.sh.tftpl", {
    role                 = each.key
    node_role            = each.value.node_role
    k3s_mode             = each.value.k3s
    private_ip           = local.private_ips[each.key]
    server_ip            = local.private_ips["robots"]
    admin_username       = var.admin_username
    grid_driver_url      = var.grid_driver_url
    k3s_version          = var.k3s_version
    k3s_installer_sha256 = var.k3s_installer_sha256
    k3s_token            = random_password.k3s_token.result
    intra_private_key    = each.key == "robots" ? tls_private_key.intra.private_key_openssh : ""
    peer_ips             = local.private_ips
  }), "\r\n", "\n"))

  tags = merge(local.tags, { role = each.key })
}

# Defender for Cloud just-in-time SSH: no standing port 22 rule; "python demo.py jit"
# requests a time-boxed opening for your address.
resource "azapi_resource" "jit" {
  count     = var.enable_jit_policy ? 1 : 0
  type      = "Microsoft.Security/locations/jitNetworkAccessPolicies@2020-01-01"
  name      = "${var.name_prefix}-jit"
  parent_id = "${azurerm_resource_group.demo.id}/providers/Microsoft.Security/locations/${azurerm_resource_group.demo.location}"

  schema_validation_enabled = false
  body = {
    kind = "Basic"
    properties = {
      virtualMachines = [
        for role in keys(local.roles) : {
          id = azurerm_linux_virtual_machine.node[role].id
          ports = [{
            number                     = 22
            protocol                   = "TCP"
            allowedSourceAddressPrefix = "*"
            maxRequestAccessDuration   = "PT8H"
          }]
        }
      ]
    }
  }
}
