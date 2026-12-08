---
title: Inference Placement Orchestrator
description: Design for a long-running orchestrator that places, moves, and retires robot inference servers across robot, edge, and cloud overflow targets
ms.date: 2026-12-03
ms.topic: design
---

Status: phase 1 (placement) implemented in `orchestrator/`, `runtime/remoter/placementfront.py`,
`runtime/remoter/serverstats.py`, and the controller's `placement: orchestrated`.

Phase 2 (retirement) implemented: `idleGraceS` in the orchestrator, `REMOTER_IDLE_EXIT_S`
on Docker servers (`idleExitS`).

Phase 3 (moves) implemented: `SessionMoved` and creation replay in the runtime,
move marks on the server's metrics port (`REMOTER_ADMIN_TOKEN`), `triggers`,
`cooldownS`, one move at a time in the orchestrator (`moves.py`). Phase 3 differs
from this design in three places: a robot is a client
connection (all sessions of one client process move together, and its age on a
server is its cooldown); the switch happens at the client's next call, which in
the sim fleet is a chunk boundary; moving back goes to existing servers only, and
a robot's share of a trigger is projected as the destination's value per session.
Server loss is not yet turned into a move.

Phase 4 (Prometheus) implemented: servers record time per
chunk (`remoter_chunk_seconds`, and p95 over the last minute in their JSON);
`GET /metrics` in Prometheus format on servers and on the orchestrator; the
`chunkBudgetRatio` built-in trigger; PromQL triggers (`query`, `prometheus.url`);
the example's `setup_monitoring.sh` with Prometheus, dcgm-exporter, and a Grafana board
(servers and robots per tier, sessions per server, chunk latency p95, GPU
utilization per tier and per node, trigger values against thresholds, placements,
moves, and retirements). Phase 4 differs from this design in two places: Prometheus
scrapes the orchestrator, which re-exports every server's metrics as it polled them,
instead of each server (so overflow hosts need neither an inbound port nor remote
write, and server network policies stay closed); and there is no `MetricSource`
interface: built-in triggers read the polled metrics, query triggers ask Prometheus.

Phase 1 differs from this design in three places: placements are not rebuilt after an
orchestrator restart (servers report session counts and client connections, not which
workload owns them); the metrics are session counts and GPU memory and utilization
only (chunk latency came in phase 4); and targets do not report images, checkpoints,
or model footprints, so every target of a tier is a candidate and the scheduler or a
failed start rules one out. Phase 2 does not implement `warm` servers: nothing keeps
an idle server for the next robot beyond the idle grace.

Sections below that describe something not built say so; the code and
`orchestrator/README.md` are the reference for names and behavior.

## Problem

Placement today is decided by the servers, and only once:

- The controller creates a server Deployment per workload stage from `remote.yaml`;
  robots join a shared one through `shareable` / `sharedworkload`.
- A server takes loads until it hits `BATCHED_POLICY_MAX_SESSIONS` or a pressure
  trigger (`BATCHED_POLICY_GPU_MEMORY_MAX_PERCENT`,
  `BATCHED_POLICY_GPU_UTILIZATION_MAX_PERCENT`, `BATCHED_POLICY_PRESSURE_URL`), then
  answers with `RemoteRedirect` to the next entry in a static list: sibling replicas,
  then `BATCHED_POLICY_OVERFLOW_SERVERS`.
- The overflow server is started by hand (`run_overflow_server.sh`) and runs until
  someone stops it.

Nothing has a view of the whole fleet, a robot never leaves the server it first
landed on, servers are not created on demand outside the cluster, and an idle
overflow GPU keeps costing money.

## Goals

1. Place every new robot's inference: join an existing server and batch, or start a
   new server on the robot node, the edge GPU node, or the cloud overflow.
2. Decide from metrics and thresholds: session counts, GPU memory and utilization,
   inference latency, and any metric an operator adds.
3. Move a running robot when its server's metrics cross a threshold, without
   stopping the robot, and with hysteresis so robots do not flap between targets.
4. Retire a server once it serves no sessions, in Kubernetes and on a plain Docker
   host.
5. Keep the orchestrator out of the data path: if it is down, running robots are
   unaffected.

## Non-goals

- Splitting one robot's model across GPUs or nodes.
- Inference inside the robot's own process. "On the robot" here means a server on
  the robot node, which already works through a node selector.
