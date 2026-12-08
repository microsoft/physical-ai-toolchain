---
title: GPU Offload Specification
description: Opt-in contract and behavior specification
ms.date: 2026-12-03
ms.topic: specification
---

Authoritative specification for the opt-in GPU-offloading contract a workload
consumes and the mutating controller's observable behavior.

## Opt-in Contract

A workload opts in through three required signals. Omitting any one disables
offloading for that workload.

| Signal                    | Location          | Value               | Purpose               |
|---------------------------|-------------------|---------------------|-----------------------|
| Label `xavier`            | Workload metadata | `"true"`            | Select for mutation   |
| Annotation `xavierconfig` | Workload metadata | ConfigMap name      | Reference remote.yaml |
| Env `REMOTERPORT`         | Main container    | Port (e.g. `30001`) | Server endpoint       |

The annotation value points to a ConfigMap containing the `remote.yaml` offload
specification. See [remote-spec-schema.md](./remote-spec-schema.md) for schema.

## Namespace Trust Model

GPU offload treats a namespace as a single administrative trust boundary.
Principals that can create or modify the referenced `remote.yaml` ConfigMap must
already be authorized to create arbitrary Deployments in that namespace.

ConfigMap write access is privileged because `remote.yaml` can select the server
image, environment, scheduling, resources, and transferable workload data. The
generated server can also use the client workload's service account, image pull
secrets, runtime class, and permitted mounts. Treat modification of an offload
ConfigMap as equivalent to deploying code with that execution context.

This trust model requires:

- No less-trusted principal or automation has write access to offload ConfigMaps
- ConfigMap writers may create arbitrary Deployments and select container images
- ConfigMap writers may use the referenced service accounts, identities, and data
- Workloads with different trust levels run in separate namespaces
- Service accounts and workload identities follow least privilege
- Admission policy restricts images and pod capabilities where required

The controller does not provide privilege separation between ConfigMap editors
and workload deployment operators. A shared or multi-tenant namespace requires an
administrator-owned profile system or an equivalent admission control boundary;
that model is not implemented.

## Controller Behavior

The mutating webhook watches Pods, Deployments, Jobs, and StatefulSets.

When a workload carries all three opt-in signals:

1. The controller adds a ConfigMap volume mount (read-only at `/xavierconfig`)
2. The controller injects `REMOTER_CONFIG`, `CONFIGFROMKUBE`, `XAVIER_CONTAINER`,
   and downward API identity fields
3. The reconciler creates server Deployments for configured server stages
4. Generated server containers receive a readiness probe for `/ready.txt`

The controller does not:

- Add hostPath volumes, host namespaces, or privileged security contexts
- Copy Secret volumes, or `projected` volumes that combine a Secret source, from
  the client container onto the generated server
- Copy the client container's environment onto the generated server, except for
  offload-protocol fields and names explicitly listed in `remoteableenv`
- Modify the application container entrypoint or command
- Add a readiness probe to application containers

**Shared servers:**

