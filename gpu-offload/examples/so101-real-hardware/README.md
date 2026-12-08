---
title: LeRobot SO-101 integration
description: Pinned LeRobot workflows, multi-architecture images, and optional Xavier offloading
ms.date: 2026-08-26
---

<!-- cspell:ignore ensembler ensembling KEEPALIVE -->

This example packages a pinned
[LeRobot](https://github.com/huggingface/lerobot) release for SO-101 episode
collection, fine-tuning, evaluation, and rollout. The image builds for both
`linux/amd64` and `linux/arm64` and includes the Xavier remoting runtime.

## 📦 Build the image

Build and load an image for the host architecture:

```bash
./scripts/build_container.sh
```

Publish one manifest containing both architectures:

```bash
./scripts/build_container.sh \
  --push \
  --platforms linux/amd64,linux/arm64 \
  --image ghcr.io/<org>/lerobot-so101
```

The amd64 image uses the CUDA-enabled PyTorch version from LeRobot's lock file.
The arm64 image replaces it with CUDA 13 wheels required by NVIDIA Thor. The
build reads the remoting package directly from `gpu-offload/runtime` through a
BuildKit named context, so the image always contains the runtime from the same
checkout. LeRobot itself is installed from the pinned
[`lerobot`](https://pypi.org/project/lerobot/) PyPI package declared in
`pyproject.toml` and locked in `uv.lock`. The extras include `groot`, so the
same image serves GR00T N1.7 fine-tunes next to ACT and Pi0.5 checkpoints.

## 🔄 Update LeRobot

Update only to an explicit reviewed release:

```bash
./scripts/update_lerobot_version.sh 0.6.2
```

The script updates `pyproject.toml`, `uv.lock`, and `.lerobot-version`. Review
the release notes, rebuild both architectures, run the workflows you use, and
then commit the changed paths.

Before you commit, check each `override-dependencies` entry in `pyproject.toml`
against the new release's dependency constraints, and remove an entry once the
release lifts the cap that required it. For example, the `Pillow==13.0.0`
override exists only because `lerobot==0.6.1` caps Pillow below 13.0.0.

## ⚙️ Configure SO-101

Edit `config/so101.env` or override values in `scripts/.env`, the repository
`.env`, or `.env.local`.

```dotenv
ROBOT_PORT=/dev/ttyACM0
TELEOP_PORT=/dev/ttyACM1
ROBOT_CAMERAS='{front: {type: opencv, index_or_path: /dev/video0, width: 640, height: 480, fps: 30}}'
```

## 🚀 Run workflows

Collect episodes:

```bash
./scripts/collect_episodes.sh \
  --repo-id <user>/so101_pickplace \
  --task "pick up the cube" \
  --num-episodes 50
```

Finetune ACT:

```bash
./scripts/finetune.sh \
  --dataset <user>/so101_pickplace \
  --policy act \
  --steps 100000 \
  --output outputs/train/act_so101
```

Evaluate in simulation:

```bash
./scripts/evaluate.sh \
  --policy outputs/train/act_so101/checkpoints/last/pretrained_model \
  --env-type pusht \
  --episodes 10
```

Run directly on the robot:

```bash
./scripts/rollout.sh \
  --policy /policies/act_so101 \
  --task "pick up the cube" \
  --duration 60
```

Each workflow accepts native LeRobot overrides after `--`.

## ☸️ Kubernetes rollout

The Helm Job is suspended by default so installation cannot move the robot.
Override policy, calibration, devices, cameras, image repository, and node
placement in a values file or with Helm arguments.

Load a locally built image into a containerd-based development cluster:

```bash
IMAGE=lerobot-so101:0.6.1 ./scripts/load_image_into_k8s.sh
```

Install the suspended Job:

```bash
./scripts/install_k8s_rollout.sh \
  --set hostPaths.policy=/path/to/policy \
  --set hostPaths.calibration=/path/to/calibration
```

Start it after checking the physical workspace:

```bash
./scripts/start_k8s_rollout.sh
```

## 🖥️ Offloaded inference

Enable transparent Xavier offloading during installation and startup:

```bash
./scripts/install_k8s_rollout.sh --offload \
  --set hostPaths.policy=/path/to/policy \
  --set hostPaths.calibration=/path/to/calibration

./scripts/start_k8s_rollout.sh --offload
```

Use `charts/lerobot-rollout/values.example.yaml` as a starting point. Adapt its image, policy,
calibration, serial-device, and camera values to the target host. The checked-in
file demonstrates a two-camera SO-101 configuration; it is not tied to a host
named Thor or to the devices and paths available on another system.

```bash
./scripts/install_k8s_rollout.sh \
  --values charts/lerobot-rollout/values.example.yaml

./scripts/start_k8s_rollout.sh \
  --values charts/lerobot-rollout/values.example.yaml
```

The chart adds the `xavier: "true"` opt-in label and an ACT `remote.yaml`
ConfigMap. Policy loading and `ACTPolicy.select_action` execute in the generated
server deployment. The application container retains robot and camera I/O.

With `offload.rawObservation.enabled=false`, the example runs LeRobot's pinned
upstream synchronous inference code without modifying it. The GPU offload runtime
transparently intercepts the configured policy load and
`ACTPolicy.select_action` calls, demonstrating that an existing application can
use GPU offload without source changes.

Validate policy loading and one synthetic action without opening robot devices:

```bash
./scripts/install_k8s_rollout.sh --offload \
  --set job.suspend=false \
  --set validation.enabled=true
```

Benchmark synthetic sensor observations without opening robot devices:

```bash
# Direct GPU inference
./scripts/install_k8s_rollout.sh \
  --set job.suspend=false \
  --set benchmark.enabled=true \
  --set-string 'resources.limits.nvidia\.com/gpu=1'

# Plaintext GPU offload
./scripts/install_k8s_rollout.sh --offload \
  --set job.suspend=false \
  --set benchmark.enabled=true \
  --set offload.encryption=false

# AES-GCM GPU offload (default)
./scripts/install_k8s_rollout.sh --offload \
  --set job.suspend=false \
  --set benchmark.enabled=true
```

The benchmark defaults to 10 warm-up calls followed by 100 measured calls. It
generates deterministic state and camera observations from the policy feature
configuration and reports mean, p50, p95, p99, maximum, and throughput. Separate
summaries identify calls that refill the policy action chunk and calls served
from the existing action queue.

Override `benchmark.calls`, `benchmark.warmupCalls`, and `benchmark.seed` to
change the workload. Direct mode requires a GPU limit on the client Job.
Offloaded modes request the GPU only for the generated server Deployment.
AES-GCM peer authentication and encryption are enabled by default. Set
`offload.encryption=false` only for trusted development environments that
require plaintext RPC.

Use a Pi0.5 checkpoint by selecting its policy class and mounting an existing
claim:

```bash
./scripts/install_k8s_rollout.sh --offload \
  --set job.suspend=false \
  --set benchmark.enabled=true \
  --set policyVolume.existingClaim=so101-pi05-model \
  --set rollout.policyPath=/policies/pi05_so101 \
  --set offload.remoteClass=lerobot.policies.pi05.modeling_pi05/PI05Policy
```

The same Pi0.5 overrides apply to direct and encrypted runs. Omit `--offload`
and request a client GPU for direct mode; add
`--set offload.encryption=false` only for plaintext offload.

Run the opt-in Pi0.5 latency regression procedure after runtime or controller
changes:

```bash
cd gpu-offload
PI05_TEST_POLICY_PVC=<pi05-model-claim> \
  mise run e-runtime-30-test-pi05-kubernetes
```

The procedure builds the LeRobot image from the current runtime checkout and
runs direct, plaintext offload, AES-GCM offload, and plaintext batch-size-1
benchmarks. It rejects mean latency above the checked-in September 21, 2026
reference by more than 15%. It also requires batch-size-1 mean and refill
latency to remain within 15% of plaintext offload. Override the thresholds with
`PI05_TEST_MAX_REGRESSION_PERCENT` and
`PI05_TEST_BATCH1_TOLERANCE_PERCENT`. The client and offload server each
request 32 GiB of memory by default; on smaller nodes pass
`--client-memory 8Gi,24Gi --server-memory 24Gi,40Gi` (request,limit) or set
`PI05_TEST_CLIENT_MEMORY` and `PI05_TEST_SERVER_MEMORY`, otherwise the server
pod stays Pending with "Insufficient memory" and the run times out.

Enable aggregated control-loop timing for a rollout:

```bash
./scripts/install_k8s_rollout.sh --offload \
  --set rollout.timing.enabled=true \
  --set rollout.timing.reportEvery=100
```

Timing summaries report mean, p50, p95, and maximum latency for camera access,
serial reads and writes, observation preparation, remote policy calls, action
dispatch, and related control-loop stages. Timing is disabled by default.

Move image conversion and the policy processor pipeline to the offload server:

```bash
./scripts/install_k8s_rollout.sh --offload \
  --set offload.rawObservation.enabled=true
```

This mode sends compact `uint8` camera tensors instead of normalized `float32`
tensors. The runtime adapter `remoter.adapters.lerobot_raw_observation` moves
image preparation and the policy processor pipeline to the server without
changing the pinned LeRobot package. It demonstrates an optional optimization
that requires only a small integration wrapper when transparent method offload
does not provide enough throughput.
This mode applies only to synchronous inference and is disabled by default.

### Batched shared policy

Serve several robots from one policy instance with dynamic batching:

```bash
./scripts/install_k8s_rollout.sh --offload \
  --set offload.batched.enabled=true
```

The client code is unchanged. The `remote.yaml` ConfigMap adds a `stubs` block
that maps the policy class and its load function to the runtime's LeRobot
adapter, `remoter.adapters.lerobot`, on the server. The adapter is a thin
policy surface over `remoter.batching`, which any framework can reuse:

- `SharedPolicy` loads the weights once per pretrained path and owns a
  `BatchScheduler`. The scheduler waits `offload.batched.maxWaitMs` after the
  first pending request, merges up to `offload.batched.maxBatch` compatible
  observations, and runs `predict_action_chunk` once for the group.
- `BatchedPolicy` is the per-client session returned by the load function. It
  owns the action queue or temporal ensembler behind `select_action` and
  `reset`, so one robot never consumes or clears another robot's actions.

The server accepts only the policy methods listed in
`offload.policyCallableMethods`; batched mode appends `get_batching_stats`.
The server logs the cumulative batch-size histogram and forward time per batch
every `offload.batched.logEveryS` seconds, and a client can read the same
counters through the `batching_stats` attribute of its policy proxy.

Batched mode forces the stage to `perclient: false`, drops `singleinstance` from
the load function so every client receives its own session, and sizes the
server thread pool with `offload.batched.serverThreads` because each robot holds
one worker while it waits for a batch.

Every Helm release still creates its own server Deployment. To place a second
robot on the first robot's server, point the second release at the Job that
owns the server and skip Deployment creation:

```bash
RELEASE=so101b ./scripts/install_k8s_rollout.sh --offload \
  --set offload.batched.enabled=true \
  --set offload.encryption=false \
  --set offload.server.sharedWorkload=so101a-lerobot-rollout
```

`sharedWorkload` sets `SERVERLABEL` on the client container and
`noserverdeployment: true` in the stage.

**Keeping the server after the first robot leaves.** By default the server
belongs to the release that created it, and uninstalling that release removes it
for everyone. Install the first release with `offload.server.shareable=true` (and
`offload.tls=true`): its server then holds its own copy of the configuration,
certificate, and service account, and each release that joins with
`sharedWorkload` becomes one of the server's owners. Kubernetes keeps the server
while any owner remains and removes it, with everything it owns, when the last
release is uninstalled. Robots can then come and go in any order: after the
creating release is uninstalled the server keeps its pod and its sessions, and
uninstalling the last release removes the server, its ConfigMap, Secret,
ServiceAccount, Role, RoleBinding, and NetworkPolicy.

```bash
RELEASE=so101a ./scripts/install_k8s_rollout.sh --offload --set offload.tls=true \
  --set offload.batched.enabled=true --set offload.server.shareable=true
RELEASE=so101b ./scripts/install_k8s_rollout.sh --offload --set offload.tls=true \
  --set offload.batched.enabled=true --set offload.server.sharedWorkload=so101a-lerobot-rollout
```

The controller needs a newer ClusterRole for this (create on ConfigMaps,
ServiceAccounts, Roles, and RoleBindings); upgrade the `gpu-offload` chart
together with the controller image. Both releases must run in the same
namespace and either use mutual TLS (`offload.tls=true`, see below) or run
plaintext RPC: the controller binds each AES-GCM key Secret to the workload
that created it, so a joining release cannot mount the owner's key, and the
chart rejects `sharedWorkload` with the key-based encryption alone. Each
session is pinned to the pod that created it, and batching happens among the
sessions on one pod.

The overflow target does not have to be a replica in the cluster. Start a
batched server anywhere the clients can reach, for example on a cloud GPU, and
list it in `offload.batched.overflowServers`; a full stage tries its replicas
first and then the overflow servers, and the client talks to whichever server
holds its session from then on. A busy server does not load the session on the
client's behalf: it answers the load with a redirect, and the client's runtime
repeats the load at the sibling, so the session belongs to the client's own
connection and is released the moment that client disconnects. A relayed load
would be co-owned by the busy server's connection to the sibling, which in a
long-lived stage never closes, and the session would outlive its robot. The
example includes a launcher that runs the same image as a standalone server
with Docker and prints its endpoint:

```bash
ENDPOINT=$(./scripts/run_overflow_server.sh \
  --policy /path/to/act_so101 --max-sessions 4)

./scripts/install_k8s_rollout.sh --offload \
  --set offload.batched.enabled=true \
  --set offload.encryption=false \
  --set offload.batched.maxSessions=4 \
  --set "offload.batched.overflowServers[0]=${ENDPOINT}"
```

Overflow servers are outside the controller's key management, so with the
key-based encryption the stage must run with `offload.encryption=false` and
the overflow server speaks plaintext. With mutual TLS the launcher takes an
identity issued from the cluster CA instead (`--tls-dir`, see below). Calls
pinned to a session, including one on an overflow server, survive rewrites of
the in-cluster routing table. Stop the server with
`./scripts/run_overflow_server.sh --stop`.

The session cap is not the only trigger. A stage can also cascade on
*pressure*: the GPU it runs on, or a metric it reads from any JSON endpoint.
The check runs on every session load, before the cap, and a load that trips it
takes the same path as a full server, replicas first and then overflow servers.
Sessions already on the server stay there. Three optional settings, each
disabled at 0 or empty, control the trigger. A load cascades while:

- `offload.batched.gpuMemoryMaxPercent`: used memory on the pod's GPU, read
  through `torch.cuda.mem_get_info`, is above the percentage.
- `offload.batched.gpuUtilizationMaxPercent`: `nvidia-smi` utilization on the
  pod's GPU is above the percentage.
- `offload.batched.pressureUrl`: the JSON field `pressureKey` (default
  `pressure`) served at the URL is above `pressureMax`.

GPU readings are per node, so the trigger pays off when the overflow target sits
on a different node or outside the cluster; replicas that share the overloaded
GPU trip the same threshold and pass the load on. An endpoint that stops
answering does not block loads: the reading is skipped with a warning, and the
stage falls back to the session cap. `remoter.batching.metrics_server` in the
runtime is a standard-library metrics endpoint whose `PUT` merges a JSON
object into the metric, so a test can push a server into overload and back
without real GPU load:

```bash
PRESSURE_URL=$(./scripts/run_pressure_server.sh)      # http://<host>:30003/

./scripts/install_k8s_rollout.sh --offload \
  --set offload.batched.enabled=true \
  --set offload.encryption=false \
  --set "offload.batched.pressureUrl=${PRESSURE_URL}" \
  --set-string offload.batched.pressureMax=0.8 \
  --set "offload.batched.overflowServers[0]=${ENDPOINT}"

./scripts/run_pressure_server.sh --set '{"pressure": 0.95}'   # new loads cascade
./scripts/run_pressure_server.sh --set '{"pressure": 0.1}'    # new loads stay local
```

The server log names the trigger, for example
`cascading load to 192.168.1.20:30002 (pressure metric 0.95 above 0.8)`, and
`get_batching_stats()` reports the current readings under `pressure`. Any
service that answers `GET` with JSON works in place of the test server; nested
fields use a dotted `pressureKey` such as `gpu.memory_percent`.

### Serving other checkpoints

A server loads whatever checkpoint the client names, with the class in
`offload.remoteClass`; the runtime adapter adds three conventions so one
checkpoint directory runs unchanged on the stage, on an overflow server, and
on a smaller cloud GPU:

- **Bundled base model.** A config that names its base model by hub id
  (GR00T's `base_model_path`) is pointed at `<checkpoint>/base/` when that
  directory exists, so servers need no hub access or cache.
- **Config overrides.** `offload.policyConfigOverrides` (env
  `LEROBOT_POLICY_CONFIG_OVERRIDES`, a JSON object) sets checkpoint config
  fields before the load; `offload.preprocessorOverrides`
  (`LEROBOT_PREPROCESSOR_OVERRIDES`, keyed by processor step name) sets
  processor step fields, which is how a step that fetches tokenizer assets by
  hub id reads them from files shipped with the checkpoint instead. An unknown
  config field is an error, not a silent no-op.
- **Parameter dtype.** `offload.policyDtype` (`LEROBOT_POLICY_DTYPE`) casts
  the loaded parameters. A cast load is staged in host memory first, because
  LeRobot streams the safetensors file to the target device and a 12.6 GB fp32
  file does not fit a 12 GB GPU before any cast could run.

**Chunks cross the wire once.** Chunked policies (ACT, Pi0.5, SmolVLA,
GR00T) predict `n_action_steps` actions per forward pass and pop them one per
tick. The raw observation engine runs such policies in chunk mode: one
`predict_action_chunk`, the whole chunk post-processed together, and a
`get_action_chunk` call that hands every executable action to the client at
once. On the client, `QueuedActionEngine` (in `remoter.adapters.lerobot_stubs`,
torch only) keeps LeRobot's one-action-per-call `get_action` while calling
the server only when its queue is empty, so a robot ships its camera frames
once per chunk instead of once per tick, so camera transfer is paid once per
chunk rather than on every action. The rollout
patch wraps the engine in it automatically, and the simulator client does the
same. Relative-action policies (GR00T N1.7 fine-tunes) require chunk mode,
because their `select_action` refuses to decode cached actions against newer
states; policies that ensemble across chunks (ACT with
`temporal_ensemble_coeff`) or execute one action per prediction keep the
upstream per-step path, and their chunk is one row. In batched mode GR00T's
requests run one per forward pass because their preprocessed inputs
(flattened image patches) cannot be concatenated across robots; the session
cap and cascade still apply.

The GR00T SO-101 example in [`../so101-isaac-sim`](../so101-isaac-sim/README.md#-a-sim-trained-policy-gr00t-n17)
uses all of these:

```bash
./scripts/install_k8s_rollout.sh --offload \
  --set offload.remoteClass=lerobot.policies.groot.modeling_groot/GrootPolicy \
  --set offload.policyConfigOverrides.model_params_fp32=false \
  --set offload.policyConfigOverrides.n_action_steps=16 \
  --set offload.preprocessorOverrides.groot_n1_7_vlm_encode_v1.model_name=/policy/base/processor \
  --set offload.policyDtype=bfloat16

# --set turns 0.01 into a string; pass typed values as JSON
./scripts/install_k8s_rollout.sh --offload \
  --set-json 'offload.policyConfigOverrides={"n_action_steps": 1, "temporal_ensemble_coeff": 0.01}'

./scripts/run_overflow_server.sh --policy /path/to/checkpoint \
  --remote-class lerobot.policies.groot.modeling_groot/GrootPolicy \
  --policy-config-overrides '{"model_params_fp32": false, "n_action_steps": 16}' \
  --preprocessor-overrides '{"groot_n1_7_vlm_encode_v1": {"model_name": "/policy/base/processor"}}' \
  --policy-dtype bfloat16
```

### Mutual TLS

`offload.encryption=true`, the default, encrypts every frame with AES-GCM
under a key the controller issues per workload. That key is exactly what stops
two workloads from sharing a server and what an overflow server outside the
cluster cannot have. `offload.tls=true` replaces it with mutual TLS 1.3 on
every RPC connection:

- The controller creates a certificate authority on first use, kept as a
  Secret in its own namespace, and issues each workload a certificate from it.
  Client containers and the generated server mount `ca.crt`, `tls.crt`, and
  `tls.key` and get `REMOTER_TLS_CA`, `REMOTER_TLS_CERT`, and
  `REMOTER_TLS_KEY`; the CA key never leaves the controller.
- Both ends verify the peer's chain against the CA and the namespace the
  certificate names, so a shared server accepts a joining release in its
  namespace, and a client redirected to a sibling or overflow server connects
  only if that server proves a cluster-issued certificate for the same
  namespace. Servers are addressed by IP, so hostname verification is off.
- With `tls` on, the chart renders `encryption: false` because TLS already
  covers the stream. Per frame it costs about as much as the AES-GCM layer it
  replaces, plus a handshake once per connection.

```bash
./scripts/install_k8s_rollout.sh --offload \
  --set offload.tls=true \
  --set offload.batched.enabled=true

RELEASE=so101b ./scripts/install_k8s_rollout.sh --offload \
  --set offload.tls=true \
  --set offload.batched.enabled=true \
  --set offload.server.sharedWorkload=so101a-lerobot-rollout
```

An overflow server outside the cluster needs an identity from the same CA.
`scripts/issue_tls_identity.sh` reads the CA Secret through `kubectl`, signs a
certificate with `openssl`, and writes `ca.pem`, `cert.pem`, and `key.pem`;
the launcher mounts them and turns TLS on:

```bash
./scripts/issue_tls_identity.sh --out /tmp/overflow-tls --ip 192.168.1.20 \
  --workload-namespace <robots-namespace>
ENDPOINT=$(./scripts/run_overflow_server.sh --tls-dir /tmp/overflow-tls \
  --policy /path/to/act_so101 --max-sessions 4)
```

A cloud VM's GPU driver may be older than the CUDA runtime the image's torch
was built for; Azure's GRID driver for the `NVadsA10_v5` series exposes CUDA
12.8 against torch's 13.0, and the first load fails with a driver-too-old
error. `docker/Dockerfile.cuda-compat` layers NVIDIA's forward-compatibility
library onto the image so it runs there unchanged; pass the resulting tag to
the launcher with `--image`. This works on datacenter GPUs only.

Certificates are valid for a year (`XAVIER_TLS_CERT_DAYS` on the controller)
and are not rotated automatically yet; recreate the workload to reissue.
The controller's CA is one trust domain for the cluster: any workload that
runs with `tls: true` may connect to any TLS server it can reach, and
NetworkPolicy remains the tool for keeping namespaces apart.

When the server that holds a session disappears, the client fails fast rather
than hanging: the call in flight and every later call on that session raise
`remoter.ServerLostError` as soon as the connection drops, and a reconnect to
an address that no longer answers gives up after `REMOTER_CONNECT_TIMEOUT_S`
seconds (default 10) instead of sitting in the kernel's retry window. With
`tls`, the handshake has the same deadline on both sides, so neither a server
that stalls mid-handshake nor a peer that connects and goes silent holds a
thread. The
control loop should treat that error as "stop the robot"; automatic re-homing
of a session onto another server is deliberately not attempted. The reverse
direction is covered as well: every connection probes an idle peer with TCP
keepalive (`REMOTER_KEEPALIVE_IDLE_S`, default 30, then
`REMOTER_KEEPALIVE_INTERVAL_S` x `REMOTER_KEEPALIVE_COUNT`, default 10 x 3), so
a client whose FIN never arrived, for example a pod lost with its node, is
noticed within about a minute and the sessions it owned are released instead
of holding capped slots forever. Set the idle time to 0 to disable it.

Batched mode composes with the raw observation path. Enable both and the
server-side `RawObservationSyncInferenceEngine` calls `select_action` on the
client's `BatchedPolicy` session:

```bash
./scripts/install_k8s_rollout.sh --offload \
  --set offload.batched.enabled=true \
  --set offload.rawObservation.enabled=true
```

Batches form only when robots need a model forward pass in the same window.
With the ACT default `n_action_steps: 100`, each robot refills once per chunk,
so the gain is memory rather than throughput. Configurations that call the model
every tick, such as `n_action_steps: 1` or temporal ensembling, batch on most
iterations. RTC inference is not supported.

Measure batching from one pod with several concurrent sessions:

```bash
./scripts/install_k8s_rollout.sh --offload \
  --set job.suspend=false \
  --set benchmark.enabled=true \
  --set benchmark.script=batched \
  --set benchmark.sessions=2 \
  --set benchmark.durationSeconds=30 \
  --set offload.batched.enabled=true \
  --set offload.rawObservation.enabled=true
```

`docker/batched_inference_benchmark.py` runs one baseline session with the
server idle, then `benchmark.sessions` threads for `benchmark.durationSeconds`.
It overrides `n_action_steps` with `benchmark.nActionSteps` (default 1) so every
call needs a forward pass, and prints `BATCHED_BENCHMARK` lines with per-session
latency, aggregate throughput, and the server batch histogram.

Compare a fleet of single-session pods on one shared server against per-client
servers:

```bash
cd gpu-offload
BATCHED_TEST_POLICY_HOST_PATH=/path/to/act_so101 \
  mise run h-so101-20-test-batched-kubernetes
```

The procedure builds the image, runs `shared` and `perclient` modes with four
client pods each, and fails when the shared server delivers more than 30% less
total throughput than the per-client servers or never forms a batch of two.
The policy must reach the server pod: pass `BATCHED_TEST_POLICY_PVC=<claim>`
for a read-only PVC, or make sure the host path is listed in the controller's
`mutate.allowedHostPaths`, because the webhook drops any other host path from
the generated server and the load then fails with a Hugging Face repo-id error.
Override the shape with `--pods`, `--sessions`, `--duration`, and
`--max-wait-ms`, add `--server-replicas 2 --max-sessions 1` to exercise the
cascade across replicas or `--max-sessions 1 --overflow-server HOST:PORT` to
push the second pod onto a standalone server, add
`--pressure-url URL --pressure-max 0.8` to drive the cascade from the metrics
endpoint instead of the cap, `--tls true` to run every connection over mutual
TLS, and pass `--remote-class` for a Pi0.5 checkpoint; run
`scripts/test-batched-kubernetes-fleet.sh --help` for the full option list.
Threads inside one pod serialize on that pod's interpreter lock, so use one
session per pod when the question is server capacity.

## 📊 Results

See [raw observation offload results](results/README.md) for real-hardware
`float32` and `uint8` timing tables, batched shared-server measurements,
measurement methodology, and analysis.
