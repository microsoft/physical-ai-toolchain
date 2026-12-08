# Demo: a lab cluster with an Azure overflow

Three simulated arms lift a cube with a SmolVLA policy. Two of them are
served by a GPU server the offload controller creates inside the cluster; the
third is turned away by that server's session cap and lands on an overflow
server outside the cluster, in Azure. A browser view shows which server
holds each arm and what every call costs.

This is the [Azure-only demo](azure/README.md) with its robot and offload VMs
swapped for a Kubernetes cluster of your own, two GPU nodes in a lab. The
overflow is the Azure deployment's overflow VM, borrowed: it is not part of
either cluster, so it can serve both. The same `demo.py` drives either setup.

| Role                                   | Azure-only demo                                           | This demo                                     |
|----------------------------------------|-----------------------------------------------------------|-----------------------------------------------|
| robots: Isaac Sim, the browser view    | `<prefix>-robots` VM (k3s control plane)                  | a node with an RT-core GPU (e.g. L4)          |
| offload: the in-cluster policy server  | `<prefix>-offload` VM (k3s agent)                         | a second node with a GPU (e.g. L4)            |
| overflow: the sessions the cap refuses | `<prefix>-overflow` VM, port 30002 on its private address | the same VM, port 30003 on its public address |

The overflow VM runs one server per cluster, each holding a certificate from
its own cluster's CA: a server accepts only clients with a certificate from
the same CA, and clients verify the server against theirs, so one server cannot
serve two clusters. The two demos can run at the same time.

## 1. Prerequisites

**The Azure deployment, set up.** Follow [azure/README.md](azure/README.md)
through step 7 (`python demo.py setup`): that builds the server image on the
overflow VM and puts the checkpoint there. The lab cluster reaches the VM on
its public address, port 30003, so the network security group must admit
the lab's outbound traffic: `ALLOW_CORPNET="true"` (if the lab is on CorpNet), or
the lab's NAT range in `OVERFLOW_ALLOWED_CIDRS`. A deployment made before
this guide existed has no such rule; run `python demo.py deploy` again to add
it (an in-place update of the security group).

**A Kubernetes cluster with two GPU nodes.** One renders the simulation and
needs an RT-core GPU (L4, A10, RTX); the other serves the policy. Both need the
NVIDIA container runtime registered with containerd and the `nvidia`
RuntimeClass, and the NVIDIA device plugin must advertise the serving node's
GPU. Joining a second node with `kubeadm` is standard; two traps to watch for. If
the cluster's `kubelet-config` ConfigMap pins `address:` to the first node's
IP, set `address: 0.0.0.0` in the new node's `/var/lib/kubelet/config.yaml`
and `--node-ip=<its ip>` in `kubeadm-flags.env` before the kubelet will start.
And a node that belonged to another cluster may keep CNI configuration under
`/etc/cni/net.d` (a Multus file, for example) that containerd picks ahead of the
cluster's; every pod sandbox fails until it is removed.

**A workstation** with Python 3.9 or newer and SSH to the cluster's
control-plane node and to the Azure VMs. It can be the control-plane node
itself.

## 2. Prepare the lab cluster (once)

The Azure setup builds everything on its VMs. A lab cluster is yours to
prepare: the images, the controller, the checkpoint, and the scene.

**Images.** The workload image carries LeRobot and the runtime and runs the
policy server; the fleet image carries Isaac Sim, the runtime, and the
scenes, and runs the robots. Build each where it runs, or anywhere and copy
it, then load it into that node's containerd:

```bash
# on the offload node: the workload image
cd gpu-offload/examples/so101-real-hardware
./scripts/build_container.sh --tag groot
docker save lerobot-so101:groot | sudo ctr --namespace k8s.io images import -
sudo ctr --namespace k8s.io images label docker.io/library/lerobot-so101:groot io.cri-containerd.pinned=pinned

# on the robots node: the fleet image, then its leisaac layer
cd gpu-offload/examples/so101-isaac-sim
./scripts/build_container.sh --workdir ~/so101-workshop
./scripts/build_leisaac_image.sh --workdir ~/leisaac
docker save so101-sim-fleet:leisaac | sudo ctr --namespace k8s.io images import -
sudo ctr --namespace k8s.io images label docker.io/library/so101-sim-fleet:leisaac io.cri-containerd.pinned=pinned
```

Pin every image you load this way. Nothing pulls these images, so they look
unused to the kubelet whenever no pod runs them. When the node's disk passes
85 %, its image garbage collection deletes them, and the next run fails with
`ErrImageNeverPull` or `ImagePullBackOff`. The kubelet never removes a pinned
image. After a rebuild, pin the new image again.