A server stage marked `shareable: true` (with `tls: true`) gives its server
Deployment its own ConfigMap (a copy of the creating client's `remote.yaml`), TLS
Secret (a copy of the creator's certificate), ServiceAccount, and a Role and
RoleBinding granting `pods` get/list/watch for replica discovery. All of these, and
the server's NetworkPolicy, are owned by the server Deployment, so they live
exactly as long as it does. A client whose stage sets `sharedworkload: <name>`
creates no server; the controller points its `SERVERLABEL` at that workload's
server and adds the client to the server Deployment's `ownerReferences`.
Kubernetes garbage-collects an object only after all of its owners are gone, so
the server, and everything it owns, outlives any one client and is removed when
the last one leaves. Reconciling the creator never removes owners other clients
added. When the stage has a list of node selectors, the client joins every
server Deployment of the stage. When the creator drops or renames the stage, it
only removes itself from the owners of a server other clients still own; the
server is deleted with its last owner. A server already being deleted is not
joined. Joining a server that is not shareable leaves it untouched and logs a
warning: the client still reaches it, but it goes away with its creator.

The objects a shareable server owns have names derived from its Deployment
(`<deployment>-config`, `<deployment>-tls`, and `<deployment>` for the account
and role). If an object with such a name exists and the controller did not
create it for that server, reconciliation fails with an error instead of
overwriting it, reusing it, or making it depend on the server.

**Orchestrated placement:**

A server stage with `placement: orchestrated` (which needs `tls: true`) gets a
placement front instead of a server. The front's Deployment keeps the
server's image, config, identity, and routing label, so clients reach it
exactly as they would reach the server. It runs one replica with no resources
and no GPU: the controller removes the container's resources and the
`NVIDIA_VISIBLE_DEVICES` and `NVIDIA_DRIVER_CAPABILITIES` variables. The
controller sets `REMOTER_DISPATCH_HOOK=remoter.placementfront:dispatch` and
tells the front its orchestrator URL (`XAVIER_ORCHESTRATOR_URL`, by default
the `xavier-orchestrator` Service in the controller namespace), workload, and
stage. The front gets a projected service-account token with the audience
`xavier-orchestrator`, valid for one hour and refreshed by the kubelet, so the
orchestrator can tell which pod asks. The front redirects each call to the
server the orchestrator picks; the orchestrator creates those servers (see
[inference-orchestrator.design.md](./inference-orchestrator.design.md)). A stage
cannot combine `placement: orchestrated` with `shareable`, `sharedworkload`,
`perclient`, or `noserverdeployment`.

**Workload certificates:**

With `tls: true`, the controller issues each workload an EC P-256 certificate
from its CA (`xavier-offload-ca`, in the controller namespace or
`XAVIER_TLS_CA_NAMESPACE`, the chart's `mutate.offloadCaNamespace`), valid for
`XAVIER_TLS_CERT_DAYS` days (default 365), and creates the CA on first use. The
client and its server Deployments mount the same certificate Secret, which
holds `ca.crt`, `tls.crt`, and `tls.key`; the CA key never leaves the CA
Secret. Certificates carry subject and authority key identifiers, which Python
3.13 and later require, and a URI SAN naming the workload's namespace,
`spiffe://xavier.offload/ns/<namespace>/workload/<name>`. One CA signs for the
whole cluster, so the runtime accepts a peer only from its own namespace (see
`tls` in remote-spec-schema.md). Reconciliation issues a workload a new
certificate once less than a third of its lifetime, at most 30 days, is left,
when the CA certificate changes, or when an older certificate lacks the
identifiers or the namespace. The Secret is updated in place; a workload
loads its certificate when it starts, so a restart within that window picks up
the new one. A CA created without a subject key identifier is signed again with
the same key, so certificates it issued stay valid. The controller does this
when it starts and when it next uses the CA, so off-cluster identities can be
issued on an upgraded cluster before any workload runs with TLS. Anyone who can
read the CA Secret can issue certificates every workload in the cluster trusts:
keep it in a namespace only the controller and cluster administrators can read.

**Container filtering:**

If `xavierconfig` includes `remoteableconts` list, only those named containers
are mutated; others are left unchanged.

**Environment filtering:**

The generated server does not inherit the client container's environment by
default. Only offload-protocol variables the controller itself injects (e.g.
`REMOTER_CONFIG`, `XAVIER_CONTAINER`) and client variables named in
`remoteableenv` are copied onto the server; everything else -- including
`valueFrom` references such as `secretKeyRef` -- is left behind so a client's
credentials aren't exposed to a separately specified server image or node.

## Controller Health

The controller exposes separate process-liveness and reconciliation-readiness
endpoints:

| Endpoint   | Success condition                                                        |
|------------|--------------------------------------------------------------------------|
| `/healthz` | The admission HTTP server is running                                     |
| `/readyz`  | Initial cluster reconciliation completed and all watch workers are alive |

Initial reconciliation retries with bounded exponential backoff when a
cluster-wide list operation fails. Pod, Deployment, Job, and StatefulSet watch
workers start only after the initial synchronization succeeds. Watch failures
also retry with bounded backoff.

`/readyz` returns HTTP 503 while initial synchronization is pending, a required
watch worker is stopped or reconnecting after an API failure, or reconciliation
is stopping. The Helm readiness probe uses this endpoint so Kubernetes does not
route admission traffic to a controller that cannot create the corresponding
server resources.

## Configuration Fields

The `remote.yaml` ConfigMap in `data.remote.yaml` may include these fields:

| Field                       | Type                  | Implemented | Notes                                                                                |
|-----------------------------|-----------------------|-------------|--------------------------------------------------------------------------------------|
| `serverimage`               | string                | Implemented | Server container image; defaults to application image                                |
| `serverreplicas`            | integer               | Implemented | Server Deployment replica count                                                      |
| `nodeSelector`              | map, or list of maps  | Implemented | Server pod node selection; a list makes one server Deployment per entry              |
| `securityContext`           | object                | Implemented | Validated server container security context                                          |
| `env`                       | list of name/value    | Implemented | Environment merged into server container                                             |
| `remoteableenv`             | list of strings       | Implemented | Client env var names allowed onto the server                                         |
| `encryption`                | boolean               | Implemented | AES-GCM with a controller-managed key; defaults to `true`                            |
| `tls`                       | boolean               | Implemented | Mutual TLS with a controller-issued certificate                                      |
| `networkPolicy`             | boolean               | Implemented | Same-namespace RPC ingress; defaults to `true`                                       |
| `noserverdeployment`        | boolean               | Implemented | Skips server Deployment creation                                                     |
| `networkPolicyAllowedCidrs` | list of strings       | Implemented | Off-cluster CIDRs also admitted to server pods                                       |
| `shareable`                 | boolean (stage)       | Implemented | Server owns its config, identity, and account so joined clients keep it; needs `tls` |
| `sharedworkload`            | string (stage)        | Implemented | Join that workload's shareable server as an owner; implies `noserverdeployment`      |
| `placement`                 | string (stage)        | Implemented | `orchestrated`: a placement front instead of a server; needs `tls`                   |
| `serverstages`              | list of stage objects | Implemented | Shared and per-client server stages                                                  |
| `remoteablecm`              | string                | Implemented | ConfigMap name (required by controller)                                              |
| `remoteableconts`           | list of strings       | Implemented | Container names to mutate (optional filter)                                          |

## Behavior Guarantees

1. Mutation is opt-in: controller only acts on workloads with all three signals
2. Immutable remote.yaml: ConfigMap mounted read-only
3. No container privilege escalation: controller never adds privileged contexts
4. Atomic per-workload: all containers in a workload see consistent mutation
5. Idempotent: re-applying the same workload manifest produces same result
6. Peer authentication: AES-GCM is enabled by default with an explicit plaintext opt-out
7. Callable authorization: exact identities are checked against an immutable policy before import or argument rehydration
8. Secret isolation: encryption keys are generated in-cluster and mounted as files
9. Server isolation: generated server pods accept RPC traffic only from their namespace by default

## Validation

Test coverage:

1. Unit tests for config parsing and workload filtering
2. Integration test: annotated Pod with ConfigMap produces expected mutations
3. Security review: generated manifests have no privilege escalation
4. Edge cases: malformed YAML, missing ConfigMaps, unrecognized container names

## Unsupported / Deferred Features

The following are planned but NOT currently implemented:

- `hostPath`-driven SDK delivery and node-agent deployment
- Docker socket mounting and runtime package installation
- Host network, PID, or IPC namespace propagation
- Legacy pickle compatibility

These are documented in [XAVIER-PORTING.md](../XAVIER-PORTING.md) as deviations
or planned work.

## Tier Model

GPU offloading is a T3–T4 capability (single-site to multi-site deployment
topology). It is NOT T5 (fleet intelligence). See
[docs/design/tier-model.md](../../docs/design/tier-model.md).
