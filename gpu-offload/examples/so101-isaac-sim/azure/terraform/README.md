# Terraform for the Azure SO-101 fleet demo

<!-- cspell:ignore tfstate tftpl azapi -->

This module creates the short-lived Azure environment for the
[Azure-only demo](../README.md): three GPU VMs, two of them joined into a k3s
cluster, where the GPU-offload controller, a simulated SO-101 fleet, and an
overflow server outside the cluster can be shown end to end.

## Intent and scope

- **A demo, not a platform.** The deployment exists for a few hours to show
  GPU offload, batching, the session cap, and the cascade to an overflow
  server, then is destroyed. It is not hardened for production, keeps no data,
  and has no high availability, backups, or monitoring of its own.
- **Not the repository's infrastructure.** The production-style deployment of
  this repository (AKS, OSMO, AzureML, and their networking) lives in
  [`infrastructure/terraform`](../../../../../infrastructure/terraform). This
  module shares nothing with it: no remote state, no modules, and no resources.
  It is also outside that directory's CI (tflint, checkov, terraform-docs).
- **Driven by `demo.py`.** `python demo.py deploy` writes
  `demo.auto.tfvars.json` from `config.env` and runs `terraform init` and
  `apply` here; `python demo.py destroy` runs `terraform destroy`. You can also
  run Terraform directly with your own `*.auto.tfvars.json`.
- **Plain k3s, not AKS.** The demo needs Isaac Sim's RT-core GPU, the policy
  server, and a Docker host outside the cluster on one private subnet, which
  three VMs give at the lowest cost and with the fewest moving parts.

## What it creates

Everything is in one resource group, `<name_prefix>-rg`, so deleting the group
removes the whole deployment.

| Resource                                                     | Count  | Why                                                                                                                                                                                   |
|--------------------------------------------------------------|--------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Resource group                                               | 1      | One unit to create, inspect, and delete. Tagged `demo=xavier-so101-sim-fleet`.                                                                                                        |
| Virtual network and subnet (`10.70.0.0/16`, `10.70.1.0/24`)  | 1 each | A private network for k3s, flannel VXLAN, and offload RPC between the VMs.                                                                                                            |
| Network security group                                       | 1      | Inbound rules from the internet (below), on the subnet and on every NIC. Defender for Cloud may attach its own NSG, and traffic must pass both levels, so both carry the allow rules. |
| Static public IPs (Standard SKU)                             | 3      | SSH and the browser view from your machine, and outbound access for package and image downloads.                                                                                      |
| Network interfaces with static private IPs (host 10, 11, 12) | 3      | Fixed addresses, so the k3s agent and the setup scripts know where each role is.                                                                                                      |
| Linux VMs, Ubuntu 22.04                                      | 3      | `robots`: Isaac Sim, k3s server, the browser view. `offload`: k3s agent where the controller places the policy server. `overflow`: Docker only, outside the cluster.                  |
| Premium SSD OS disks                                         | 3      | 256 GB on `robots` (the Isaac Sim images), 128 GB on the others.                                                                                                                      |
| `random_password`                                            | 1      | The k3s join token.                                                                                                                                                                   |
| `tls_private_key` (Ed25519)                                  | 1      | Lets the `robots` VM reach the other two over the private network during setup.                                                                                                       |
| Defender for Cloud JIT policy (`azapi_resource`)             | 0 or 1 | Time-boxed SSH instead of a standing port 22 rule (`enable_jit_policy`, the default).                                                                                                 |

Each VM sets itself up on first boot from `bootstrap.sh.tftpl` through
cloud-init. It installs Microsoft's GRID driver for the A10 vGPU, Docker with
the NVIDIA container toolkit, and, on the two cluster nodes, k3s with NVIDIA
as the default runtime and a `demo.xavier/role` label. Downloads are pinned
where upstream publishes a checksum: the k3s installer and Helm are checked
against SHA-256 values. Progress is logged to
`/var/log/xavier-demo-bootstrap.log`.

The VMs are created without Secure Boot or vTPM, because the GRID driver's
kernel module is unsigned. A subscription policy that enforces Trusted Launch
blocks the deployment.

## Security model

- **Inbound from the internet.** Only these, each only when configured:
  - the browser view (`view_node_port` and the next `view_port_count - 1`
    ports) on the `robots` VM, from `view_allowed_cidrs`. The view has no
    authentication, so keep the list narrow.
  - SSH, either through a just-in-time request (`python demo.py jit`) or, with
    `enable_jit_policy = false`, a standing rule for `ssh_allowed_cidrs`.
  - for a lab cluster that borrows the overflow VM (`DEMO.md`): the overflow
    server port (`lab_overflow_port`) and the Zenoh router port
    (`zenoh_router_port`), from `overflow_allowed_cidrs`. Both servers require
    mutual TLS with a certificate from the lab cluster's CA.
