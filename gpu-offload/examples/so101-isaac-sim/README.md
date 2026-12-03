# SO-101 Simulated Fleet on Isaac Sim

<!-- cspell:ignore livestream WebRTC tcpdump -->

Simulated SO-101 arms in NVIDIA Isaac Sim as clients of the GPU offload
server. Each simulated robot is one policy session: it ships its joint state
and two camera frames every control step and receives a joint-position
action, exactly like the real arm in
[`so101-real-hardware`](../so101-real-hardware). Because the robots are
simulated, the example does two things hardware cannot: it runs without an
arm on the bench, and it runs dozens of robots at once against one server, so
batching, the session cap, and the cascade to an overflow server can be
watched and measured at fleet scale.

## 🧭 Topology

| Role                       | Where                           | Why                                                                   |
|----------------------------|---------------------------------|-----------------------------------------------------------------------|
| Simulated robots (clients) | A host with an RT-core GPU      | Isaac Sim renders the scene and cameras; the runtime client runs here |
| Primary offload server     | The Kubernetes cluster          | The controller-managed stage with batching, TLS, and the checkpoint   |
| Overflow server            | Any GPU host, on or off cluster | Takes the loads the primary refuses; a cloud VM plays this role       |

The simulator host sits outside the cluster, like a real robot's compute would.
The chart exposes the stage on a node port for it, admits its address through
the server NetworkPolicy, and registers a LeRobot-free client surface so the
simulator needs only Isaac Sim and the runtime. With `offload.tls=true` the
simulator authenticates with a certificate from the cluster CA and only talks
to servers holding one.

## 🤖 Policies and scenes covered

| Policy                         | Scene                  | Units, cameras                  |
|--------------------------------|------------------------|---------------------------------|
| Pi0.5, real-camera checkpoint  | workshop vials to rack | follower, `top`/`wrist`         |
| GR00T N1.7-3B sim fine-tune    | workshop vials to rack | degrees, `external`/`wrist`     |
| ACT trained on the course data | workshop vials to rack | follower, `external_D455`/`ego` |
| SmolVLA lift-cube fine-tune    | leisaac lift cube      | follower, `front`/`wrist`       |

Each row uses the same client, launcher, chart, and cascade; the sections
below describe how each is wired.

## 🧱 What is in here

| Path                              | Purpose                                                                                      |
|-----------------------------------|----------------------------------------------------------------------------------------------|
| `docker/sim_fleet.py`             | The fleet client: N Isaac Lab environments, one policy session each                          |
| `docker/Dockerfile`               | NVIDIA's Sim-to-Real SO-101 workshop image plus the remoter runtime                          |
| `docker/Dockerfile.leisaac`       | The fleet image plus LightwheelAI's leisaac tasks, for the lift-cube scene                   |
| `scripts/build_container.sh`      | Clones the workshop at a pinned commit, fetches its LFS assets, builds both images           |
| `scripts/run_sim_fleet.sh`        | Writes the client `remote.yaml` and runs the fleet against a server                          |
| `charts/sim-fleet`                | Helm chart that runs the fleet as a Job in the cluster; the controller creates its server    |
| `scripts/ship_overflow_server.sh` | Copies the workload image, checkpoint, and launcher to a Docker host and starts the overflow |
| `scripts/fleet_view_url.sh`       | Prints the browser view address of a sim-fleet release                                       |
| `demo.py`, `config.env.example`   | Drives the demo from any workstation: deploy, copy, setup, run, status, view, stop           |
| `node/`                           | Setup, launch, and status scripts `demo.py` runs on the cluster's control-plane node         |
| `azure/`                          | The demo on three Azure VMs: Terraform and its guide                                         |
| `DEMO.md`                         | The demo on a lab cluster of your own, with the Azure deployment's overflow VM               |
| `scripts/build_leisaac_image.sh`  | Builds the leisaac fleet image from upstream leisaac plus `docker/leisaac.patch`             |
| `results/`                        | Example camera frames from the scenes, used as illustrations below                           |

