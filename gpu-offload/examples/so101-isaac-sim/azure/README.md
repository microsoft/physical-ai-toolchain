# Azure-only demo: a simulated SO-101 fleet with GPU offload and overflow

The SO-101 offload demo without edge hardware. Terraform creates three
GPU VMs in one resource group, two of them joined into a k3s cluster, and
`demo.py` plus a few scripts on the VMs take you from an empty subscription to
three simulated arms lifting a cube while a browser view shows which server
holds each arm. `demo.py` uses only the Python standard library and runs from
PowerShell, a Windows command prompt, macOS, Linux, or WSL.

| VM                  | Role                                                                    | Default size                           |
|---------------------|-------------------------------------------------------------------------|----------------------------------------|
| `<prefix>-robots`   | Isaac Sim fleet, k3s control plane, browser view                        | `Standard_NV36ads_A10_v5` (A10, 24 GB) |
| `<prefix>-offload`  | k3s agent; the controller places the policy server here                 | `Standard_NV18ads_A10_v5` (half A10)   |
| `<prefix>-overflow` | Docker only, outside the cluster: takes the sessions the server refuses | `Standard_NV18ads_A10_v5`              |

With the defaults, three robots start, the in-cluster server accepts two, and
the third is redirected to the overflow server.

| Step                                       | Approximate time                                       |
|--------------------------------------------|--------------------------------------------------------|
| Terraform (step 4)                         | a few minutes                                          |
| First boot of the VMs: driver, Docker, k3s | about 7 minutes, in the background                     |
| Copy to the VMs (step 6)                   | about 1.2 GB per VM; depends on your upload speed      |
| Setup on the robot node (step 7)           | about 15 minutes, most of it the Isaac Sim image build |
| Fleet start (step 8)                       | about 2 minutes until the sessions open                |

## What Terraform creates and why

`python demo.py deploy` runs the Terraform module in [`terraform/`](terraform/)
to create a short-lived demo environment. It is not a production deployment
and is unrelated to the repository's AKS and OSMO infrastructure in
`infrastructure/terraform`. In one resource group, `<prefix>-rg`, it creates:

- **A private network** (one virtual network and subnet). The k3s nodes and
  the overflow server talk over private addresses.
- **A network security group** that admits from the internet only:
  - the browser view, from `VIEW_ALLOWED_CIDRS`;
  - SSH, through just-in-time requests or `SSH_SOURCE_CIDRS`;
  - optionally, the ports a lab cluster uses (`OVERFLOW_ALLOWED_CIDRS`), or
    the corporate network in Microsoft tenants (`ALLOW_CORPNET`).
- **Three Ubuntu GPU VMs with public IPs.** On first boot each installs its
  GPU driver, Docker, and, on two of them, k3s.
- **A k3s join token and an SSH key** that the robot VM uses to reach the
  other two. Both are kept in the local Terraform state, so treat
  `terraform/terraform.tfstate` as a secret and delete it after `destroy`.

[`terraform/README.md`](terraform/README.md) covers every resource, the
security model, the variables, and the cost: about $6.40 an hour at the
default sizes in US regions, while the VMs exist.

## Before you start

- **Tools** on the machine you deploy from: Azure CLI (logged in), Terraform
  1.9 or newer, Python 3.9 or newer, and the OpenSSH client (`ssh`,
  `ssh-add`), which Windows 10 and later include.
- **An SSH key the scripts can use without a prompt** (see below).
- **Quota** for the NVadsA10 v5 family in your region: 72 vCPUs with the
  default sizes (36 + 18 + 18). New subscriptions often have none; request it
  first.
- **Access to the VMs**, one of:
  - **Corporate network** (Microsoft tenants): `ALLOW_CORPNET="true"` and
    `ENABLE_JIT_POLICY="false"`. The network security group admits the
    `CorpNetPublic` service tag to SSH and the browser view, so any machine on
    CorpNet or the corporate VPN reaches them with no address lists and no
    access requests. Microsoft-internal subscriptions also expect a
    `FIRST_PARTY_USAGE_TAG` (e.g. `/NonProd`) on public IPs.
  - **Just-in-time SSH** (the default), which needs Microsoft Defender for
    Servers plan 2 on the subscription, plus `VIEW_ALLOWED_CIDRS` for the view.
  - **Standing rules**: `ENABLE_JIT_POLICY="false"` with your sources in
    `SSH_SOURCE_CIDRS` and `VIEW_ALLOWED_CIDRS`.
- **Cost.** Three A10 VMs bill several dollars an hour together. Destroy the
  deployment when you are done (last section).

