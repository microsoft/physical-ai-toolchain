---
title: remote.yaml Schema
description: Schema and examples for remote.yaml offload specification
ms.date: 2026-12-03
ms.topic: reference
---

Specification for the `remote.yaml` ConfigMap consumed by the offload controller.
The ConfigMap is referenced by annotation `xavierconfig` and contains this schema
in the key `data.remote.yaml`.

## Overview

Transparent GPU offloading runs a lightweight control container next to the robot
while heavy inference executes in a GPU server-stage pod. Fully-qualified Python
classes and functions named in `remote.yaml` execute in the server-stage pod with
no application code changes.

The control container calls its policy as if it ran locally; the platform
intercepts named symbols and routes execution to the GPU pod. This separation
keeps the robot container lightweight while GPU capacity is reserved for inference.

> [!WARNING]
> Treat write access to `remote.yaml` as equivalent to arbitrary Deployment
> creation in its namespace. The controller assumes ConfigMap editors are trusted
> deployment operators authorized to select images and use the workload's
> service account, runtime class, image pull secrets, and permitted mounts. Do
> not grant this access to less-trusted users or automation.

## Top-Level Keys

`remote.yaml` requires at least one non-empty execution section:
`serverstages`, `remoteclasses`, or `remotefuncs`. When classes or functions are
configured without `serverstages`, the controller materializes the default
unnamed stage.