- **Microsoft tenants only.** `allow_corpnet` admits the `CorpNetPublic`
  service tag instead of address lists. `first_party_usage_tag` sets the
  `FirstPartyUsage` IP tag that Microsoft-internal subscriptions require. Both
  are off by default and mean nothing outside Microsoft.
- **Inside the network.** The default `VirtualNetwork` rule admits all
  traffic between the three VMs. The k3s API server (6443) and the offload
  servers are not exposed to the internet.
- **Login.** SSH keys only (`disable_password_authentication`), for
  `admin_username` with the keys in `ssh_public_keys`, plus the generated
  inter-node key.
- **Offload traffic.** The demo turns on the controller's mutual TLS
  (`offload.tls=true`), so robots, the in-cluster server, and the overflow
  server authenticate each other with certificates from the cluster's CA.

## Secrets in the Terraform state

The state holds the k3s join token and the private half of the inter-node SSH
key, in plain text. Both also reach the VMs through cloud-init `custom_data`.
Therefore:

- keep the state local, as `demo.py` does (no backend is configured);
- never commit it (`../.gitignore` ignores `terraform/*.tfstate*` and
  `demo.auto.tfvars.json`);
- delete it after `terraform destroy`. It is useless once the VMs are gone,
  and the token and key are generated again on the next deployment.

## Variables

The inputs that matter most; every input has a description in
[`variables.tf`](variables.tf).

| Variable                                                 | Default                                                                           | Notes                                                                                      |
|----------------------------------------------------------|-----------------------------------------------------------------------------------|--------------------------------------------------------------------------------------------|
| `subscription_id`                                        | `""`                                                                              | Empty uses the Azure CLI's current subscription.                                           |
| `location`                                               | `westus3`                                                                         | Needs NVadsA10_v5 capacity and quota: 72 vCPUs in the family at the default sizes.         |
| `name_prefix`                                            | `xavierdemo`                                                                      | Prefix of every resource name; 3 to 21 lowercase characters.                               |
| `ssh_public_keys`                                        | required                                                                          | At least one OpenSSH public key.                                                           |
| `robot_vm_size` / `offload_vm_size` / `overflow_vm_size` | `Standard_NV36ads_A10_v5` / `Standard_NV18ads_A10_v5` / `Standard_NV18ads_A10_v5` | The robot VM needs an RT-core GPU for Isaac Sim.                                           |
| `view_allowed_cidrs`                                     | `[]`                                                                              | Required unless `allow_corpnet`. Use the range Azure sees, such as a NAT pool.             |
| `enable_jit_policy` / `ssh_allowed_cidrs`                | `true` / `[]`                                                                     | JIT needs Defender for Servers plan 2. Otherwise a standing SSH rule for the listed CIDRs. |
| `overflow_allowed_cidrs`                                 | `[]`                                                                              | Only for a lab cluster that uses the overflow VM.                                          |
| `k3s_version` / `k3s_installer_sha256`                   | pinned                                                                            | Change together.                                                                           |
| `grid_driver_url`                                        | pinned                                                                            | Only a GRID version Azure lists for the NVadsA10 v5 series.                                |

The outputs (`terraform output`) give the resource group, public and private
IPs, VM names, the JIT policy name, the view URL, and the next steps.
`demo.py` reads the VM addresses from the local state. `python demo.py nodes`
writes them to `nodes.json`, for running the demo from a machine without the
state.

## Cost

The three VMs bill while they exist, including when the demo is idle. At the
default sizes, Linux pay-as-you-go list prices in US regions were about
$3.20 an hour for `Standard_NV36ads_A10_v5` and $1.60 an hour for each
`Standard_NV18ads_A10_v5`: roughly $6.40 an hour together, plus small charges
for the disks and public IPs. Prices vary by region and change; check the
[Azure pricing calculator](https://azure.microsoft.com/pricing/calculator/)
for yours. Stopping (deallocating) the VMs stops the compute charge, but the
cheapest option is to destroy the deployment and deploy it again later.

## Tear down

```bash
python demo.py destroy          # from so101-isaac-sim/; or: terraform destroy
```

The provider deletes the resource group even if it contains resources that
Terraform did not create (`prevent_deletion_if_contains_resources = false`),
such as an NSG that Defender attached. Delete `terraform.tfstate*` afterwards.
