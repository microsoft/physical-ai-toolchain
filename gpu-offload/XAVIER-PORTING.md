---
title: Xavier Porting Notes
description: Decisions and deviations during GPU-offload port
ms.date: 2026-12-03
ms.topic: guidance
---

Engineering decisions taken while porting the pinned upstream Xavier snapshot
(commit c914e88c4d65d5d99e9546c01a3c4def0ead39c5) into this repository's
`gpu-offload` domain.

Licensing permission for reuse has been obtained and is recorded in
[PROVENANCE.md](./PROVENANCE.md).

## Imported vs Excluded Files

| Action   | Upstream path                           | Disposition                           | Why not as-is                                                        |
|----------|-----------------------------------------|---------------------------------------|----------------------------------------------------------------------|
| Imported | platform/offload/controller/mutate.py   | Adapted control-plane mutation logic  | Core controller model remains compatible                             |
| Imported | platform/offload/controller/client.yaml | Retained example ConfigMap contract   | Configuration shape remains compatible                               |
| Imported | platform/offload/*/helm/                | Adapted Helm chart patterns           | Upstream security and runtime assumptions required changes           |
| Excluded | platform/offload/nodeagent/*            | Node-agent removed                    | Privileged node-wide process created excessive blast radius          |
| Excluded | hostPath mount patterns                 | Replaced with SDK-in-image            | Host filesystem coupling violated workload isolation and portability |
| Excluded | Docker socket usage                     | Replaced with Podman-native workflows | Docker daemon access was privileged and unavailable by default       |
| Excluded | Azure-specific assumptions              | Replaced with vendor-neutral behavior | Runtime must work on non-Azure Kubernetes clusters                   |

## Unchanged Architecture

The following core patterns are retained from upstream:

1. Controller-based mutation model creating server deployments
2. `remote.yaml`-style ConfigMap pattern for offload spec
3. Socket RPC framing, heartbeat, cancellation, direct/directqueue patterns
4. Explicit decorators for remoteable call sites

## Deviation 1: MessagePack Codec

**Decision**: Replace `pickle` wire format with versioned MessagePack + adapters

### Why MessagePack Was Necessary

Upstream deserializes network RPC payloads with Python `pickle`. A crafted pickle can
execute arbitrary code during deserialization, before application validation runs. The
offload boundary connects independently built client and server images over a cluster
network, so treating every payload producer as fully trusted would make compromise of
one workload a remote-code-execution path into another. MessagePack preserves the
existing byte-oriented socket transport while restricting decoding to data types and
explicitly registered adapters.

**Implementation**: Versioned MessagePack envelope with explicit adapters. Unknown
wire types fail decoding and remote exceptions become inert error descriptors.

**Compatibility**: The binary protocol is backward-incompatible with unmodified
upstream servers. Client and server images must use this runtime.

**Validation**: Unit tests cover built-in types, explicit adapters, resource limits,
unknown-type rejection, safe remote errors, and rejection of unauthorized calls
before adapter execution.

**Status**: Implemented

### RPC Authorization and Class Dictionaries

AES-GCM authenticates possession of the workload's shared key. The server also
validates primitive RPC metadata, canonical callable identity, and membership in
the frozen callable allowlist before decoding argument adapters. Custom extensions
remain opaque during this validation, including extensions in nested arguments,
mapping keys, and metadata. Result metadata is validated before result adapters run.

The class-dictionary adapter accepts fixed decoders for dates, paths, collections,
and `torch:Tensor`. Built-in paths use stable `pathlib:*` wire names across Python
versions. Every custom wire type requires local registration on each
receiving endpoint. Loading its module alone grants no decoding permission.
Locally configured or decorated remoted classes are registered by the runtime
when they join the remote-class registry, preserving object synchronization.
Configured client stubs accept their server class's wire name as a receive-only
alias. Synchronized server state is restored into the registered local stub without
importing the server class or changing the stub's encoding name.

Register ordinary state classes, including dataclass call arguments, during endpoint
initialization. Configured modules are imported before the server accepts calls, so
registration can live in the module that defines the remote function:

```python
from remoter import remoter

remoter.register_class2dict_type(ModelState, wire_name="application:ModelState")
```

Default state reconstruction bypasses constructors and custom attribute setters.
Dataclass state must contain every declared field, including fields with defaults
or default factories, and no additional fields. Custom descriptors and unsupported
value payloads require a reviewed `decode_state` function. Registered enums decode
existing members without invoking missing-value hooks.
Tensor subclasses such as `torch.nn.Parameter` and tuple subclasses such as named
tuples require an explicit state decoder.

```python
remoter.register_class2dict_type(
    ModelState,
    wire_name="application:ModelState",
    decode_state=decode_model_state,
)
```

Validate the schema and bounds in custom decoders. Keep them limited to reconstructing
the expected data type. A decoder is trusted endpoint code; generic wire-selected
constructor calls are unsupported. Rebuild and roll out both client and server images
with this runtime and any required registrations.

### Payload Size Limits

Each message is limited to 8 MiB encoded, and each bytes value or tensor inside it to
8 MiB. A receiver buffers a whole message before decoding it, so these limits bound
the memory an authenticated peer can make it allocate. Policies with several
full-size camera frames, such as four 480x640 float32 cameras, need more. Two
environment variables raise the limits:

- `REMOTER_MAX_ENCODED_BYTES` sets the limit per message.
- `REMOTER_MAX_BYTES_LENGTH` sets the limit per value and cannot exceed the message limit.
  When only the message limit is lowered below 8 MiB, the value limit follows it.

Both accept 1 byte to 256 MiB. The runtime reads them once at startup, and an invalid
value stops the process with an error. The codec and the TCP and UDP transports share
the configured limits. Set the same values on clients and servers, because senders
refuse messages over the limit as well as receivers.

## Deviation 2: Remove Node-Agent and HostPath Mounts

**Decision**: No node-agent, hostPath, or privileged defaults. SDK-in-image or
explicit opt-in via admission controller.

### Why Node-Agent Removal Was Necessary

Upstream delivers runtime code through a privileged node agent and hostPath mounts.
That design crosses the pod isolation boundary: the agent can affect every workload on
the node, and mounted host paths expose node files to containers. It also couples
workloads to one node filesystem layout and runtime installation. This repository
requires namespaced, non-privileged workloads that can move between conforming
Kubernetes clusters, so the SDK must be included in each application and server image.

**Implementation**: Build the SDK into application and server images. The controller
copies compatible workload volumes but rejects hostPath volumes.

**Compatibility**: Deployments relying on hostPath must rebuild with the SDK included.
There is no privileged compatibility mode.

**Validation**: Image-based integration tests for SDK-in-image; podman-run local
demo that shows one-command execution.

**Status**: Implemented

## Deviation 3: No Runtime Package Installation

**Decision**: Move runtime dependencies into server image at build time.

### Why Build-Time Dependencies Were Necessary

Upstream installs operating-system and Python packages when the server container
starts. Runtime installation requires a writable root filesystem, often requires root,
and depends on external package services being reachable. It also allows identical
image digests to run different dependency versions at different times. Installing
pinned dependencies during the image build makes startup deterministic and permits the
server to run as non-root with a read-only root filesystem and no package-network access.

**Implementation**: Install Python modules in images at build time. Runtime startup
does not invoke package managers.

**Compatibility**: Operators must use provided images or rebuild with SDK included.

**Validation**: Generated server Deployments run `python3 -m remoter.autoremote` and
set `WRITE_READY_MESSAGE` for the server readiness probe.

**Status**: Implemented

## Deviation 4: Cluster-Wide Admission with Workload Opt-In

**Decision**: The cluster-wide webhook selects workloads with label `xavier: "true"`;
the controller requires the `xavierconfig` annotation.

### Why Explicit Workload Opt-In Was Necessary

A cluster-wide admission webhook receives creation requests for every resource covered
by its rules. Relying only on controller-side annotation checks sends unrelated
workloads through the webhook, increases availability impact when the controller is
unhealthy, and makes accidental mutation harder to prevent. The API server can apply a
label selector before invoking the webhook, while the annotation supplies the detailed
configuration. Requiring both signals makes selection explicit and limits the
admission path to workloads whose owners intentionally enabled offloading.

**Implementation**: Admission handles Pods, Deployments, Jobs, and StatefulSets.
Background reconciliation creates shared and per-client server Deployments.

**Compatibility**: Existing clusters running automatic mutation must explicitly
annotate workloads to continue; this is a safer default.

**Validation**: Controller tests cover mutation, pass-through, malformed configuration,
server Deployment creation, per-client stages, and reconciliation.

**Status**: Implemented

## Deviation 5: Podman-Native One-Command Local Goal

**Decision**: Support `./scripts/run-local-server.sh --image <local-image>` using
Podman for linux/amd64 images.

### Why Podman Was Necessary

Upstream local scripts assume Docker, Docker Buildx, and access to a long-running Docker
daemon. Those are not repository prerequisites, and mounting a Docker socket grants
daemon-equivalent host control. Podman builds and runs images without a long-running
daemon and supports the required linux/amd64 target on macOS arm64. A Podman-native
workflow therefore preserves local cross-platform development without adding Docker or
a privileged daemon as a prerequisite.

**Implementation**: Provide `scripts/` with `podman build` and `podman run` flows.
CI provides cross-builds for linux/amd64.

**Compatibility**: Local devs must have Podman or build for their platform.

**Validation**: Local smoke scripts run server and client against each other with
MessagePack transport.

**Status**: Pending

## Deviation 6: Layered Optional Security Model

**Decision**: Harden the admission controller and reject privileged server settings.

### Why Controller Hardening Was Necessary

The admission controller is cluster-wide and can create or modify workloads, so a
controller compromise has a larger impact than compromise of a namespaced application.
Upstream's service-account-only boundary did not constrain Linux capabilities, root
execution, filesystem writes, host namespace inheritance, or broad Kubernetes API
permissions. The port applies least-privilege RBAC, a non-root read-only controller
container, dropped capabilities, and validation that rejects privileged server
contexts. These controls reduce both control-plane blast radius and privilege inherited
by generated server Deployments.

**Implementation**: The chart runs the controller as non-root with dropped capabilities
and a read-only root filesystem. Configuration validation rejects privileged or root
server contexts. hostPath and host namespace propagation are unsupported.

**Compatibility**: Workloads that require privileged server containers are rejected.

**Validation**: Security scan checklist and test vectors.

**Status**: Implemented

## Zenoh Locations

A server can be reached by name through a Zenoh router instead of a host and
port: `zenoh://xavier/overflow`. Server and client each open an outbound Zenoh
session to the router, so neither needs a route to the other, only to the router.
This suits a server behind NAT or a firewall with no inbound port, such as a
workstation or a cloud VM that lends GPU capacity to a cluster.

- **Server:** `REMOTER_ZENOH_NAME=xavier/overflow` serves the remoter under that
  name as well as on TCP. With `USE_TCP=false` it is reachable only through Zenoh.
- **Client:** a location such as `remoteloc: zenoh://xavier/overflow` in a
  standalone `remote.yaml` sends calls there.
- **Session:** `REMOTER_ZENOH_CONNECT` lists router endpoints (for example
  `tcp/zenoh-router:7447`), and `REMOTER_ZENOH_TLS_DIR` holds `ca.pem`,
  `cert.pem`, and `key.pem` for `tls/` endpoints. `REMOTER_ZENOH_CONFIG` names a
  full Zenoh JSON5 configuration instead.
- **Dependency:** the runtime's `zenoh` extra (`eclipse-zenoh`). Nothing imports
  it unless a `zenoh://` location is used.

A Zenoh connection behaves like a TCP one. The client's connect query either
gets an answer within `REMOTER_ZENOH_CONNECT_TIMEOUT_S` (default 10) or fails.
Liveliness tokens close the connection at once when either side vanishes.

Zenoh's own TLS protects each link to the router only, and the router sees what
crosses it, so frames are always encrypted end to end. With `tls` configured,
each connection agrees on its own AES-GCM key, signed with both sides'
certificates and subject to the same namespace check as TCP. Without `tls`, the
`REMOTER_KEY_FILE` key encrypts frames. With neither, connections are refused
unless `REMOTER_ZENOH_ALLOW_PLAINTEXT=1` is set for a trusted local setup. A
connection id that is already connected is refused, so no one else can attach
to a live connection.

## Redirects

A remote function can send its caller to another server instead of running:
it raises `remoter.RemoteRedirect("tcp://host:port")` (or a `zenoh://` name).
The caller's runtime repeats the same call there, so whatever the call creates
belongs to the caller's own connection to that server, not to a server relaying
on its behalf. Shared servers use this to pass a new session to another replica
when they are full.

- **Routing hints.** Keyword arguments on the redirect must start with `_`
  (for example `_visited`). They are added to the repeated call and never
  replace an argument the caller passed, so a server cannot change what the
  caller asked for. Hints from an earlier hop are replaced by the next hop's.
- **Hop limit.** A call follows at most 8 redirects (`MAX_REDIRECTS`), then
  fails, so two servers cannot bounce a call between them forever.
- **Sync and async.** Synchronous and asynchronous calls follow redirects the
  same way.

## Batched Shared Policies

`remoter.batching` lets one server process serve many robots from one copy of
a model. Each client that loads a policy gets its own session (its own action
queue and state), and the scheduler merges concurrent `predict` requests from
all sessions into one forward pass. `remoter.adapters.lerobot` exposes this
behind LeRobot's `PreTrainedPolicy` API through `stubs` (see
[remote-spec-schema.md](./specifications/remote-spec-schema.md)), so robot
code does not change.

When a server is full, a new session's load redirects (see Redirects) to a
sibling replica of the same stage, then to an overflow server. Only when every
reachable server is full does the load fail, with `SessionCapacityError`.
Sessions already open stay where they are.

| Variable                                     | Default           | Meaning                                                                    |
|----------------------------------------------|-------------------|----------------------------------------------------------------------------|
| `BATCHED_POLICY_MAX_BATCH`                   | 8                 | Most requests merged into one forward pass                                 |
| `BATCHED_POLICY_MAX_WAIT_MS`                 | 2                 | How long the scheduler waits for more requests before running a batch      |
| `BATCHED_POLICY_LOG_EVERY_S`                 | 30                | Interval of the batching statistics log line; 0 turns it off               |
| `BATCHED_POLICY_MAX_SESSIONS`                | 0 (no cap)        | Sessions this process accepts before new loads cascade                     |
| `BATCHED_POLICY_CASCADE_LOCATIONS`           | the routing table | Sibling servers (`host:port`, comma-separated) tried first                 |
| `BATCHED_POLICY_OVERFLOW_SERVERS`            | none              | Servers outside the stage (`host:port` or `zenoh://name`) tried after them |
| `BATCHED_POLICY_GPU_MEMORY_MAX_PERCENT`      | 0 (off)           | Cascade new loads while GPU memory use is above this                       |
| `BATCHED_POLICY_GPU_UTILIZATION_MAX_PERCENT` | 0 (off)           | Cascade new loads while GPU utilization is above this                      |
| `BATCHED_POLICY_PRESSURE_URL`                | none              | JSON endpoint with an external pressure metric                             |
| `BATCHED_POLICY_PRESSURE_KEY`                | `pressure`        | Field of that JSON document to read                                        |
| `BATCHED_POLICY_PRESSURE_MAX`                | 1.0               | Cascade new loads while the metric is above this                           |
| `BATCHED_POLICY_PRESSURE_TIMEOUT_S`          | 2                 | Timeout for fetching the metric                                            |
| `REMOTER_THREADPOOL_WORKERS`                 | 6                 | Server worker threads; each in-flight call holds one                       |

Every in-flight call holds a worker while it waits for its batch, so a server
shared by many robots needs more workers than the default
(`REMOTER_THREADPOOL_WORKERS`, or `threadpoolworkers` in the remoter
parameters). `remoter.batching.metrics_server` serves a settable pressure
document for tests and demonstrations. The `batching` extra of the runtime
package (torch, numpy) is needed only where policies are served.

On the client, the `sitecustomize` hook starts the runtime only when an
offload configuration is present (`REMOTER_CONFIG`, or `remote.yaml` in the
working directory). Workload images run many commands without offload
(calibration, teleoperation, shells), and those now behave exactly like the
unmodified tool.

## Server Stats, Session Moves, and Dispatch Hooks

These runtime pieces let a placement service outside the remoter decide where
robots' sessions run. Each piece is off unless configured.

**Server stats.** `REMOTER_METRICS_PORT` starts a small HTTP endpoint next to the
remoter listener (`remoter.serverstats`, standard library only). `GET /`
returns JSON. `GET /metrics` returns the same in the Prometheus text format
(`remoter_*`). Both report:

- live and reserved batched sessions;
- each visible GPU's memory and utilization, from `nvidia-smi`;
- the server time per action chunk (queue wait, batching window, and forward
  pass) as histogram buckets, with p50 and p95 over the last minute;
- the cascade's pressure metric, when one is configured.

With `Authorization: Bearer <REMOTER_ADMIN_TOKEN>`, `GET /` also lists each
client connection's address, sessions, and age. Without the token, connections
are left out, because they name the clients. The endpoint is plain HTTP on
`REMOTER_METRICS_HOST` (default `0.0.0.0`). Restrict it with a NetworkPolicy,
or bind it to `127.0.0.1`.

**Session moves.** `POST /move {"connection": ..., "location": ...}`, with the
admin token, marks a client connection. Without `REMOTER_ADMIN_TOKEN` there is
no `/move`. The next call from that connection does not run. Instead, it is
answered with `remoter.SessionMoved`. The client's runtime retries the call on
the old server, which serves it because a mark is used once, and moves its
objects on a thread of its own:

1. It repeats, in order, the calls that created its objects on that server, at
   the new location. A call that took an earlier object as an argument (an
   engine built around a policy) is given that object's new copy, found in
   lists, tuples, and dicts.
2. Once every object exists there, it points each proxy at its new object, all
   at once. A proxy keeps its identity, so the application holds the same
   objects. Until then, every call still goes to the old server.
3. It releases the old objects 10 seconds later (`MOVE_RELEASE_DELAY_S`), so
   calls already sent to them finish.

The robot never waits for the new server, which may first have to load a
model. If recreating fails, or the client creates an object on the old server
meanwhile, the new objects are released and the proxies stay put. With
`REMOTER_MOVE_IN_BACKGROUND=0`, the objects are recreated inside the call that
met the move, which is then repeated at the new location. Other rules:

- **Expiry.** A mark expires after 120 seconds (`MOVE_MARK_TTL_S`).
- **Move limit.** A call follows at most 2 moves (`MAX_MOVES_PER_CALL`).
- **Own objects only.** A server can move only the objects held on itself.
- **Sync and async.** Synchronous and asynchronous calls follow moves alike.
- **No torn reads.** A per-runtime reader/writer lock keeps a call from
  reading a proxy halfway through a move (a new object id with the old server).

**Idle exit.** With `REMOTER_IDLE_EXIT_S`, a server exits once it has had no
live or reserved session for that long, counted from its start. This is for
servers that no Deployment manages.

**Dispatch hooks.** `REMOTER_DISPATCH_HOOK=module:function` turns a server into
a front that runs nothing itself. The function is resolved from operator
configuration, never from a caller. Every call is handed to `hook(key, conn)`
before its function is resolved or its arguments decoded. The hook answers by
raising `RemoteRedirect` (see Redirects), or another error that the caller
sees. Hooks run on their own pool of `REMOTER_DISPATCH_WORKERS` threads
(default 64), so a call waiting minutes for a placement does not hold the
workers other calls run on. `remoter.placementfront:dispatch` is such a hook:
it asks a placement orchestrator (`XAVIER_ORCHESTRATOR_URL`) which server the
calling workload's session belongs on, and redirects the call there. Clients
need no change. The orchestrator itself is in `orchestrator/`, and its design is
in [inference-orchestrator.design.md](./specifications/inference-orchestrator.design.md).

## Connection Loss

A client notices quickly when its server goes away, and the call fails instead of
hanging:

- A call that is waiting for a result when the connection closes raises
  `remoter.ServerLostError`. So does every later call on an object that lived on
  that server, and a call to a server that cannot be reached.
- A TCP connect gives up after `REMOTER_CONNECT_TIMEOUT_S` seconds (default 10). A
  deleted pod's address drops connection attempts rather than refusing them, so
  without a deadline the connect waits for the kernel's retries.
- TCP keepalive is on for both clients and servers, so a peer that vanished
  without closing its connection (node loss, network partition) is detected and
  its connection closed. Probing starts after `REMOTER_KEEPALIVE_IDLE_S` seconds
  idle (default 30), then repeats every `REMOTER_KEEPALIVE_INTERVAL_S` seconds
  (default 10) up to `REMOTER_KEEPALIVE_COUNT` times (default 3). Set
  `REMOTER_KEEPALIVE_IDLE_S=0` to turn keepalive off.

`ServerLostError` means the objects on that server are gone. The runtime does not
recreate them, so the application decides whether to create new ones.

## Configuration Fields Referenced

The following fields are documented in upstream code and examples:

| Field                | Type    | Implemented | Usage                      |
|----------------------|---------|-------------|----------------------------|
| `serverimage`        | string  | Implemented | Server deployment image    |
| `serverreplicas`     | integer | Implemented | Deployment replica count   |
| `nodeSelector`       | map     | Implemented | Server pod node selection  |
| `securityContext`    | object  | Implemented | Container security context |
| `env`                | list    | Implemented | Environment variables      |
| `noserverdeployment` | boolean | Implemented | Skip deployment creation   |
| `remoteablecm`       | string  | Implemented | ConfigMap name             |
| `remoteableconts`    | list    | Implemented | Container filter list      |

These are documented in [remote-spec-schema.md](./specifications/remote-spec-schema.md)

## Validation and Tests

Current test coverage:

1. Unit tests: config parsing and container filtering
2. Integration tests: mutation behavior on annotated workloads
3. Security checks: no hostPath volumes or privilege escalation
4. Server readiness probe verification

Planned additions:

1. End-to-end admission test in a local Kubernetes cluster
2. Application-specific remote invocation smoke test

## Implementation Checkpoints

Teams implementing deviations must confirm:

1. `XAVIER_LIB_PATH` injection mechanism for SDK-in-image (build-time vs runtime)
2. `PODMAN` target platform images and CI cross-builds for linux/amd64
3. Admission opt-in controller implementation path (webhook vs watch pattern)
4. License permission audit evidence and storage location

## Upstream Contribution Candidates

1. Versioned MessagePack envelope + adapters PR to upstream `remoter`
2. SDK-in-image build guidance
3. Test harness and `client.yaml` examples for SDK-in-image and Podman-run flows

## Next Steps

1. Generate committed dependency lockfiles when package-host connectivity is available
2. Run controller and runtime test suites from the frozen lockfiles
3. Add Podman build/run scripts and CI cross-builds
4. Add an end-to-end admission and remote invocation test

> [!NOTE]
> For operator runbooks and end-user guides, see [README.md](./README.md) and
> [specifications/](./specifications/).