### SSH keys with a passphrase

`demo.py` runs `ssh` non-interactively (`BatchMode`), so it cannot ask for a
key's passphrase. If your key has one, load it into an ssh-agent once per
session before `python demo.py copy`; `demo.py` checks this and stops with
these instructions instead of failing with `Permission denied (publickey)`.

```bash
# Linux, macOS, WSL
eval "$(ssh-agent -s)"
ssh-add ~/.ssh/id_ed25519
```

```powershell
# Windows: enable the agent service once (administrator), then add the key
Get-Service ssh-agent | Set-Service -StartupType Automatic
Start-Service ssh-agent
ssh-add $env:USERPROFILE\.ssh\id_ed25519
```

Which key is used: `SSH_PRIVATE_KEY_FILE` if set; otherwise the private key
next to the first entry of `SSH_PUBLIC_KEY_FILES` (the key the VMs were created
with); otherwise whatever a plain `ssh` uses (agent, `~/.ssh/config`).
`python demo.py ssh` is interactive and may prompt for the passphrase itself.

## 1. Clone the repository

```bash
git clone <this repository>
cd physical-ai-toolchain/gpu-offload/examples/so101-isaac-sim
```

## 2. Get the checkpoint

The demo serves a SmolVLA fine-tune for leisaac's lift-cube task (LeRobot
format, about 1.2 GB). The checkpoint is not published: fine-tune SmolVLA on
teleoperation recordings of `LeIsaac-SO101-LiftCube-v0`, for example with
[`finetune.sh --policy smolvla`](../../so101-real-hardware/scripts/finetune.sh),
and point `CHECKPOINT_DIR` at its `pretrained_model` directory. A team that
keeps its checkpoints as OCI artifacts in an Azure Container Registry can pull
one with [ORAS](https://oras.land); set `ACR` to the registry, with pull access
to it (AcrPull on your identity, or registry credentials).

```bash
ACR="${ACR:-<your-registry>.azurecr.io}"

# log in: with your Azure identity ...
az acr login --name "${ACR%%.*}" --expose-token --output tsv --query accessToken \
  | oras login "$ACR" --username 00000000-0000-0000-0000-000000000000 --password-stdin
# ... or with registry credentials
# oras login "$ACR" --username "$ACR_USERNAME" --password "$ACR_PASSWORD"

# pull into the current directory
oras pull "$ACR/<repository>:<tag>"
```

```powershell
# Windows PowerShell
$ACR = if ($env:ACR) { $env:ACR } else { "<your-registry>.azurecr.io" }
az acr login --name $ACR.Split('.')[0] --expose-token --output tsv --query accessToken |
  oras login $ACR --username 00000000-0000-0000-0000-000000000000 --password-stdin
oras pull "$ACR/<repository>:<tag>"
```

ORAS is a single binary from its [releases page](https://github.com/oras-project/oras/releases)
(Linux, macOS, Windows). Point `CHECKPOINT_DIR` at the checkpoint's
`pretrained_model` directory:

```text
<checkpoint>/pretrained_model/
  config.json  model.safetensors  policy_preprocessor.json  policy_postprocessor.json  ...
```

The language backbone's tokenizer files and the leisaac scene assets are public
and are downloaded on the VMs; you do not need them locally.

## 3. Configure

```bash
cp config.env.example config.env
```

`demo.py` and `config.env` sit in `so101-isaac-sim/`, one level above this
guide; run every `python demo.py` command from there. Edit `config.env`: your SSH public key files, `CHECKPOINT_DIR` (the
`pretrained_model` directory), how you reach the VMs (`ALLOW_CORPNET`, or
`VIEW_ALLOWED_CIDRS` and the SSH settings), and optionally the region, VM
sizes, `ROBOTS`, and `MAX_SESSIONS`. Every script below reads this one file.

Behind a corporate NAT, Azure sees your traffic from the NAT pool, which may not
be the address a "what is my IP" service reports; use the pool's range in
`VIEW_ALLOWED_CIDRS` and `SSH_SOURCE_CIDRS` if a rule does not seem to apply.

## 4. Deploy

```bash
python demo.py deploy        # add -y to skip Terraform's confirmation
```

On Windows use `py demo.py deploy` if `python` is not on the PATH.

Terraform creates the resource group, network, the three VMs, and the JIT
policy, then prints the next steps. Each VM keeps setting itself up after
Terraform returns: Microsoft's GRID driver for the A10 vGPU, Docker with the
NVIDIA runtime, and on the two cluster nodes k3s with NVIDIA as the default
container runtime and a role label (`demo.xavier/role=robots|offload`). That
takes about ten minutes after Terraform returns; the setup script in step 7 waits for it.

## 5. Open SSH

With `ALLOW_CORPNET="true"` there is nothing to do: SSH is open to the
corporate network. With just-in-time access:

```bash
python demo.py jit
```

Requests access on port 22 of all three VMs for your address for
`JIT_DURATION_HOURS`. Run it again when the window closes.

## 6. Copy the repository and checkpoint to the VMs

```bash
python demo.py copy          # --node robots|offload|overflow to redo one VM
```

Looks up every VM's public and private address, then streams the
`gpu-offload` tree of your checkout, the checkpoint, and
`~/xavier-demo/nodes.env` (all node addresses, `ROBOTS`, `MAX_SESSIONS`) to
each VM as one archive over SSH, with a progress bar. About 1.2 GB per VM,
almost all of it the checkpoint. Line endings and executable bits are fixed on
the way, so a Windows checkout works.

**Copying from a different machine.** Only `deploy`, `destroy`, and `jit` need
`az` and the Terraform state. `copy` and `ssh` need just the VMs' addresses, so
you can deploy from one machine and copy from another, one with a faster
connection or that already holds the checkpoint:

```bash
# on the machine you deployed from
python demo.py nodes              # writes nodes.json from the Terraform outputs

# on the other machine: same checkout, its own config.env (CHECKPOINT_DIR, keys),
# and nodes.json next to demo.py (or pass --nodes PATH)
python demo.py copy
python demo.py ssh
```

`demo.py` takes addresses from `--nodes`, then `nodes.json`, then the local
Terraform state, and only then from `az`.

## 7. Set up the demo on the robot node

```bash
python demo.py setup
```

Runs `node/setup_demo.sh` on the robot node over SSH. The robot node is the k3s control plane and reaches the other two VMs over the
private network with a key Terraform provisioned. The script:

1. waits for the three VMs' first-boot setup and checks the copies;
2. installs the NVIDIA device plugin and waits for the offload node's GPU;
3. downloads the backbone's tokenizer files next to the checkpoint and the
   leisaac scene assets;
4. builds the images where they run, in parallel: the Isaac Sim fleet image
   with leisaac on the robot node (about 15 minutes; it pulls the 17 GB Isaac
   Lab base and produces about 30 GB of images), the LeRobot workload image on
   the offload node (about 10 minutes), copied to the overflow VM (about two
   minutes over the private network);
5. installs the offload controller and its certificate authority;
6. creates the checkpoint volume, issues the overflow server a certificate from
   the cluster CA, and starts the overflow server.

Expect about 15 minutes in total, most of it the fleet image build; the
rest takes a few minutes. It is safe to re-run: finished builds are skipped,
so a second run takes about two minutes. Its output is easiest to follow from
a detached run on the robot node, which also survives a dropped connection:

```bash
python demo.py ssh           # or: ssh azureuser@<robots public ip>
nohup ~/physical-ai-toolchain/gpu-offload/examples/so101-isaac-sim/node/setup_demo.sh \
  > ~/xavier-demo/setup.log 2>&1 &
tail -f ~/xavier-demo/setup.log      # build details: ~/xavier-demo/logs/build-*.log
```

## 8. Launch the fleet

```bash
python demo.py run
```

Runs `node/run_demo.sh` on the robot node, which installs the `sim-fleet` Helm chart (the command is echoed). Its Job runs Isaac
Sim with `ROBOTS` arms on the robot node; the controller creates the policy
server on the offload node with a cap of `MAX_SESSIONS`. Override either with
`python demo.py run -- --robots N --max-sessions M`; `python demo.py stop` removes
the fleet. On the robot node itself the scripts are in
`~/physical-ai-toolchain/gpu-offload/examples/so101-isaac-sim/node/`.

## 9. Watch the sessions land

`run` ends by printing the status; print it again any time:

```bash
python demo.py status        # node/demo_status.sh on the robot node
```

It prints, with the command behind each line:

```text
Sessions per server, from the fleet:
    [fleet] server 10.42.1.7:30001: robots [0, 1]
    [fleet] server 10.70.1.12:30002: robots [2]

The in-cluster server accepting 2 and turning the rest away:
    ... cascading load to 10.70.1.12:30002 (session cap 2 reached)
    ... Created batched policy session ... (1 live on this server)
    ... Created batched policy session ... (2 live on this server)

  => 2 robot(s) on the cluster server, 1 on the overflow (10.70.1.12:30002)

Browser view (no authentication; python demo.py view shows every robot in one tab):
    http://<robots public ip>:30211/
```

The browser view shows one tile per arm: its camera, a border in the color of
the server holding its session, the latest chunk round trip, and the count of
cubes lifted. It has no authentication; the network security group admits only CorpNet
(with `ALLOW_CORPNET`) and `VIEW_ALLOWED_CIDRS`.

### One browser tab for every robot

`demo.py view` runs a small page on your own machine that shows every robot's
camera in one tab, for either layout. The video streams go straight from the
robot node to your browser; only each view's small status document passes
through the local page, merged.

```bash
python demo.py view            # opens http://127.0.0.1:8300/
python demo.py view --url http://<robots ip>:30211 --url http://<robots ip>:30212   # explicit views
```

It finds the views on the robot VM's ports 30211 to 30218 (addresses from
`nodes.json`, the Terraform state, or `az`, as `copy` does). Each tile's frame and
the arm itself are orange when an edge server holds the robot's session and teal
when the overflow does, and the caption names the role, the server, the chunk
latency, and the cubes lifted. The address in a caption is the server pod's own,
so the two edge replicas show different addresses. With `--url` it needs no
`config.env` at all.

### Run again in seconds: standby and restart

A fleet pod does not exit when its run ends. It releases its sessions, so the
edge servers and the overflow are free, and waits in *standby* with Isaac Sim
and the scene still loaded. Starting a fresh run then takes seconds instead of
the minutes a reinstall spends loading the simulator:

```bash
python demo.py restart     # every pod: new sessions, counters reset; prints where each robot landed
python demo.py standby     # end the current run now and release the sessions
```

`restart` also works while a run is going. The Restart and Standby buttons on
`demo.py view` do the same. On a restart, sessions open the way they did the
first time: the edge servers fill first and the rest go to the overflow. In the
per-robot layout each robot waits 5 s per robot number before reconnecting, so
the highest-numbered robot is the one that lands on the overflow. Each
fleet pod accepts the same requests on its view port: `POST /control/restart`,
`POST /control/standby`.

Deployments set up before standby existed need the new fleet image first:
`python demo.py setup -- --rebuild-fleet`, then `run`. `stop` still removes the pods. Use `run` again only after changing the layout,
the image, or the number of robots.

### Variant: one pod per robot, one server per robot

The same VMs can run each robot in its own pod, with one unbatched server pod per
robot on the offload node:

```bash
python demo.py stop                 # if the batched fleet is running
python demo.py run --per-robot      # node/run_demo_per_robot.sh
python demo.py status --per-robot
```

| Node     | Batched demo (`run_demo.sh`)    | Per-robot variant (`run_demo_per_robot.sh`)         |
|----------|---------------------------------|-----------------------------------------------------|
| robots   | one pod, three arms             | three pods, one arm each (a Helm release per robot) |
| offload  | one server pod, cap 2, batching | two server replicas, one session each, no batching  |
| overflow | the third robot                 | the third robot                                     |

There is no router. The first robot's release creates a shareable server
Deployment with two replicas, each capped at one session; the other robots join
it. A robot that reaches a full replica is redirected to the sibling replica,
and when both are full, to the overflow: the same cascade the batched demo uses,
applied per replica. The replicas share the offload node's GPU without
requesting `nvidia.com/gpu` (`offload.server.shareGpu`), since the device plugin
advertises one GPU per node. Each robot has its own browser view, on ports
30211, 30212, and 30213; `status --per-robot` lists them along with where each
robot landed:

```text
Where each robot's session landed:
    so101-robot-0: [fleet] server 10.42.1.7:30001: robots [0]
    so101-robot-1: [fleet] server 10.42.1.8:30001: robots [0]
    so101-robot-2: [fleet] server 10.70.1.12:30002: robots [0]
  => 2 robot(s) on the offload node's replicas, 1 on the overflow
```

`--robots` and `--replicas`
change the counts (`python demo.py run --per-robot -- --robots 4`); `python demo.py
stop` removes every robot release, and the shared server goes with the last one. Deployments created before this variant need
`python demo.py deploy` again to open the extra view ports (`view_port_count`).

### Reading the latency numbers

In this deployment the edge server (the offload VM) can show slightly *higher*
latency than the overflow. That is expected here and would not be in a real
deployment:

- **Same hardware, same network.** All three VMs sit in one Azure subnet and
  both servers are the same half-A10 size, so the overflow is no farther away
  than the edge, and SmolVLA predicts a 50-action chunk in about the same time
  on either.
- **The edge carries two robots, the overflow one.** Each robot asks for a new
  chunk every few seconds. When both of the edge's robots ask at the same
  moment, one prediction waits for the other, which raises the edge's mean a
  little and its p95 more.

On real hardware the picture flips. The edge server sits next to the robots
and the overflow is a cloud region away, so the overflow's robots pay the
network round trip on every chunk. This Azure deployment shows the mechanics (the cap, the cascade, both servers
completing the task) rather than the cost of distance.

## Reuse the overflow VM for a lab cluster

The overflow VM is not part of the k3s cluster, so a Kubernetes cluster of your
own can borrow it as its overflow: a second server runs next to this
deployment's, with an identity from your cluster's CA, on port 30003 of the
VM's public address. [DEMO.md](../DEMO.md) walks through it; it is
`python demo.py --edge lab setup` once this deployment is set up.

## Variant: a lab machine as this cluster's overflow (Zenoh)

The overflow does not have to be reachable from the cluster. With

```bash
OVERFLOW="lab-machine"      # in config.env
OVERFLOW_MACHINE=""         # ssh target of the lab machine; empty: the machine running demo.py
python demo.py setup
```

a GPU machine in a lab serves as the overflow. The VMs cannot open a connection
to the lab, but the lab machine can connect out:

```text
Azure k3s cluster (the edge)                         lab
robots → zenoh-router (pod, the hub) ←── tls, outbound ── overflow server (no listener)
```

`setup` runs the usual setup, which leaves the overflow VM alone, and then:

1. writes `~/xavier-demo/overflow.env` on the robot VM. It names the overflow
   `zenoh://xavier/overflow-lab-machine` and points the robots at the hub router;
2. installs the hub (`node/zenoh_hub.sh`): a Zenoh router in the cluster,
   reached by pods in-cluster and by outside peers on port 31448 of the robot
   VM. That port admits only peers holding a certificate from this cluster's CA;
3. issues the lab machine such a certificate and starts the overflow server
   there (`--zenoh-name xavier/overflow-lab-machine --no-tcp`), connected out to
   the hub. The same certificate signs the key each Zenoh connection agrees on,
   so the robots and the server encrypt their frames end to end;
4. asks for the overflow by name from a pod in the cluster.

The lab machine needs Docker with the NVIDIA runtime, `LAB_WORKLOAD_IMAGE`,
`LAB_CHECKPOINT_DIR` (the checkpoint with `base/`), and this repository at
`LAB_REPO_DIR`. The hub's port is opened to CorpNet (or
`OVERFLOW_ALLOWED_CIDRS`) by `python demo.py deploy`. Deployments set up
before this variant need `python demo.py setup -- --rebuild-fleet
--rebuild-controller`, which adds Zenoh to the fleet image and shared-server
support to the controller. `OVERFLOW="vm"` and another `setup` go back
to the overflow VM.

