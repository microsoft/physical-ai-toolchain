# Inference placement orchestrator

Places each robot's inference session on a server: an existing server with room
(batching), or a new server on the first tier with capacity, across Kubernetes
node pools and Docker hosts outside the cluster. Design and later phases:
[specifications/inference-orchestrator.design.md](../specifications/inference-orchestrator.design.md).

| File            | Role                                                                                  |
|-----------------|---------------------------------------------------------------------------------------|
| `service.py`    | HTTP API (`POST /place`, `GET /status`), poll loop, placement state                   |
| `auth.py`       | Who may call `POST /place`: a workload's own placement front, by TokenReview          |
| `policy.py`     | The placement rules, pure functions over snapshots                                    |
| `moves.py`      | When to move a running robot and where: triggers with hysteresis, cooldown            |
| `promsource.py` | Query triggers: a PromQL expression per trigger, one value per server                 |
| `exposition.py` | `GET /metrics`: the whole fleet in the Prometheus text format                         |
| `kube.py`       | Resolves client workloads; runs servers as Deployments built by the controller's code |
| `dockerhost.py` | Docker host target: talks to a host's agent                                           |
| `agent.py`      | Docker host agent: starts, lists, stops servers from fixed profiles                   |
| `zenohlink.py`  | JSON request/reply over Zenoh between the orchestrator and agents, HMAC-signed        |

How a session is placed:

1. A stage with `placement: orchestrated` gets a placement front from the
   controller instead of a server. Clients reach it like any server.
2. The front (`remoter.placementfront`, a runtime dispatch hook) asks
   `POST /place` and answers the client's call with `RemoteRedirect`. It sends
   a projected service account token for the `xavier-orchestrator` audience,
   which the controller mounts in every front. The orchestrator checks it with a
   TokenReview and places only workloads in the caller's namespace, from a pod
   of that workload's front (the pod name check needs Kubernetes 1.30 or later).
   Other callers get 401 or 403 and start nothing. `GET /status` answers only
   inside the orchestrator's pod (`kubectl exec`). `placementAuth: none` in the
   config turns the check off, for a trusted development cluster only.
3. The orchestrator goes tier by tier (edge first): it joins a server there
   with a free slot below its GPU thresholds and triggers, or starts one there
   (below `maxServers`), before trying the next tier, so a new edge server comes
   before joining a cloud server with room. It answers once the server is ready. A server pod no node can take
   (`Unschedulable`, e.g. no free GPU) is deleted at once and the robot tries the
   next tier; the next new server tries the earlier tier again. A server's busy
   GPU stops new servers on its target only if it claims no `nvidia.com/gpu`, so
   a new server would share that GPU.
4. Servers report sessions and GPU state on `REMOTER_METRICS_PORT`
   (`remoter.serverstats`); Docker agents relay theirs over Zenoh.

How a server is retired:

- A ready server whose metrics show no live or reserved session, with no
  placement on its way, for the target's `idleGraceS` (default 120 s) leaves the
  placement view and is stopped: its Deployment is deleted (its config copy,
  identity, and network policy go with it), or the agent removes its container.
- Docker servers also get `REMOTER_IDLE_EXIT_S` (the target's `idleExitS`,
  default 600 s), so a cloud server exits even when the orchestrator is gone.
  The orchestrator removes exited containers it finds.
- A server whose metrics are missing is never treated as idle.

How a running robot moves:

- A target's `triggers` (for example `pressure: {high: 0.85, low: 0.5,
  windowS: 60}`) are read from each server's metrics. One held at or above
  `high` for its window moves one robot off that server, where a new robot
  would go but not on the same target; a server above `high` also takes no new
  robot. A robot on a later tier comes back once a server on an earlier tier
  holds at or below `low` for its window and stays below `high` with it added.
- A robot is a client connection on its server; one younger than `cooldownS`
  (default 300 s) does not move. One move at a time, then one window's wait.
- The orchestrator marks the connection on its server (`POST /move` on the
  metrics port with the server's `REMOTER_ADMIN_TOKEN`; a Docker agent does it
  on its host). The robot's next call, synchronous or async, is answered with
  `SessionMoved`; its runtime repeats the call on the old server, which serves
  it, and recreates its objects on the destination in the background (those
  made by constructors, factories, and methods of other objects), in creation
  order. Once all exist, it points its proxies at them together and releases
  the old ones, so the robot never waits for the destination to load its model.
  If that fails, it stays where it was.

Metrics:

- Servers report time per action chunk (queue, batching window, forward
  pass) next to their load: a histogram and the last minute's p50/p95, in the
  JSON at `/` and as `remoter_*` in the Prometheus format at `/metrics`.
- The orchestrator's own `GET /metrics` has every server's load, chunk latency
  histogram, GPU use, and trigger values (`xavier_server_*`, labeled `server`,
  `target`, `tier`), per-target capacity, and counters of placements, starts,
  moves, and retirements. Prometheus scrapes this one endpoint (the chart
  annotates the pod) and so covers servers on Docker hosts it cannot reach.
- Built-in triggers: `pressure`, `gpuUtilization`, and `chunkBudgetRatio`
  (p95 server time per chunk plus the target's `networkAllowanceMs`, over
  `chunkBudgetMs`, default 533). With `prometheus.url` set, a trigger with a
  `query` is PromQL whose samples carry the server's name in the `server`
  label (`prometheus.serverLabel`), for example the busiest GPU of each
  server's node from dcgm-exporter:
  `max by (server) (xavier_server_info * on (node) group_left max by (node) (DCGM_FI_DEV_GPU_UTIL)) / 100`.
  A failed query leaves its trigger without values: nobody moves on it.
- The lab's `examples/so101-isaac-sim/node/setup_monitoring.sh` installs
  Prometheus, dcgm-exporter, and Grafana with the board in
  `examples/so101-isaac-sim/monitoring/`.

Install with the controller chart (`orchestrator.enabled=true`, targets under
`orchestrator.config`).

Permissions: by default the orchestrator's ClusterRole can read every Secret and
create Deployments, Roles and RoleBindings in any namespace, as the controller's
can, since any namespace may hold an orchestrated workload. Set
`orchestrator.namespaces` to the namespaces that do: the chart then grants a Role
in each (they must exist) and keeps only TokenReviews cluster-wide, and the
orchestrator refuses placements from other namespaces with 403. To reach Docker
agents over `tls/` router endpoints, give it an identity from the router's CA in
`orchestrator.zenohTlsSecret` (`ca.pem`, `cert.pem`, `key.pem`). The lab setup in
`examples/so101-isaac-sim/node/setup_orchestrator.sh` installs it with an edge
target and an Azure overflow VM agent.

Tests: `mise run e-runtime-15-test-orchestrator`. Image:
`./build_image.sh [TAG]` (stages these modules with the controller's `mutate.py`).
