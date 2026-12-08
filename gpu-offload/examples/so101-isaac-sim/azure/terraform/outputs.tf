# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT

output "resource_group" {
  value = azurerm_resource_group.demo.name
}

output "location" {
  value = azurerm_resource_group.demo.location
}

output "admin_username" {
  value = var.admin_username
}

output "vm_names" {
  value = { for role, vm in azurerm_linux_virtual_machine.node : role => vm.name }
}

output "public_ips" {
  value = { for role, ip in azurerm_public_ip.node : role => ip.ip_address }
}

output "private_ips" {
  value = local.private_ips
}

output "jit_policy_name" {
  value = var.enable_jit_policy ? azapi_resource.jit[0].name : ""
}

output "view_url" {
  value = "http://${azurerm_public_ip.node["robots"].ip_address}:${var.view_node_port}/"
}

output "next_steps" {
  value = <<-EOT
    1. python demo.py jit       (open SSH for your address; skip with ALLOW_CORPNET and JIT off)
    2. python demo.py copy      (repository, checkpoint, node addresses)
    3. python demo.py setup     (images, controller, overflow server; about 15 minutes)
    4. python demo.py run       (the fleet), then python demo.py view
  EOT
}