The same hub serves a lab cluster that uses the overflow VM (DEMO.md), so both
directions can run at once. `python demo.py stop --overflow` stops the lab
machine's server.

## Tear down

```bash
python demo.py stop --overflow    # optional: the fleet and the overflow server
python demo.py destroy
```

Deletes the resource group and everything in it. The Terraform state in
`terraform/` holds the k3s join token and the inter-node SSH key; it stays on
your machine and is no longer useful once the deployment is gone.

## Notes

- **GPU driver.** The NVadsA10 v5 sizes are vGPUs and need Microsoft's GRID
  driver (vGPU 18.8, 570.237), which supports CUDA 12.8. The workload image's
  PyTorch is built for CUDA 13, so the servers run the `-compat` variant with
  NVIDIA's forward-compatibility library. The GRID driver's kernel module is
  unsigned, so the VMs are created without Secure Boot; a subscription policy
  that enforces Trusted Launch blocks the deployment.
- **What runs where.** The controller's server copies the fleet Job's volumes
  that are PersistentVolumeClaims, so the checkpoint is a claim on a host
  directory present on both cluster nodes. The overflow is reached on its
  private address. With `ALLOW_CORPNET` (or `OVERFLOW_ALLOWED_CIDRS`) the
  lab-cluster server's port 30003 is open to those sources too; it accepts
  only clients holding a certificate from the lab cluster's CA.
- **leisaac.** The fleet image builds LightwheelAI's leisaac at a pinned commit
  with the changes in `docker/leisaac.patch`, which add the cube scale, lift
  threshold, and randomization settings the checkpoint was evaluated with.