The overflow VM keeps the image the Azure setup gave it
(`lerobot-so101:demo-compat`, the same LeRobot build with CUDA forward
compatibility for the VM's GRID driver).

**Controller.** Build the controller image on a node, load it into that
node's containerd, and install the chart pinned to that node:

```bash
cd gpu-offload
docker build -t localhost/xavier-mutate:local -f controller/Containerfile controller
docker save localhost/xavier-mutate:local | sudo ctr --namespace k8s.io images import -
sudo ctr --namespace k8s.io images label localhost/xavier-mutate:local io.cri-containerd.pinned=pinned
helm upgrade --install xavier-platform helm/gpu-offload \
  --namespace xavier-platform --create-namespace \
  --set image.registry=localhost --set mutate.image.repository=xavier-mutate \
  --set mutate.image.tag=local --set image.pullPolicy=Never \
  --set 'mutateScheduling.nodeSelector.kubernetes\.io/hostname=<this node>'
```

**Checkpoint.** The SmolVLA lift-cube checkpoint ([how to pull
it](azure/README.md#2-get-the-checkpoint)), the `pretrained_model`
directory, at the same path on both nodes, plus the language backbone's
tokenizer and processor files under `base/`:

```bash
pip install 'huggingface_hub>=0.30,<2'
python -c "from huggingface_hub import snapshot_download; snapshot_download(
  'HuggingFaceTB/SmolVLM2-500M-Video-Instruct', revision='7b375e1b73b11138ff12fe22c8f2822d8fe03467',
  local_dir='<checkpoint>/base', allow_patterns=['*.json', '*.txt'])"
```

**Scene.** leisaac's scene assets on the robots node:
`snapshot_download('LightwheelAI/leisaac_env', local_dir='<assets>')`, about 1 GB.

## 3. Configure

The lab section of the same `config.env` the Azure deployment uses (next to
`demo.py`; start from `config.env.example`):

```bash
EDGE="lab"                         # or pass --edge lab to each command
LAB_CONTROL_HOST=""                # ssh target of the control-plane node; empty: this machine
LAB_REPO_DIR="~/physical-ai-toolchain"
LAB_ROBOTS_NODE="<robots-node>"    # Kubernetes node names
LAB_OFFLOAD_NODE="<offload-node>"
LAB_VIEW_ADDRESS="<robots-node-ip>" # the robots node, as your browser reaches it
LAB_CHECKPOINT_DIR="~/checkpoints/smolvla_lift_cube"
LAB_ASSETS_DIR="~/leisaac_env"
LAB_WORKLOAD_IMAGE="lerobot-so101:groot"
```

The Azure settings above it stay as they are: `demo.py` finds the overflow
VM from them (`nodes.json`, the Terraform state, or `az`, as `copy` does)
and logs in to it as `ADMIN_USERNAME` with your SSH key. `ROBOTS` and
`MAX_SESSIONS` apply to both setups.

The examples below pass `--edge lab`; with `EDGE="lab"` in `config.env` you
can leave it out.

## 4. Set up

```bash
python demo.py --edge lab setup
```

Writes `~/xavier-demo/nodes.env` on the control-plane node, then runs
`node/setup_lab.sh` there (over SSH with agent forwarding, or directly when
`LAB_CONTROL_HOST` is empty). Under a minute. It:

1. labels the two nodes `demo.xavier/role=robots|offload`, which the charts
   schedule by;
2. checks the GPU on the offload node, the RuntimeClass, the controller, and
   that each node lists its image;
3. creates the controller's CA if no TLS workload has yet, and the checkpoint
   volume (a read-only `hostPath` PersistentVolume and its claim; the
   controller copies claims onto the server it creates, not host paths);
4. checks that the overflow VM has the image and checkpoint, issues it an
   identity from this cluster's CA for its public address, and starts the
   second server, `lerobot-overflow-lab`, on port 30003;
5. connects to that port from the control-plane node. Pods leave the lab
   through the same NAT, so a failure here means the network security group
   does not admit the lab yet (step 1).

Safe to re-run; it replaces the lab server and its identity each time.

## 5. Launch the fleet

```bash
python demo.py --edge lab run
```

Installs the `sim-fleet` Helm chart from the control-plane node (the command
is echoed). It creates a Job that runs Isaac Sim with three arms on the
robots node. Because the Job carries the controller's `xavierconfig`
annotation, the controller creates the policy server Deployment on the
offload node, issues both sides TLS identities, and rewrites the fleet's
configuration to point at it. The server's cap is two sessions, and the
overflow is its fallback. Isaac Sim takes about a minute to load the scene;
`run` returns once the sessions are open. `-- --robots N --max-sessions M`
overrides the counts.

## 6. Watch the sessions land

```bash
python demo.py --edge lab status
```

```text
Sessions per server, from the fleet:
    [fleet] server 10.244.x.y:30001: robots [0, 1]
    [fleet] server 203.0.113.10:30003: robots [2]

The in-cluster server accepting 2 and turning the rest away:
    Server 10.244.x.y:30001 cascading load to 203.0.113.10:30003 (session cap 2 reached)
    Created batched policy session ... (1 live on this server)
    Created batched policy session ... (2 live on this server)

  => 2 robot(s) on the cluster server, 1 on the overflow (203.0.113.10:30003)
```

Each line shows the command behind it, and the overflow's own log comes from
the VM over SSH.

## 7. Open the browser view

```bash
python demo.py --edge lab view     # http://127.0.0.1:8300/, every robot in one tab
```

The page runs on your workstation; the video streams come straight from the
robots node's view ports (30211 on, one per Helm release), so
`LAB_VIEW_ADDRESS` must be reachable from your browser.

One tile per arm: its camera, a border orange for the cluster's server and
teal for the overflow, the server address, the chunk round trip, and the cubes
lifted.

### Run again in seconds: standby and restart

A fleet pod does not exit when its run ends. It releases its sessions, so the
edge servers and the overflow are free, and waits in *standby* with Isaac Sim
and the scene still loaded. Starting a fresh run then takes seconds instead of
the minutes a reinstall spends loading the simulator:

```bash
python demo.py --edge lab restart     # every pod: new sessions, counters reset; prints where each robot landed
python demo.py --edge lab standby     # end the current run now and release the sessions
```

`restart` also works while a run is going. The Restart and Standby buttons on
`demo.py view` do the same. On a restart, sessions open the way they did the
first time: the edge servers fill first and the rest go to the overflow. In the
per-robot layout each robot waits 5 s per robot number before reconnecting, so
the highest-numbered robot is the one that lands on the overflow. Each
fleet pod accepts the same requests on its view port: `POST /control/restart`,
`POST /control/standby`.

`stop` still removes the pods. Use `run` again only after changing the layout,
the image, or the number of robots.

### Variant: one pod per robot, one server per robot

```bash
python demo.py --edge lab stop
python demo.py --edge lab run --per-robot
python demo.py --edge lab status --per-robot
```

Each robot runs in its own pod. The offload node runs two unbatched server
replicas, one session each, and the third robot goes to the overflow. The
[Azure guide](azure/README.md#variant-one-pod-per-robot-one-server-per-robot)
describes how the replicas share the work without a router.

## Variant: an overflow with no inbound port (Zenoh)

Over TCP the overflow needs port 30003 open to the lab. With

```bash
LAB_OVERFLOW_TRANSPORT="zenoh"     # in config.env
python demo.py --edge lab setup
```

it needs no inbound port at all. Every connection points outward to a
[Zenoh](https://zenoh.io) router:

```text
lab cluster                                       Azure k3s cluster (robots VM)
robots → zenoh-router (pod) ── tls, outbound ──→ zenoh-router (pod, NodePort 31448)
                                                        ↑ tcp, private network
                                                  overflow server (no listener)
```

The robots reach the overflow by name, `zenoh://xavier/overflow-lab`,
instead of by address. `setup`:

1. installs the Azure router, the hub (`node/zenoh_hub.sh`, `zenohd` 1.10.1),
   in the Azure k3s cluster; its listener admits only peers holding a
   certificate from the Azure cluster's CA;
2. issues the lab router such a certificate and installs it
   (`charts/zenoh-router`) in the lab cluster;
3. restarts the lab overflow server with `--zenoh-name xavier/overflow-lab
   --no-tcp`, connected out to the Azure router's private port, and with an
   identity from the lab cluster's CA (`--tls-dir`) that signs the key each
   Zenoh connection agrees on, so the routers see only ciphertext;
4. asks for the overflow by name from a pod in the lab cluster, which tests
   the whole path.

The Azure router's port, 31448 on the robots VM, is opened to CorpNet (or
`OVERFLOW_ALLOWED_CIDRS`) by `python demo.py deploy`. `run`, `status`, and
`view` work as before; the overflow tile names `zenoh://xavier/overflow-lab`.

The same hub also lets the Azure cluster use a lab machine as *its* overflow,
the reverse direction ([azure/README.md](azure/README.md#variant-a-lab-machine-as-this-clusters-overflow-zenoh)).

TLS protects the link between the two routers. Inside each network (robot to
lab router, overflow to Azure router) the frames travel in plain text, and the
routers see them. The runtime's payload encryption works over Zenoh too
(the runtime's tests run it), which would make the payloads private end to
end, but this demo does not turn it on. The TCP setup is unchanged: put
`LAB_OVERFLOW_TRANSPORT="tcp"` back and run `setup` again.

## Cleaning up

```bash
python demo.py --edge lab stop --overflow   # the fleet, either layout, and the lab's overflow server
```

With the Zenoh variant, the two routers stay too: `helm uninstall zenoh-router
-n lerobot` here and `helm uninstall zenoh-router -n xavier-zenoh` on the
Azure robots VM remove them.

The Azure deployment keeps running, with its own overflow server; tear it down
as [its guide](azure/README.md#tear-down) describes. The node labels, the
checkpoint volume, and the controller stay in the lab cluster for the next run.