The scene, robot USD, and tasks come from
[isaac-sim/Sim-to-Real-SO-101-Workshop](https://github.com/isaac-sim/Sim-to-Real-SO-101-Workshop):
the vial-to-rack task with two 640x480 cameras, an ego camera on the gripper
and an external D455, which `--camera-map` names for the checkpoint (`wrist`
and `top` for the real-camera SO-101 checkpoints, `wrist` and `external` for
the GR00T sim checkpoint). `--state-units` picks the joint convention:
LeRobot follower units scaled through the workshop's interface tables, or
degrees with a gripper percentage as the sim-trained checkpoints use.

The client imports nothing from LeRobot. It uses `remoter.adapters.lerobot_stubs`
from the runtime, and `remote.yaml` maps those stand-ins to the server
implementations: the checkpoint is loaded by path on the server, the raw
observation engine prepares frames and runs the policy there, and the
simulator only moves tensors. The simulator's LeRobot version therefore does
not matter, which is what makes the workshop image usable as is.

## 🚀 Run it

**1. Serve the policy in the cluster.** Install the rollout chart with the
client Job suspended (the default), the stage exposed to the simulator host,
and TLS on. Replace the CIDR with the simulator host's address as the pods see
it:

```bash
cd ../so101-real-hardware
./scripts/install_k8s_rollout.sh --offload \
  --set image.tag=<tag> \
  --set policyVolume.existingClaim=so101-pi05-model \
  --set rollout.policyPath=/policy \
  --set offload.remoteClass=lerobot.policies.pi05.modeling_pi05/PI05Policy \
  --set offload.tls=true \
  --set offload.batched.enabled=true \
  --set offload.externalClients.enabled=true \
  --set 'offload.externalClients.cidrs[0]=192.168.1.20/32'
```

The stage listens on node port `offload.externalClients.nodePort` (30011).

**2. Give the simulator host an identity.** On a machine with `kubectl`:

```bash
../so101-real-hardware/scripts/issue_tls_identity.sh \
  --out ./sim-client-tls --name so101-sim-fleet --ip 192.168.1.20 \
  --workload-namespace <release-namespace>
```

Copy the directory to the simulator host.

**3. Build the fleet image on the simulator host.** It needs Docker with the
NVIDIA container toolkit, access to GitHub and nvcr.io, and about 40 GB of disk:

```bash
./scripts/build_container.sh
```

**4. Run the fleet.** Two arms, headless, for a minute:

```bash
./scripts/run_sim_fleet.sh --server <node-ip>:30011 --tls-dir ./sim-client-tls \
  --envs 2 --duration 60
```

The client prints which server each robot's session landed on, a status line
every ten seconds, and a `SIM_FLEET_REPORT=` JSON line with per-robot latency
at the end; the same report lands in `outputs/sim_fleet_report.json`.

## 🎥 Watch it

Two views are available, and they compose.

**Browser view, TCP only.** `--web-port 8211` serves a page from the simulator
host with one tile per arm: its external camera as an MJPEG stream, a border
in the color of the server holding its session, and the server address and
the latest server round trip drawn into the frame, with call counts and mean
and p95 round-trip latency under each tile. Actions popped from the
client-side queue are not round trips and are not counted, so for a chunked
policy the numbers describe one call per chunk. It needs only that one TCP
port, so it works from networks that block UDP, and it shows what the 3D
scene cannot: which server serves which arm and what each call costs.

**3D scene, WebRTC.** `--livestream` streams the whole scene to the
[Isaac Sim WebRTC Streaming Client](https://docs.isaacsim.omniverse.nvidia.com/latest/installation/manual_livestream_clients.html).
The viewer needs TCP 49100 and UDP 47998 to the simulator host, one viewer at a
time; the launcher sets the address the stream advertises (`--public-ip`,
defaulting to the host's first address), because Isaac Lab's default of
127.0.0.1 leaves a remote viewer connected but blank. If the client connects
and stays blank, UDP is being filtered on the way in; a capture on the host
with `tcpdump -ni any "udp and dst port 47998"` settles it in a few seconds.

Add `--color-by-server` and each arm is painted by the server holding its
session, which makes a cascade visible in both views: start an overflow server
with [`run_overflow_server.sh --tls-dir`](../so101-real-hardware/scripts/run_overflow_server.sh),
give the stage a session cap, and the arm that overflows changes color.

```bash
./scripts/run_sim_fleet.sh --server <node-ip>:30011 --tls-dir ./sim-client-tls \
  --envs 4 --duration 300 --web-port 8211 --livestream --color-by-server
```

## 📈 Stress it

Without the stream, the same client is a load generator. A LeRobot policy
needs only the RGB channels, so disabling the depth and segmentation
annotators raises the simulator's step rate. Run `--envs 16` or `--envs 32`
headless against a capped stage with an overflow server to measure where
sessions land and what each server delivers.

The loop steps at a fixed control rate (`--control-hz`, default 30) and keeps
one policy call in flight per arm, applying the newest action and reusing the
last one when the policy is late, as a real 30 Hz controller does. `--lockstep`
instead makes every simulator step wait for all arms' actions. The report
counts stale steps, where an arm reused its previous action because its call
had not returned, and action age, how many steps an action was reused before a
fresh one arrived. When the simulator itself cannot reach the control rate,
putting the overflow server on its own GPU rather than the simulator's helps.

## ☁️ Cloud overflow

The overflow server can run on a cloud VM, for example an Azure
`NVadsA10_v5`. Run the standalone server there with
`run_overflow_server.sh --tls-dir --max-batch 4` on an identity issued for the
VM's public address, and keep a session cap on the stage with the VM as its
overflow. The port rule on the VM must admit the address Azure sees for the
simulator host, which behind a NAT pool may not be the one a public echo
service reports.

For a camera-driven policy, most of a cloud call's cost is shipping the
frames over the wide-area link. For chunked policies the runtime hands a
client every executable action of a chunk in one call (`get_action_chunk`)
and the client pops them from a local queue (`QueuedActionEngine`, see
[Serving other checkpoints](../so101-real-hardware/README.md#serving-other-checkpoints)),
so frames leave the simulator once per chunk instead of once per tick.
Latency in the browser view and the report is the chunk call only; queue pops
never leave the host and are not counted.

If the VM's GRID driver exposes an older CUDA than the image's torch needs,
run the image with NVIDIA's forward-compatibility library added by
[`Dockerfile.cuda-compat`](../so101-real-hardware/docker/Dockerfile.cuda-compat).

## 🧪 A sim-trained policy: GR00T N1.7

The Pi0.5 and ACT checkpoints in this repository were trained on real cameras;
in the simulator they move the arm without completing the task. NVIDIA
published a LeRobot-format GR00T N1.7 fine-tune for exactly this scene,
[`sreetz-nv/so101_newton_dr500_vision_h32_b32_50k_20260925`](https://huggingface.co/sreetz-nv/so101_newton_dr500_vision_h32_b32_50k_20260925):
3.14 B parameters (Pi0.5 is 3.3 B), trained on 500 simulated episodes, 92/100
successes in the publisher's evaluation with 16 of each 32-step chunk
executed. Its state and actions are arm joints in degrees and a gripper
percentage, its cameras are `external` and `wrist`, and its actions are
relative to the observed state, which is why the runtime adapter decodes whole
chunks for it (see [Serving other checkpoints](../so101-real-hardware/README.md#serving-other-checkpoints)).

**Prepare the checkpoint directory once.** Download the fine-tune, its base
model into `base/`, and the backbone's tokenizer and image-processor files into
`base/processor/`. The backbone repository `nvidia/Cosmos-Reason2-2B` is gated;
its processor files are byte-identical to those of `Qwen/Qwen3-VL-2B-Instruct`
(same tokenizer, chat template, and image-processor configuration), which is
what the snippet fetches. With a token for the gated repository, download from
it instead.

```bash
python - <<'PY'
import os
from huggingface_hub import snapshot_download
out = os.path.expanduser("~/checkpoints/groot_so101")
snapshot_download("sreetz-nv/so101_newton_dr500_vision_h32_b32_50k_20260925", local_dir=out)
snapshot_download("nvidia/GR00T-N1.7-3B", local_dir=f"{out}/base")
snapshot_download("Qwen/Qwen3-VL-2B-Instruct", local_dir=f"{out}/base/processor",
                  allow_patterns=["*.json", "merges.txt"], ignore_patterns=["model*"])
PY
```

Expose it to the cluster like the Pi0.5 checkpoint (a read-only `hostPath`
PersistentVolume bound to a claim) and copy the directory to any overflow
host; nothing in it is machine-specific.

**Serve it.** The stage install is the one above with the GR00T class, the
bundled-processor override, bf16 parameters, and 16-step execution; an
overflow server takes the same settings as flags:

```bash
./scripts/install_k8s_rollout.sh --offload \
  --set-string image.tag=<tag> \
  --set policyVolume.existingClaim=so101-groot-model \
  --set rollout.policyPath=/policy \
  --set offload.remoteClass=lerobot.policies.groot.modeling_groot/GrootPolicy \
  --set offload.policyConfigOverrides.model_params_fp32=false \
  --set offload.policyConfigOverrides.n_action_steps=16 \
  --set offload.preprocessorOverrides.groot_n1_7_vlm_encode_v1.model_name=/policy/base/processor \
  --set offload.policyDtype=bfloat16 \
  --set offload.tls=true --set offload.batched.enabled=true \
  --set offload.externalClients.enabled=true --set 'offload.externalClients.cidrs[0]=<sim-host>/32'

../so101-real-hardware/scripts/run_overflow_server.sh --tls-dir <identity> \
  --policy ~/checkpoints/groot_so101 \
  --remote-class lerobot.policies.groot.modeling_groot/GrootPolicy \
  --policy-config-overrides '{"model_params_fp32": false, "n_action_steps": 16}' \
  --preprocessor-overrides '{"groot_n1_7_vlm_encode_v1": {"model_name": "/policy/base/processor"}}' \
  --policy-dtype bfloat16
```

In bf16 the model fits a 12 GB GPU. Loading without the cast needs the fp32
file staged through the GPU and fails on 12 GB.

**Run the fleet with the checkpoint's conventions.** Episodes end when the
vial is placed on the rack (the task's own termination) or after
`--episode_s` seconds (default 30; the workshop's teleop limit of 7.5 s is
shorter than most demonstrations), and the report counts both per arm:

```bash
./scripts/run_sim_fleet.sh --server <node-ip>:30011 --tls-dir ./sim-client-tls \
  --envs 2 --duration 300 --state-units degrees \
  --camera-map external_D455=external,ego=wrist \
  --web-port 8211 --public-ip <sim-host> --color-by-server
```

The checkpoint's provenance file names a workshop commit that is not in the
public repository, and its training frames show a different scene from the
public workshop's: a closer, higher external camera, a different arm rest
pose, and a differently placed rack. Vision policies are sensitive to exactly
these differences, so on the public scene this checkpoint reaches for the
vials but should not be expected to place them. Closing that gap means either
matching the scene the data came from or training on this one; the offload
path needs no change for either.

The frames below compare the first frame of the dataset's first episode with
the public scene's external camera, starting from the dataset's rest pose.

| Dataset, episode 0, frame 0                           | Simulator, rest pose                          |
|-------------------------------------------------------|-----------------------------------------------|
| ![dataset](results/groot-dataset-external-frame0.jpg) | ![rest](results/groot-lockstep-rest-pose.jpg) |

## 🎓 Training ACT on the public scene

The NVIDIA course also publishes the teleoperation data it was recorded with:
[`sreetz-nv/so101_teleop_vials_rack_left`](https://huggingface.co/datasets/sreetz-nv/so101_teleop_vials_rack_left),
75 episodes (18,250 frames at 30 fps, 0.4 GB) captured with the public
workshop scene. Its frames match this simulator's external camera exactly, its
camera keys are the simulator's own (`ego`, `external_D455`), and its state and
actions are LeRobot follower units, so the fleet client's defaults apply. That
makes it the right data for a policy trained on this scene.

**Train.** The workload image carries LeRobot's training extra; the command
below trains ACT with the upstream defaults (chunk 100). The container needs a large shared-memory
segment for the data-loader workers and the `pyav` backend for the dataset's
AV1 video:

```bash
docker run --gpus all --shm-size=16g -u "$(id -u)" -e HOME=/tmp \
  -e HF_LEROBOT_HOME=/lerobot_home -e WANDB_MODE=disabled \
  -v ~/lerobot_home:/lerobot_home -v ~/act_vials_train:/outputs \
  --entrypoint lerobot-train lerobot-so101:<tag> \
  --policy.type=act --policy.device=cuda --policy.push_to_hub=false \
  --dataset.repo_id=sreetz-nv/so101_teleop_vials_rack_left --dataset.video_backend=pyav \
  --steps=60000 --batch_size=8 --num_workers=6 --save_freq=10000 --wandb.enable=false \
  --output_dir=/outputs/act_vials_rack_left
```

Download the dataset into `~/lerobot_home/sreetz-nv/so101_teleop_vials_rack_left`
first (`huggingface_hub.snapshot_download` with `repo_type="dataset"`).

**Serve and evaluate a checkpoint.** Copy `checkpoints/<step>/pretrained_model`
to a directory behind a read-only PersistentVolume and install a release with
`offload.remoteClass=lerobot.policies.act.modeling_act/ACTPolicy`; the rest of
the install is the Pi0.5 one above. Two details matter for the evaluation:

- The demonstrations start from the teleoperator's rest pose, not the USD
  asset's, and the asset's pose lies outside the dataset's state range
  (wrist flex 91 versus a maximum of 67). Start episodes where the data does
  with `--init_joint_deg Rotation=-2.5,Pitch=-93.9,Elbow=72.5,Wrist_Pitch=34.2,Wrist_Roll=-90.5,Jaw=18.7`
  (the dataset's mean first frame, converted through the workshop's joint
  tables).
- Use the `-Eval` task variant, which ends an episode when a vial is seated,
  and lockstep mode for a clean success count.

```bash
./scripts/run_sim_fleet.sh --server <node-ip>:30012 --tls-dir ./sim-client-tls \
  --envs 1 --duration 300 --lockstep \
  --camera-map external_D455=external_D455,ego=ego \
  -- --init_joint_deg Rotation=-2.5,Pitch=-93.9,Elbow=72.5,Wrist_Pitch=34.2,Wrist_Roll=-90.5,Jaw=18.7
```

To ensemble actions instead of executing the 100-step chunk open loop as the
upstream default does, set `n_action_steps=1` with
`temporal_ensemble_coeff=0.01` through `offload.policyConfigOverrides`; every
tick then runs a forward pass.

ACT on a small teleoperation set tends to learn the motion (reach, grasp,
carry, release) before the centimeter-precise insertion. Levers worth trying:
train longer, add the course's augmented copy of the same episodes
([`so101_teleop_vials_rack_left_augment_02`](https://huggingface.co/datasets/sreetz-nv/so101_teleop_vials_rack_left_augment_02)),
and record more demonstrations of the final insertion.

| Vial seated in the rack                |
|----------------------------------------|
| ![seated](results/act-vial-seated.jpg) |

## 🧊 A second scene: leisaac's lift-cube task with SmolVLA

The same client runs a different simulator package. LightwheelAI's
[leisaac](https://github.com/LightwheelAI/leisaac) provides SO-101 tasks on
Isaac Lab, and the Xavier tutorial fine-tuned **SmolVLA** (450 M parameters,
LeRobot 0.4.2) on 80 teleoperated episodes of its `LeIsaac-SO101-LiftCube-v0`
task: lift the red cube. That checkpoint is a plain LeRobot policy, so the
server side is unchanged; the checkpoint loads in the LeRobot 0.6.1 workload
image as is. It is not published: to run this scene, fine-tune SmolVLA on your
own teleoperation recordings of the task, for example with
[`finetune.sh --policy smolvla`](../so101-real-hardware/scripts/finetune.sh).

**Simulator image.** `docker/Dockerfile.leisaac` layers leisaac onto the fleet
image. It installs the package without its pinned Isaac Lab 2.3.0, because the
workshop image already carries Isaac Lab 2.3.2, which leisaac runs on
unchanged. `scripts/build_leisaac_image.sh` clones leisaac at a pinned commit,
applies `docker/leisaac.patch` (the tutorial's evaluation settings, such as
`LEISAAC_CUBE_SCALE`; leisaac is Apache 2.0 and the patched files stay under
its license), and builds the image. Download the scene assets once,
`LightwheelAI/leisaac_env` on the Hub:

```bash
./scripts/build_leisaac_image.sh   # so101-sim-fleet:leisaac, from so101-sim-fleet:latest
```

**Serve the checkpoint.** SmolVLA reads its language backbone's tokenizer and
processor configuration from `vlm_model_name`, by default a Hub id. Bundle
that repository's configuration files (no weights are needed; the fine-tune
carries them) under `<checkpoint>/base/` and point both the policy config and
the preprocessor's tokenizer step at it, so the servers stay offline:

```bash
./scripts/install_k8s_rollout.sh --offload \
  --set-string image.tag=<tag> \
  --set policyVolume.existingClaim=so101-smolvla-cube-model \
  --set rollout.policyPath=/policy \
  --set offload.remoteClass=lerobot.policies.smolvla.modeling_smolvla/SmolVLAPolicy \
  --set offload.policyConfigOverrides.vlm_model_name=/policy/base \
  --set offload.preprocessorOverrides.tokenizer_processor.tokenizer_name=/policy/base \
  --set offload.tls=true --set offload.batched.enabled=true \
  --set offload.externalClients.enabled=true --set offload.externalClients.nodePort=30013 \
  --set 'offload.externalClients.cidrs[0]=<sim-host>/32'
```

**Run the fleet on the cube scene.** The client's `--scene leisaac` reads
leisaac's observation layout (joint state and cameras in the policy group),
configures the task for absolute joint targets the way the tutorial recorded
them, and mounts the assets. The tutorial's evaluation settings travel as
environment variables, and its dataset was recorded at 15 Hz:

```bash
./scripts/run_sim_fleet.sh --server <node-ip>:30013 --tls-dir ./sim-client-tls \
  --image so101-sim-fleet:leisaac --scene leisaac --task LeIsaac-SO101-LiftCube-v0 \
  --assets /path/to/leisaac_env \
  --env LEISAAC_CUBE_SCALE=1.1 --env LEISAAC_DISABLE_RANDOMIZATION=1 --env LEISAAC_LIFT_THRESHOLD=0.1 \
  --envs 2 --duration 300 --camera-map front=front,wrist=wrist \
  --web-port 8211 --public-ip <sim-host> \
  -- --policy_hz 15 --episode_s 40 --task_text "Lift the red cube up."
```

SmolVLA executes 50-step chunks, so with the client-side queue one call per
chunk runs the model and the remaining actions are popped locally (see
the Cloud overflow section above).

| Approaching the cube                           | Cube lifted                                |
|------------------------------------------------|--------------------------------------------|
| ![approach](results/smolvla-cube-approach.jpg) | ![lifted](results/smolvla-cube-lifted.jpg) |

## 🔗 Fleets that share one server

Separate fleet releases can share one server, each joining and leaving on its
own schedule. The first release creates a shareable server; later ones join it
by naming the first release's Job:

```bash
helm upgrade --install robot-a charts/sim-fleet ... --set offload.server.shareable=true
helm upgrade --install robot-b charts/sim-fleet ... \
  --set offload.server.sharedWorkload=robot-a-sim-fleet --set view.nodePort=30212
```

`robot-a` can then be uninstalled while `robot-b` keeps running: the server is
owned by every release that uses it and goes away with the last one. See
[Batched shared policy](../so101-real-hardware/README.md#batched-shared-policy)
for how the controller does this.

## ⚠️ Notes

- The Pi0.5 and ACT checkpoints in this repository were trained on real
  cameras and do not complete the task in simulation; the GR00T, ACT
  training, and lift-cube sections above cover policies trained on simulated
  scenes.
- Isaac Sim needs a GPU with RT cores (A100 and H100 are not supported); an L4
  or an Azure `NVadsA10_v5` works. The overflow server has no such requirement.
- The workshop pins an ffmpeg 7.1 build that upstream no longer publishes;
  `build_container.sh` points the Dockerfile at the 8.1 build. Its assets are
  Git LFS objects, fetched from GitHub's media endpoint because GPU hosts often
  lack `git-lfs`.
- Isaac Sim's shutdown hard-exits Python; the launcher sets `PYTHONUNBUFFERED=1`
  so the report line is never lost.
- The stage must be installed with `runtimeClass.name=nvidia` and a
  `nvidia.com/gpu` limit on the server; without them the server loads the
  policy on the CPU with only a warning in its log. The controller rebuilds
  the server Deployment when the Job is recreated, so change these by
  reinstalling the release rather than upgrading it.