| Key                         | Type             | Required | Purpose                                                                                          |
|-----------------------------|------------------|----------|--------------------------------------------------------------------------------------------------|
| `serverstages`              | list of objects  | No       | Define named GPU worker pods                                                                     |
| `remoteclasses`             | list of mappings | No       | Classes whose methods execute in stages                                                          |
| `remotefuncs`               | list of mappings | No       | Functions that execute in stages                                                                 |
| `stubs`                     | mapping          | No       | Server implementations behind client-facing paths; see [stubs](#stubs)                           |
| `allowedmodules`            | list of strings  | No       | Permit additional runtime module imports                                                         |
| `encryption`                | boolean          | No       | Encrypt and authenticate RPC payloads; default `true`, or `false` when `tls` is set              |
| `tls`                       | boolean or map   | No       | Mutual TLS on TCP connections, and keys for Zenoh connections; see [tls](#tls)                   |
| `networkPolicy`             | boolean          | No       | Restrict server ingress to the namespace                                                         |
| `networkPolicyAllowedCidrs` | list of strings  | No       | CIDRs outside the cluster also allowed to reach the servers; see [networkPolicy](#networkpolicy) |

## networkPolicy

`networkPolicy` defaults to `true`. The controller creates one ingress
NetworkPolicy for each generated server Deployment. The policy selects only the
server pods and permits TCP and UDP traffic to `REMOTERPORT` from pods in the
same namespace.

The client workload is not selected by these policies, so its inbound and
outbound connectivity is unchanged.

```yaml
networkPolicy: false
serverstages:
  - name: gpu
    perclient: false
```

Set `networkPolicy: false` only when the cluster CNI does not enforce Kubernetes
NetworkPolicy or when another network-security layer manages server ingress.
NetworkPolicy enforcement is additive and depends on the installed CNI.

`networkPolicyAllowedCidrs` admits clients outside the cluster, such as a
simulator host or a robot on the lab network, to the server pods. Each entry is
an IPv4 or IPv6 CIDR, and the policy allows `REMOTERPORT` from those blocks as
well as from the namespace. The list is a top-level setting; a server stage
cannot set it. The controller records it on the server Deployment, so the
policy is rebuilt the same way when the Deployment is reconciled. Pair it with
`tls`: the policy only opens the port, and the certificate decides who may
call.

```yaml
tls: true
networkPolicyAllowedCidrs:
  - 192.0.2.0/24
serverstages:
  - name: gpu
    perclient: false
```

## encryption

`encryption` defaults to `true`. AES-GCM encrypts and authenticates RPC data
messages. The controller generates one random 32-byte key per opted-in workload,
stores it in a controller-managed Kubernetes Secret, and mounts the same key
read-only into the client containers and every generated server stage.

Encrypted frames authenticate their protocol version and issuance time. The
runtime rejects frames older than 300 seconds or more than 30 seconds ahead of
the receiver's wall clock, and tracks recently accepted nonces in a bounded
process-wide replay window. Nonces still in the window are rejected before RPC
decoding and handler dispatch. If the cache still holds 250,000 entries after expiry
cleanup, new frames are rejected without evicting unexpired nonces. This
fail-closed capacity limit remains; receiver/session sequencing is separate
work tracked in [#1938](https://github.com/microsoft/physical-ai-toolchain/issues/1938)
and [#1693](https://github.com/microsoft/physical-ai-toolchain/issues/1693).
Peers must keep clocks synchronized (for example with NTP). Frames outside
the freshness limits are rejected with a stale or future-dated error that
includes the observed age or skew and a clock synchronization reminder.

```yaml
encryption: true
serverstages:
  - name: gpu
    perclient: false
```

The key value is generated during reconciliation and does not appear in Helm
values, workload manifests, ConfigMaps, command-line arguments, or environment
variables. The manifest contains only the generated Secret name and the
`REMOTER_KEY_FILE` path.

`encryption` is a top-level workload setting because the runtime uses one
transport key for all server stages. Configure it before creating the workload;
changing the ConfigMap does not mutate an existing client pod template.

Set `encryption: false` only for trusted development environments that require
plaintext RPC. NetworkPolicy isolation does not authenticate same-namespace
peers and does not replace transport authentication.

## tls

`tls` puts every TCP connection between a client and its servers behind mutual
TLS 1.3. Each process presents one certificate as server and as client and
verifies the peer's chain against the same authority. Identity comes from the
certificate, not from a key shared by one workload, so a server can accept
clients from other workloads and a client can trust a server outside the
cluster. One CA may sign for a whole cluster, so the chain alone is not
enough: certificates name their namespace in a URI SAN
(`spiffe://xavier.offload/ns/<namespace>/...`), and both ends accept a peer
only from their own namespace. `REMOTER_TLS_PEER_NAMESPACES` (comma-separated,
`*` for any) adds namespaces. Certificates that name no namespace accept only
each other.

| Key               | Value                                                                       |
|-------------------|-----------------------------------------------------------------------------|
| `true`            | Read the paths from `REMOTER_TLS_CA`, `REMOTER_TLS_CERT`, `REMOTER_TLS_KEY` |
| `ca`              | PEM bundle the peer's certificate must chain to                             |
| `cert`, `key`     | This process's PEM certificate and private key                              |
| `verify_hostname` | Check the server name against its certificate; default `false`              |

Hostname verification is off by default because servers are addressed by pod
or host IP; enable it when servers have stable names in their certificates.
With `tls` set, the AES-GCM message layer is redundant and `encryption`
defaults to `false`; set `encryption: true` alongside `tls` to run both. TLS
covers the TCP transport; unix sockets stay local and UDP is not wrapped.
Zenoh connections cross a router, so with `tls` each one agrees on its own
AES-GCM key, signed with both sides' certificates, and frames are encrypted
end to end, with the same namespace check (see Zenoh Locations in
[XAVIER-PORTING.md](../XAVIER-PORTING.md)). The mapping form is for runtimes
that read `remote.yaml` themselves; the controller accepts only `true` or
`false`, issues each workload a certificate, and mounts it (see Workload
certificates in [gpu-offload.specification.md](./gpu-offload.specification.md)).
Opening a connection costs one handshake, about 1.7 ms on loopback, and per
frame TLS costs no more than the AES-GCM layer it replaces.

`tls` is a top-level workload setting, like `encryption`. Configure it before
creating the workload; changing it needs the workload to be recreated.

```yaml
tls: true
serverstages:
  - name: gpu
    perclient: false
```

## allowedmodules

The runtime imports only modules present in its exact-match allowlist. Modules
referenced by `remoteclasses`, `remotefuncs`, and `stubs` are added automatically.
Use `allowedmodules` for modules that RPC reconstruction requires but the remote
symbol configuration does not reference directly.

The runtime builds an exact callable policy after expanding
`servercallablemethods`, applying `serverdeniedmethods` and `noremotefuncs`,
and resolving stub mappings. It freezes the policy before opening the RPC
listener. Each request must provide matching `key`, module, class, and function
fields, and the resulting canonical identity must be in the frozen policy.
Rejection occurs before argument rehydration, module import, attribute lookup,
or class construction.

Standalone deployments build the same policy from the local `remote.yaml`.
They do not require Kubernetes or the controller. Configure all remote
functions and classes before starting the runtime; authorization cannot expand
after startup. The deprecated `--allowall` runtime option is rejected because
it bypasses exact callable authorization.

```yaml
allowedmodules:
  - mypackage.shared_types
```

Parent package names and similarly prefixed modules are not implicitly allowed.

## serverstages

A **stage** is a GPU worker pod hosting offloaded classes and functions.

| Field       | Type    | Required | Meaning                                     |
|-------------|---------|----------|---------------------------------------------|
| `name`      | string  | Yes      | Stage identifier (empty string is default)  |
| `perclient` | boolean | Yes      | `false`: shared pod; `true`: per-client pod |
| `resources` | map     | Yes      | Kubernetes resource requests/limits         |

**Example:**

```yaml
serverstages:
  - name: gpu
    perclient: false
    resources:
      limits:
        nvidia.com/gpu: 1
```

The `resources` map follows standard Kubernetes container resource shape. GPU
allocation is expressed under `resources.limits` with key `nvidia.com/gpu`.

## remoteclasses

Each entry is a single-key map: the key is a fully-qualified class path, value
selects the target stage. Method calls on instances execute transparently in the
stage pod.

| Field                   | Type            | Required | Meaning                                                        |
|-------------------------|-----------------|----------|----------------------------------------------------------------|
| _(map key)_             | string          | Yes      | Class path in `module.path/ClassName` form                     |
| `remoteloc`             | string          | Yes¹     | Target `serverstages` entry `name`                             |
| `instantiateon`         | list of strings | No¹      | Stages (or `host:port` locations) to create each instance on   |
| `servercallablemethods` | list of strings | No       | Exact names or glob patterns accepted as inbound server calls  |
| `serverdeniedmethods`   | list of strings | No       | Exact names or glob patterns removed from the server allowlist |
| `noremotefuncs`         | list of strings | No       | Method names that remain local in the calling process          |

¹ Set exactly one of `remoteloc` and `instantiateon`.

Method patterns use case-sensitive, full-name shell matching. The runtime
expands patterns against concrete and inherited methods during startup, logs
wildcard expansions, and stores only exact canonical callable keys. A pattern
that matches no methods fails startup. Denials take precedence over allows.

Use exact names for production configurations. Wildcards also authorize methods
introduced by future dependency versions when those names match the configured
pattern.

**Example:**

```yaml
remoteclasses:
  - "mypackage.policy/Policy":
      remoteloc: gpu
      servercallablemethods:
        - __init__
        - start
        - get_*
        - stop
      serverdeniedmethods:
        - get_debug_*
```

`servercallablemethods: ["*"]` accepts every discovered method, including
inherited and private methods. Use this only when the complete class API is an
intentional RPC surface.

**Multi-location objects.** With `instantiateon`, constructing an instance runs
the constructor on every listed location, and the client's object stands for
all of them. Each method call goes to one of them, chosen by the stage's
routing weights, so the servers share the calls. Objects returned by factory
functions are replicated the same way; methods and async calls cannot create
multi-location objects. When the routing table for the stage
changes (servers added or removed), the runtime creates the instance on new
servers by repeating the constructor and releases it on servers that left. If
a server's connection is lost, calls continue on the remaining instances, and
the object fails only when none is left.

Each instance keeps its own state, and consecutive calls may land on different
instances. Use `instantiateon` for stateless services or for state every
replica can rebuild, not for objects whose calls depend on earlier calls (such
as a policy with an action queue); for those, use batched shared policies
(`stubs`) instead.

```yaml
remoteclasses:
  - "mypackage.encoder/Encoder":
      instantiateon: [gpu-a, gpu-b]
      servercallablemethods: [__init__, encode]
```

## remotefuncs

Each entry is a single-key map: the key is a fully-qualified function path, value
selects the target stage and declares instancing semantics. Calls execute
transparently in the stage pod.

| Field            | Type    | Required | Meaning                                                                                                      |
|------------------|---------|----------|--------------------------------------------------------------------------------------------------------------|
| _(map key)_      | string  | Yes      | Path in `module.path//function` or `module.path/Class/method` form                                           |
| `singleinstance` | boolean | No       | `true`: called once, then the first result is memoized and returned to every later caller; `false`: per-call |
| `remoteloc`      | string  | Yes      | Target `serverstages` entry `name`                                                                           |

Set `singleinstance: true` on functions that load heavy resources so the model
loads once in the stage pod and every call reuses it.

> [!WARNING]
> `singleinstance` memoizes the return value; the function body runs exactly once.
> Setting it on a per-call method such as `get_action` makes the stage return the
> first action forever, which reads as a policy that emits a constant output rather
> than as an error. Restrict it to calls whose result is the loaded resource.

**Example:**

```yaml
remotefuncs:
  - "mypackage.checkpoint/Checkpoint/load_model":
      singleinstance: true
      remoteloc: gpu
  - "mypackage.checkpoint/Checkpoint/get_action":
      remoteloc: gpu
```

## stubs

`stubs` maps a client-facing class or function path to the path the server
executes instead. Client code and the `remoteclasses`/`remotefuncs` entries stay
unchanged; the server decorates the mapped implementation and rewrites incoming
method calls to it. Returned server objects rehydrate on the client as proxies
of the client-facing class.

| Key           | Value                                    |
|---------------|------------------------------------------|
| _(map key)_   | Path the client imports and calls        |
| _(map value)_ | Path the server executes for that target |

Both sides of an entry must use the same path form: class to class, or function
to function. Parameters configured on the client-facing entry, including
`remoteloc`, `singleinstance`, and `servercallablemethods`, apply to the server
implementation, so list the implementation's method names. The server imports
the client-facing module as well as the implementation module, because clients
send arguments typed by the client-facing API and `class2dict` only
reconstructs types whose defining module is loaded. Methods the client-facing
class inherits, such as `torch.nn.Module.to`, are rewritten to the
implementation class as well.

**Example:**

```yaml
remoteclasses:
  - "lerobot.policies.act.modeling_act/ACTPolicy":
      remoteloc: gpu
      servercallablemethods:
        - select_action
        - reset
        - to
        - eval
remotefuncs:
  - "lerobot.rollout.context//_load_pretrained_policy":
      remoteloc: gpu
stubs:
  "lerobot.policies.act.modeling_act/ACTPolicy": "remoter.adapters.lerobot/BatchedPolicy"
  "lerobot.rollout.context//_load_pretrained_policy": "remoter.adapters.lerobot//load_batched_policy"
```

The runtime ships the implementations this example points to. `remoter.batching`
holds the framework-neutral parts: one shared model per checkpoint, a scheduler
that merges concurrent requests into one forward pass, a per-process session cap,
and a cascade that redirects loads to sibling or overflow servers when the cap,
the GPU, or an external metric says the server is full. `remoter.adapters`
holds the client-facing surfaces per framework; `remoter.adapters.lerobot`
mirrors the LeRobot `PreTrainedPolicy` inference API. Both need the `batching`
extra of the runtime package (torch), which a workload image already satisfies.
Their settings are listed under Batched Shared Policies in
[XAVIER-PORTING.md](../XAVIER-PORTING.md).

## Minimal Valid Example

Complete, internally consistent `remote.yaml` with one shared GPU stage, one
offloaded class, and two offloaded functions (one with single instancing):

```yaml
serverstages:
  - name: gpu
    perclient: false
    resources:
      limits:
        nvidia.com/gpu: 1
remoteclasses:
  - "mypackage.policy/Policy":
      remoteloc: gpu
remotefuncs:
  - "mypackage.checkpoint/Checkpoint/load_model":
      singleinstance: true
      remoteloc: gpu
  - "mypackage.checkpoint/Checkpoint/get_action":
      remoteloc: gpu
```

## Controller ConfigMap Fields (Deprecated)

The following fields in the ConfigMap annotation are deprecated in favor of
per-stage configuration. They are currently used by the controller but should
not be relied upon in new code.

| Field                | Type                | Implemented | Purpose                                                                                                                               |
|----------------------|---------------------|-------------|---------------------------------------------------------------------------------------------------------------------------------------|
| `serverimage`        | string              | Implemented | Image for server deployment                                                                                                           |
| `serverreplicas`     | integer             | Implemented | Number of deployment replicas                                                                                                         |
| `nodeSelector`       | map or list of maps | Implemented | Node selection for server pods; one Deployment per list entry                                                                         |
| `securityContext`    | object              | Implemented | Validated security context for containers                                                                                             |
| `env`                | list                | Implemented | Environment variables for containers                                                                                                  |
| `remoteableenv`      | list                | Implemented | Client env var names allowed onto server                                                                                              |
| `noserverdeployment` | boolean             | Implemented | Skip server deployment creation                                                                                                       |
| `shareable`          | boolean             | Implemented | Server outlives its creator for joined clients (stage, needs `tls`)                                                                   |
| `sharedworkload`     | string              | Implemented | Join that workload's shareable server as an owner (stage)                                                                             |
| `placement`          | string              | Implemented | `controller` (default) or `orchestrated`: a placement front asks the orchestrator which server each session uses (stage, needs `tls`) |
| `remoteablecm`       | string              | Implemented | ConfigMap name (required)                                                                                                             |
| `remoteableconts`    | list                | Implemented | Container names to mutate (optional)                                                                                                  |

Future work will move configuration into the stage definitions above and deprecate
these top-level fields.

## Scheduling

Pod placement (node selectors, runtime class, tolerations) is configured on the
workload rather than in `remote.yaml`. The offload spec focuses on what to offload
and to which stage; infrastructure concerns remain workload-level.

## Validation

Implementers should validate:

1. Each `serverstages[*].name` is unique
2. Each `remoteloc` references a declared stage `name`
3. `resources.limits.nvidia.com/gpu` is a positive integer when GPU offloading
4. Class paths follow `module.path/ClassName`; function paths use `module.path//function` or `module.path/Class/method`
5. `singleinstance` is only used for functions/methods, not classes

## Workload Opt-In Contract

A workload opts in with three signals (see
[gpu-offload.specification.md](./gpu-offload.specification.md)):

1. Label `xavier: "true"`
2. Annotation `xavierconfig: <configmap-name>`
3. Env `REMOTERPORT` in main container

The ConfigMap holds this `remote.yaml` under key `data.remote.yaml`.