- Replacing the controller's admission webhook.
- Multi-cluster scheduling beyond one cluster plus Docker overflow hosts.

## Terms

| Term      | Meaning                                                                                        |
|-----------|------------------------------------------------------------------------------------------------|
| Robot     | One client connection of a workload (`namespace/Kind/name`), placed through its front.         |
| Session   | The server-side objects one robot holds: the policy session and, in the sim fleet, its engine. |
| Server    | One remoter server process serving one model; may batch several robots' sessions.              |
| Target    | A place servers run: a node pool in the cluster or a Docker host.                              |
| Tier      | A target's role: `robot`, `edge`, `overflow`. Tiers are ordered by preference.                 |
| Placement | The orchestrator's record that robot R's sessions live on server S.                            |

A robot's sessions are always placed and moved together: the sim fleet's engine and
policy talk to each other on the server, so they must share one.

## Example mapping

| Tier     | Target                          | Kind       | Notes                                                |
|----------|---------------------------------|------------|------------------------------------------------------|
| robot    | the node running the simulation | Kubernetes | Its GPU is shared with the simulation.               |
| edge     | offload GPU nodes               | Kubernetes | One GPU per server, or shared (see Placement).       |
| overflow | Azure GPU VM                    | Docker     | Reached over Zenoh through the hub; no inbound port. |

## Architecture

```text
            robots (sim fleet pods)
               │  1. load policy at the placement front
               ▼
  ┌──────────────────────────┐   2. RemoteRedirect(server)   ┌───────────────────┐
  │ orchestrator             │ ─────────────────────────────▶│ robot's runtime   │
  │  placement front         │                               │ repeats the load  │
  │  decision loop           │                               └─────────┬─────────┘
  │  target backends ────────┼──▶ Kubernetes API (robot, edge)         │ 3. sessions
  │                  ────────┼──▶ Docker agent over Zenoh (overflow)   ▼
  │  metric sources  ◀───────┼─── servers' /metrics, dcgm, Prometheus  servers
  └──────────────────────────┘
```

### Components

**Orchestrator.** A separate Deployment in the controller's namespace, built from
the controller's code base so it reuses `create_server_deployment_spec` and the TLS
helpers. Servers it creates are identical to controller-created ones. It is not part
of the webhook process: the webhook is on the admission path for every pod, and a
slow metric query or cloud call must never delay or fail admission. It needs its own
RBAC: read client workloads, their config and identity; create and delete server
Deployments with their ConfigMap, Secret, ServiceAccount, Role and NetworkPolicy; and
create TokenReviews. By default that is a ClusterRole, which can read every Secret and
create Deployments, Roles and RoleBindings in any namespace, as much as the
controller holds. The chart's `orchestrator.namespaces` grants it a Role in each
listed namespace instead, and the orchestrator then refuses placements elsewhere.
Placement fronts authenticate to it with projected service account tokens for
the `xavier-orchestrator` audience; it accepts a placement only for a workload
in the caller's namespace, from a pod of that workload's front.

**Placement front.** A one-replica remoter server, with no GPU, that the controller
runs in the workload's namespace in place of the stage's server; it serves no
models. Its pre-dispatch hook (`REMOTER_DISPATCH_HOOK=remoter.placementfront:dispatch`)
asks the orchestrator's `POST /place` and answers every session-creating call with
`RemoteRedirect` to the server the orchestrator chose, before the server resolves
the called function, so the front never imports torch or the policy code. Clients
need no change: the controller points an orchestrated workload's client at the
front instead of at a server, and the client's runtime already follows redirects.

**Target backends.** Two classes with the same methods (no formal Protocol):

```python
class KubernetesTarget | DockerTarget:
    name: str                                     # the target's config name
    def start(self, request: ServerRequest) -> ServerState: ...   # returns once created
    def refresh(self) -> list[ServerState]: ...   # its servers, readiness, load, GPUs
    def mark_move(self, server: ServerState, connection: str, location: str) -> None: ...
    def stop(self, server: ServerState) -> None: ...
```

Tier, limits, and triggers come from the target's config (`policy.TargetConfig`),
and GPU capacity from the servers' own metrics.

- `KubernetesTarget`: creates and deletes server Deployments with a node selector
  for the target's nodes.
- `DockerTarget`: talks to a Docker agent on the host.

**Docker agent.** A small service on each Docker host (the overflow VM). It connects
out to the Zenoh hub with its own identity and serves queryables under
`xavier/agent/<host>/`: `start`, `list` (servers, their load, and the host's GPUs),
`move`, and `stop`. Outbound-only, so the host needs no inbound port, the same
property the Zenoh overflow already has. The agent is effectively root on its host,
so it:

- runs only the commands in its local profiles file, with a fixed set of per-server
  options appended (name, port, Zenoh name, session limit, metrics port, labels,
  idle exit); requests choose a profile, never arbitrary `docker run` flags;
- runs only requests signed with a token it shares with the orchestrator
  (HMAC-SHA256 over agent, operation, time, nonce, and payload; replies are signed
  over the request's nonce), so the token never travels and the routers, which
  see payloads in the clear even on TLS links, can neither issue nor answer
  requests; a request more than 60 s off the agent's clock, or a nonce seen
  before, is refused;
- connects to the hub over mutual TLS with its own identity from the hub's CA, so
  the link from the VM is encrypted and only holders of that CA's identities can
  join it (router access control on `xavier/agent/**` keyed by certificate common
  name remains open, question 5). The orchestrator joins the same way when the chart's
  `orchestrator.zenohTlsSecret` gives it an identity;
- labels its containers (`xavier.orchestrator/managed=true`, plus the server key,
  profile, location, metrics port, and admin token) so `list` survives an agent
  restart, and `move` and `stop` act only on containers it manages.

Containers it starts also run with an idle self-exit (`REMOTER_IDLE_EXIT_S`, a new
server option): a server with no sessions for that long exits. Exited containers
stay listed until the orchestrator sees them and has the agent remove them. This is
the safety net that keeps a lost orchestrator from leaving a paid GPU serving
nothing. Kubernetes servers do not use it: the Deployment would restart the
container, so the orchestrator deletes the Deployment instead.

## Server identity and sharing

Robots may batch on one server only if they need the same server. The orchestrator
computes a server key from the workload's stage:

```text
server key = hash(namespace, image,
                  stage: serverimage, env, resources, securityContext, remoteableenv,
                  config: tls, encryption, env, stubs, remoteclasses, remotefuncs)
```

Robots with equal keys are candidates to share a server. The orchestrator owns every
server it creates (label `xavier.orchestrator/managed=true`). Ownership no longer
comes from robots' `ownerReferences`; the orchestrator retires servers itself.
Orchestrated servers require `tls: true`: per-workload encryption keys are
owner-bound and cannot serve robots from several releases, or move a robot between
servers.

## Opt-in

A stage opts in with a new field; the controller then creates no server for it and
points the client at the placement front:

```yaml
serverstages:
  - name: gpu
    placement: orchestrated   # default: controller (today's behavior)
```

Everything else about the stage (image, env, mounts, resources) is still read from
`remote.yaml` and used to build the server spec, on whichever target.

## State

The orchestrator stores no state that cannot be rebuilt. Desired policy (targets,
tiers, thresholds) is a ConfigMap. Actual state is read back on start:

- servers: Deployments with the managed label, and each Docker agent's `list`;
- load: each server reports its sessions and client connections on its metrics
  port. Which workload placed a connection is not reported, so a restarted
  orchestrator knows every server's load but not its placements;
- start templates: a Kubernetes server's annotations name the workload and stage
  it was built from (`xavier.orchestrator/workload`, `xavier.orchestrator/stage`).
  A restarted orchestrator resolves each once, as a placement would, so it can
  start servers of that key for moves before any robot is placed again. A key
  served only by Docker servers gets its template with its next placement.

A restarted orchestrator therefore resumes without a database or CRD. A CRD
(`InferencePlacement`) is worth adding later if operators want `kubectl get` views
or to pin a robot by hand.

## Metrics

### Sources

| Metric                              | Source                                              | Used for                   |
|-------------------------------------|-----------------------------------------------------|----------------------------|
| Sessions and connections per server | Server stats on its metrics port (polled every 3 s) | Placement, idle retirement |
| Chunk latency p50/p95, queue wait   | Server stats                                        | Move trigger               |
| GPU memory used / total             | Server stats (NVML), relayed by the agent           | Hard placement limit       |
| GPU utilization                     | Server stats (NVML), relayed by the agent           | Secondary trigger          |
| Anything else                       | PromQL expression                                   | Operator-defined triggers  |

Each server's stats (`remoter.serverstats`) are JSON at `/` and Prometheus text at
`/metrics`, built from what `get_batching_stats` collects plus a chunk latency
histogram.

### Prometheus

Prometheus is the recommended source for GPU telemetry and operator metrics: dcgm
exporter as a DaemonSet, server endpoints scraped by annotation, Grafana for the
demo. Windowed queries (`avg_over_time`) also give the sustained-breach check below
for free.

Session counts are not taken from Prometheus. A 15 s scrape is too stale to decide
whether a slot is free; the orchestrator polls servers directly and also knows every
placement it made.

The overflow host cannot be scraped without an inbound port. Its agent returns each
server's stats in its `list` reply, and the orchestrator re-exports them on its own
`/metrics`, which Prometheus scrapes.

Built-in triggers read the polled stats; only triggers with a `query` ask
Prometheus (`promsource.py`), so Prometheus is optional.

### Why latency is the primary trigger

GPU utilization from `nvidia-smi` is the fraction of the sample window in which any
kernel ran. A GPU at "100%" can often take more batch, so it is a weak saturation
signal. What a robot feels is whether a chunk arrives before it finishes executing
the previous one. The primary move trigger is therefore

```text
chunk_budget_ratio = p95(server chunk latency + target network allowance) / chunk budget
```

where the chunk budget is the time the robot needs to execute one chunk (for
example 16 actions at 30 Hz is 533 ms) and the network allowance is configured per
target (for example 0 ms on edge, 40 ms on the cloud overflow). GPU memory headroom
is a hard limit on placement. Utilization remains available as a trigger for
operators who want it.

## Placement of a new robot

When a robot's first load reaches the front:

1. Find its server key. (A call that creates no session goes to the server the
   client's last session went to, while it lives.)
2. Tier by tier, `edge`, then `robot`, then `overflow` (configurable):
   1. An existing server on the tier with the same key, a free session slot
      (`sessions < maxSessions`), and all triggers below their high thresholds;
      the one with the most sessions (pack, so others can retire).
   2. Else a new server on a target of the tier, below its `maxServers`, and, where
      the new server would share GPUs, below the target's GPU thresholds.

   So a new edge server comes before joining a cloud server with room.
3. If the choice is a new server, start it and hold the robot's load until the
   server reports ready (with a timeout that fails the load with a clear error).
   A Kubernetes server whose pod the scheduler marks `Unschedulable` (no node
   with a free GPU, say, because another workload holds it) is deleted at once,
   and the robot goes back to step 2 with that target left out. The target is
   left out for this robot only: the next new server tries it first again.
4. Record the placement and answer with `RemoteRedirect`.

A server takes sessions until it is full or hot: a GPU over a target threshold,
or a trigger above its high threshold (pressure, chunk time, a PromQL query). A
target takes new servers until `maxServers`, or until its scheduler finds no
room, so `maxServers` can be the number of GPUs on the target's nodes (8 for two
nodes of 4) and a GPU taken by something else just sends the robot on. GPUs
over a threshold close the whole target only where a new server would share
them: a Docker host's GPUs, and those of Kubernetes servers that claim no
`nvidia.com/gpu` (the per-robot demo's `shareGpu`). A busy GPU a server has to
itself closes only that server.

Not built: learning each model's GPU footprint from its first server, and targets
reporting which images and checkpoints they hold so only prepared targets are
candidates. Cold start dominates the cost of a new server: image present,
checkpoint mounted or copied, and model load (minutes for GR00T). Also not built:
an optional `warm: 1` per target that keeps one idle server ready so the first
overflow placement does not wait for a model load.

## Moving a running robot

### Protocol

A move is make-before-break, switched at a chunk boundary:

1. The orchestrator picks the destination (same rules as a new placement, excluding
   the current server) and makes sure the destination server is ready. Joining an
   existing server costs only a session creation, since its weights are loaded.
2. It marks the robot's sessions on the current server as moving to the
   destination (a control call on the server, through its admin connection).
3. The next call from that robot that starts a new chunk (its action queue is
   empty; in the sim fleet every `predict_action_chunk` qualifies) is not run. The
   server answers with a new error, `SessionMoved(location)`.
4. The client's runtime retries the call on the old server, which serves it (a
   mark is used once), and on a thread of its own replays the calls that created
   the robot's sessions at the new location. Once all exist, it rebinds its
   proxies to the new objects together.
5. The old sessions are released (`deallocateClass`) shortly after, and the server
   reports the move complete.

The robot sees one extra round trip to its old server, not a stop: a new server
that loads its model when the first session arrives (about 15 s for GR00T) does
so while the old server keeps serving. Replaying inside the call instead
(`REMOTER_MOVE_IN_BACKGROUND=0`) stalls the robot for that load. If the move fails
(destination refuses or is lost), the runtime keeps the old proxies and stays on
the old server; the move is reported failed and retried after the cooldown.

### Runtime work

- Remote-object proxies record their creating call (location, function, args,
  kwargs) and the proxies that were arguments to it, so the sim fleet's engine and
  policy are recreated together and wired to each other.
- `SessionMoved` follows the same path as `RemoteRedirect` in the client, but for
  method calls on existing proxies instead of creating calls only.
- Servers accept a move mark (`POST /move` on the metrics port) only with their
  `REMOTER_ADMIN_TOKEN`, which the orchestrator sets when it starts them. The
  switch happens at the client's next call, not at a reported "queue empty".

The same replay closes an old gap: today a lost server raises `ServerLostError` and
the robot stops. With replay, the runtime can ask the front for a new placement and
resume, turning a server crash into an unplanned move.

### Hysteresis and stability

Each trigger has a high and a low threshold:

```yaml
triggers:
  chunkBudgetRatio: { high: 0.85, low: 0.50, windowS: 60 }
  gpuUtilization:   { high: 0.85, low: 0.50, windowS: 60 }   # optional
thresholds:
  gpuMemoryPercent: 90                                        # placement limit only
```

- **Move out** of a server when any trigger stays above `high` for `window`.
- **Move back** to a preferred tier only when every trigger there stays below `low`
  for `window`, and the projected value after adding this robot (current value plus
  the robot's measured share) stays below `high`. The share is the destination's
  value per session, or, on a destination with no sessions, the value per session
  on the robot's current server. Without the projection, a robot
  returning to a nearly-loaded edge pushes it over and bounces out again.
- **Cooldown:** a robot that moved does not move again for `cooldownS` (default
  300 s), counted from its connection's age on its server.
- **One move at a time** across all targets, then wait one window and re-measure:
  each move changes the load it was based on.
- **Tie-break** by tier preference (edge over robot over overflow), for cost and
  latency.

Example with the defaults: the edge GPU stays above 85% for a minute, so the
orchestrator moves one robot to the overflow, waits a minute, and moves another only
if the edge is still above 85%. When the edge stays below 50% for a minute and
taking a robot back would keep it below 85%, it moves one robot back. Then that robot
stays put for five minutes.

## Retiring servers

A server with no sessions for `idleGraceS` (default 120 s) is retired: its
Deployment is deleted, or the Docker agent removes its container. A move empties its source server in step 5, so a server vacated by moves
retires through the same rule. Docker servers additionally self-exit after
`REMOTER_IDLE_EXIT_S` (the target's `idleExitS`, longer than `idleGraceS`) in
case the orchestrator is gone.

## Failure behavior

| Failure                         | Behavior                                                                                                                                                                                                                                                              |
|---------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Orchestrator down               | Running robots unaffected. The front holds new loads and asks again until it is back (Deployment restarts it), up to `XAVIER_PLACEMENT_TIMEOUT_S`.                                                                                                                    |
| No room anywhere                | The orchestrator answers `retry: true`; the front holds the load and asks again (5 s, backing off to 30 s) up to `XAVIER_PLACEMENT_TIMEOUT_S` (900 s), so the robot is placed once a slot frees or a target comes back. A server that failed to start is not retried. |
| Orchestrator restarts           | Rebuilds its servers from labels and agents, their load from their stats, and start templates from Kubernetes servers' workload annotations; placements are not rebuilt.                                                                                              |
| Docker agent unreachable        | Its target is not a candidate; existing sessions there keep running; no moves to or from it.                                                                                                                                                                          |
| Destination fails during a move | The old session serves the retried call; the move is retried after the cooldown.                                                                                                                                                                                      |
| Server lost                     | `ServerLostError`; re-placing the robot through the front is not built yet.                                                                                                                                                                                           |
| Metrics missing                 | A trigger with no data neither moves robots nor admits them to that server.                                                                                                                                                                                           |

## Configuration example

The chart's `orchestrator.config` (see its `values.yaml` for every key):

```yaml
tierOrder: [edge, robot, overflow]
defaults:
  maxSessions: 4
  idleGraceS: 120
  cooldownS: 300
  thresholds: { gpuMemoryPercent: 90 }
  triggers:
    chunkBudgetRatio: { high: 0.85, low: 0.50, windowS: 60 }
targets:
  - name: edge
    tier: edge
    kind: kubernetes
    nodeSelector: { demo.xavier/role: offload }
    maxServers: 2
  - name: robot-node
    tier: robot
    kind: kubernetes
    nodeSelector: { demo.xavier/role: robots }
    maxServers: 1
    triggers:
      gpuUtilization: { high: 0.60, low: 0.30, windowS: 60 }  # shared with Isaac Sim
  - name: azure-overflow
    tier: overflow
    kind: docker
    agent: azure-overflow                  # the agent's --name
    profiles: { lerobot-so101:groot: so101-groot }   # server image -> agent profile
    networkAllowanceMs: 40
    idleExitS: 600
prometheus:                                # only for triggers with a query
  url: http://prometheus.monitoring:9090
```

## Delivery plan

Each phase ends with a lab run.

1. **Placement.** Orchestrator Deployment, placement front with the dispatch hook,
   `placement: orchestrated`, Kubernetes targets, Docker agent over Zenoh, server
   `/metrics`, direct metric source. Done when: three robots started one at a time
   land on the edge (batched), then a new edge server, then the overflow, as
   capacity fills; and the existing cascade still works for non-orchestrated
   stages.
2. **Retirement.** Idle grace in the orchestrator and `REMOTER_IDLE_EXIT_S` in the
   server. Done when: stopping robots retires their servers, including the
   overflow container, and a killed orchestrator still lets the overflow exit.
3. **Moves.** `SessionMoved`, proxy replay, move marks, hysteresis. Done when: a
   pressure override through `remoter.batching.metrics_server` (`PUT` a high value)
   moves one robot to the overflow without its view stopping; removing the override
   moves it back after the low threshold holds; and an override that oscillates
   around one threshold causes no flapping.
4. **Prometheus.** dcgm-exporter, scrape configuration, PromQL triggers, a Grafana
   board for the demo (placements, sessions per server, chunk latency, GPU
   utilization per tier).

## Alternatives considered

- **Orchestrator inside the controller.** Fewer moving parts, but couples
  admission to metric queries and cloud calls. Rejected for the reason in
  [Components](#components); the code is shared instead.
- **Keep the cascade and add moves only.** The cascade has no global view: it cannot
  pack sessions, start servers outside the cluster, or retire them.
- **Robots ask the orchestrator over HTTP before connecting.** Works, but needs a
  client change in every workload; the redirect from the front needs none.
- **Join the overflow VM to the cluster as a node.** Gives Kubernetes everywhere, but
  the control plane must reach the node's kubelet, which brings back the inbound port
  that the Zenoh overflow removed, and couples the VM to one cluster.
- **Utilization-only thresholds.** Simple, but a poor saturation signal for
  inference (see [Why latency is the primary trigger](#why-latency-is-the-primary-trigger)).

## Open questions

1. Robot identity: certificate common name per release is enough for the sim fleet
   (one robot per release in the per-robot layout). The batched layout runs several
   robots in one pod; those need a per-robot identity inside the connection, or are
   placed as one unit.
2. Whether a move should also be possible mid-chunk for policies that keep state
   across chunks (temporal ensembling); the first version waits for an empty queue.
3. Where checkpoints come from on a new Docker host: copied by the agent from a
   blob store, or prepared out of band as today.
4. Whether `warm` servers should be counted against cost limits per tier.
5. Exact Zenoh ACL syntax for restricting `xavier/agent/**` to the orchestrator and
   agent identities.
