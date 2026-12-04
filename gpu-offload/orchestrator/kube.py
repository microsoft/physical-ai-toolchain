"""Kubernetes side of the orchestrator: resolve client workloads, run servers as Deployments.

Servers are built with the controller's own ``create_server_deployment_spec``,
so they look exactly like controller-made servers, then changed in three ways:

* the orchestrator owns them, not a client: no ownerReferences, and the labels
  below, so a robot leaving never takes a server other robots use;
* they are shareable servers, with their own copy of the config and identity
  (``reconcile_shared_server_resources``), and a routing label no client watches,
  so clients reach them only through the placement front's redirects;
* the stage's cascade is off (the orchestrator places sessions), the server
  reports its load on ``REMOTER_METRICS_PORT``, and it takes move marks there
  from holders of its ``REMOTER_ADMIN_TOKEN`` (read back from the Deployment).
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import secrets
import time
import urllib.request
from dataclasses import dataclass
from typing import Any

import mutate
from kubernetes import client
from policy import ServerState, TargetConfig

logger = logging.getLogger(__name__)

MANAGED_LABEL = "xavier.orchestrator/managed"
KEY_LABEL = "xavier.orchestrator/key"
TARGET_LABEL = "xavier.orchestrator/target"
WORKLOAD_ANNOTATION = "xavier.orchestrator/workload"
STAGE_ANNOTATION = "xavier.orchestrator/stage"
METRICS_TIMEOUT_S = 2.0
ADMIN_TOKEN_ENV = "REMOTER_ADMIN_TOKEN"
# the stage keys that decide what a server runs: robots whose stages agree on these may share one
_SERVER_SHAPE_KEYS = ("serverimage", "env", "resources", "securityContext", "remoteableenv")
_CONFIG_SHAPE_KEYS = ("tls", "encryption", "env", "stubs", "remoteclasses", "remotefuncs")


@dataclass
class ServerRequest:
    """Everything needed to start a server for one client workload's stage."""

    key: str
    image: str
    namespace: str
    workload: dict[str, Any]  # the client object, as a dict
    config: dict[str, Any]  # merged xavier config (annotation + ConfigMap)
    stage: str
    workload_id: str  # the workload whose stage it builds; recorded on the server
    purpose: str = ""  # why the server starts, for the log; empty: for workload_id


def start_purpose(request: Any) -> str:
    """Why a server starts, as the start log says it."""
    return getattr(request, "purpose", "") or f"for {request.workload_id}"


class Apis:
    def __init__(self) -> None:
        self.core = client.CoreV1Api()
        self.apps = client.AppsV1Api()
        self.batch = client.BatchV1Api()
        self.rbac = client.RbacAuthorizationV1Api()
        self.networking = client.NetworkingV1Api()


def server_key(namespace: str, image: str, config: dict[str, Any], stage: str) -> str:
    stage_obj = next((item for item in config.get("serverstages", []) if item.get("name") == stage), {})
    shape = {
        "namespace": namespace,
        "image": image,
        "stage": {key: stage_obj.get(key) for key in _SERVER_SHAPE_KEYS},
        "config": {key: config.get(key) for key in _CONFIG_SHAPE_KEYS},
    }
    return hashlib.sha256(json.dumps(shape, sort_keys=True, default=str).encode()).hexdigest()[:16]


def resolve_workload(apis: Apis, workload_id: str, stage: str) -> ServerRequest:
    """Read ``namespace/Kind/name`` and its merged config; the front names it."""
    try:
        namespace, kind, name = workload_id.split("/")
    except ValueError as error:
        raise ValueError(f"workload must be namespace/Kind/name, got {workload_id!r}") from error
    readers = {
        "Deployment": apis.apps.read_namespaced_deployment,
        "StatefulSet": apis.apps.read_namespaced_stateful_set,
        "Job": apis.batch.read_namespaced_job,
        "Pod": apis.core.read_namespaced_pod,
    }
    if kind not in readers:
        raise ValueError(f"unsupported workload kind {kind!r}")
    obj = mutate.kubernetes_object_to_dict(readers[kind](name=name, namespace=namespace))
    obj.setdefault("kind", kind)
    obj.setdefault("apiVersion", "batch/v1" if kind == "Job" else "v1" if kind == "Pod" else "apps/v1")
    metadata, spec, xaviercfg = mutate.get_metadata_spec(obj, strict=True)
    if metadata is None or spec is None or xaviercfg is None:
        raise ValueError(f"{workload_id} is not an offload workload")
    config = mutate.merge_configmap_config(apis.core, xaviercfg, namespace)
    stage_obj = next((item for item in config.get("serverstages", []) if item.get("name") == stage), None)
    if stage_obj is None or stage_obj.get("placement") != mutate.PLACEMENT_ORCHESTRATED:
        raise ValueError(f"{workload_id} stage {stage!r} is not orchestrated")
    container = mutate.get_xavier_container(spec) or {}
    image = stage_obj.get("serverimage") or container.get("image") or ""
    return ServerRequest(
        key=server_key(namespace, image, config, stage),
        image=image,
        namespace=namespace,
        workload=obj,
        config=config,
        stage=stage,
        workload_id=workload_id,
    )


def _set_env(env: list[dict[str, str]], name: str, value: str) -> list[dict[str, str]]:
    return [item for item in env if item.get("name") != name] + [{"name": name, "value": value}]


def apply_metrics(state: ServerState, metrics: dict[str, Any]) -> None:
    """Load, connections, and pressure from a server's ``remoter.serverstats`` snapshot."""
    state.sessions = int(metrics.get("sessions", 0)) + int(metrics.get("reserved", 0))
    state.gpus = list(metrics.get("gpus", []))
    state.connections = [c for c in metrics.get("connections", []) if isinstance(c, dict)]
    pressure = metrics.get("pressure")
    state.pressure = float(pressure) if isinstance(pressure, (int, float)) else None
    chunks = metrics.get("chunks")
    state.chunks = dict(chunks) if isinstance(chunks, dict) else {}
    state.metrics_at = time.time()


def post_move(host: str, port: int, token: str, connection: str, location: str) -> None:
    request = urllib.request.Request(
        f"http://{host}:{port}/move",
        data=json.dumps({"connection": connection, "location": location}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=METRICS_TIMEOUT_S) as response:
        response.read()


def fetch_metrics(host: str, port: int, token: str = "") -> dict[str, Any] | None:
    """A server's snapshot; its admin token adds the client connections (see remoter.serverstats)."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    request = urllib.request.Request(f"http://{host}:{port}/", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=METRICS_TIMEOUT_S) as response:
            return json.loads(response.read())
    except (OSError, ValueError):
        return None


def claims_gpu(container: dict[str, Any]) -> bool:
    resources = container.get("resources") or {}
    return any(
        str((resources.get(kind) or {}).get("nvidia.com/gpu", "0")) not in ("", "0") for kind in ("limits", "requests")
    )


def unschedulable(pods: list[Any]) -> str:
    """Why the scheduler can place none of a server's pods (no node with a free GPU, say); "" otherwise."""
    reasons = []
    for pod in pods:
        if pod.metadata.deletion_timestamp is not None:
            continue
        conditions = (pod.status.conditions if pod.status else None) or []
        stuck = [
            c for c in conditions if c.type == "PodScheduled" and c.status == "False" and c.reason == "Unschedulable"
        ]
        if not stuck:
            return ""  # scheduled, or not yet looked at
        reasons.append(stuck[0].message or "Unschedulable")
    return reasons[0] if reasons else ""


class KubernetesTarget:
    def __init__(
        self,
        config: TargetConfig,
        apis: Apis,
        *,
        orchestrator_namespace: str,
        metrics_port: int,
        namespaces: tuple[str, ...] = (),
    ) -> None:
        self.config = config
        # empty: list servers cluster-wide; else only here, where its Roles grant access
        self.namespaces = namespaces
        self.apis = apis
        self.orchestrator_namespace = orchestrator_namespace
        self.metrics_port = metrics_port

    @property
    def name(self) -> str:
        return self.config.name

    def server_spec(self, request: ServerRequest, deployment_name: str) -> dict[str, Any]:
        config = copy.deepcopy(request.config)
        for stage in config.get("serverstages", []):
            if stage.get("name") != request.stage:
                continue
            stage.pop("placement", None)
            stage["shareable"] = True
            stage["serverreplicas"] = 1
            env = list(stage.get("env") or [])
            env = _set_env(env, "REMOTER_METRICS_PORT", str(self.metrics_port))
            env = _set_env(env, "BATCHED_POLICY_MAX_SESSIONS", str(self.config.max_sessions))
            # the orchestrator places every session; a full server must not pass loads on
            env = _set_env(env, "BATCHED_POLICY_CASCADE_LOCATIONS", "")
            env = _set_env(env, "BATCHED_POLICY_OVERFLOW_SERVERS", "")
            env = _set_env(env, ADMIN_TOKEN_ENV, secrets.token_hex(16))
            for name, value in sorted(self.config.server_env.items()):
                env = _set_env(env, name, value)
            stage["env"] = env
        metadata = request.workload["metadata"]
        spec = mutate.get_metadata_spec(request.workload, strict=True)[1]
        deployment = mutate.create_server_deployment_spec(
            metadata,
            spec,
            config,
            request.stage,
            request.workload,
            deployment_name=deployment_name,
            server_selector=deployment_name,  # no client watches this label
            node_selector=dict(self.config.node_selector) or None,
        )
        if deployment is None:
            raise ValueError(f"{request.workload_id} has no server to build for stage {request.stage!r}")
        labels = {MANAGED_LABEL: "true", KEY_LABEL: request.key, TARGET_LABEL: self.name}
        deployment["metadata"].pop("ownerReferences", None)
        deployment["metadata"]["labels"].update(labels)
        annotations = deployment["metadata"].setdefault("annotations", {})
        annotations[WORKLOAD_ANNOTATION] = request.workload_id
        annotations[STAGE_ANNOTATION] = request.stage
        deployment["spec"]["template"]["metadata"]["labels"].update(labels)
        return deployment

    def start(self, request: ServerRequest) -> ServerState:
        name = mutate._bounded_kubernetes_name(f"xo-{request.key[:8]}-{secrets.token_hex(3)}")
        deployment = self.server_spec(request, name)
        self.apis.apps.create_namespaced_deployment(namespace=request.namespace, body=deployment)
        try:
            # its own config copy, identity, and account, owned by the Deployment
            mutate.reconcile_shared_server_resources(
                self.apis.core,
                self.apis.rbac,
                None,
                namespace=request.namespace,
                deployment_name=name,
                creator=request.workload,
                xaviercfg=request.config,
                apps_api=self.apis.apps,
            )
            self._network_policy(request.namespace, name)
        except Exception:
            # half set up, it would run without its identity or policy; nobody else knows its name yet
            self.stop(ServerState(name=name, target=self.name, key=request.key, namespace=request.namespace))
            raise
        logger.info("started server %s/%s on %s %s", request.namespace, name, self.name, start_purpose(request))
        return ServerState(name=name, target=self.name, key=request.key, namespace=request.namespace)

    def _network_policy(self, namespace: str, name: str) -> None:
        deployment = mutate.kubernetes_object_to_dict(
            self.apis.apps.read_namespaced_deployment(name=name, namespace=namespace)
        )
        deployment.setdefault("apiVersion", "apps/v1")
        deployment.setdefault("kind", "Deployment")
        policy = mutate.create_server_network_policy_spec(deployment)
        if policy is None:
            return
        policy["metadata"]["ownerReferences"] = [mutate._owner_reference_to(deployment)]
        # the orchestrator reads the server's load from its namespace
        policy["spec"]["ingress"].append(
            {
                "from": [
                    {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": self.orchestrator_namespace}}}
                ],
                "ports": [{"protocol": "TCP", "port": self.metrics_port}],
            }
        )
        mutate.reconcile_named_network_policy(
            self.apis.networking, namespace=namespace, policy_name=policy["metadata"]["name"], desired_spec=policy
        )

    def _managed_deployments(self) -> list[Any]:
        selector = f"{MANAGED_LABEL}=true,{TARGET_LABEL}={self.name}"
        if not self.namespaces:
            return self.apis.apps.list_deployment_for_all_namespaces(label_selector=selector).items
        items: list[Any] = []
        for namespace in self.namespaces:
            items.extend(self.apis.apps.list_namespaced_deployment(namespace, label_selector=selector).items)
        return items

    def refresh(self) -> list[ServerState]:
        deployments = self._managed_deployments()
        servers = []
        for item in deployments:
            deployment = mutate.kubernetes_object_to_dict(item)
            metadata = deployment["metadata"]
            namespace = metadata.get("namespace", "default")
            state = ServerState(
                name=metadata["name"],
                target=self.name,
                key=(metadata.get("labels") or {}).get(KEY_LABEL, ""),
                namespace=namespace,
                workload=(metadata.get("annotations") or {}).get(WORKLOAD_ANNOTATION, ""),
                stage=(metadata.get("annotations") or {}).get(STAGE_ANNOTATION, ""),
            )
            container = deployment["spec"]["template"]["spec"]["containers"][0]
            # no device-plugin claim: it uses the node's GPUs alongside whatever else runs there
            state.shared_gpu = not claims_gpu(container)
            port = mutate.get_env_var(container, "REMOTERPORT") or "9000"
            token = mutate.get_env_var(container, ADMIN_TOKEN_ENV) or ""
            app = deployment["spec"]["selector"]["matchLabels"]["app"]
            pods = self.apis.core.list_namespaced_pod(namespace=namespace, label_selector=f"app={app}").items
            for pod in pods:
                ready = any(
                    condition.type == "Ready" and condition.status == "True"
                    for condition in (pod.status.conditions or [])
                )
                if ready and pod.status.pod_ip and pod.metadata.deletion_timestamp is None:
                    state.ready = True
                    state.location = f"tcp://{pod.status.pod_ip}:{port}"
                    state.admin = {"host": pod.status.pod_ip, "token": token}
                    state.node = pod.spec.node_name or ""
                    metrics = fetch_metrics(pod.status.pod_ip, self.metrics_port, token)
                    if metrics is not None:
                        apply_metrics(state, metrics)
                    break
            if not state.ready:
                state.unschedulable = unschedulable(pods)
            servers.append(state)
        return servers

    def mark_move(self, server: ServerState, connection: str, location: str) -> None:
        """Have ``connection``'s next call on ``server`` answered with SessionMoved(location)."""
        if not server.admin.get("token"):
            raise RuntimeError(f"{server.name} takes no move marks (no {ADMIN_TOKEN_ENV})")
        post_move(server.admin["host"], self.metrics_port, server.admin["token"], connection, location)

    def stop(self, server: ServerState) -> None:
        try:
            # its config copy, identity, account, and network policy are owned by it and go too
            self.apis.apps.delete_namespaced_deployment(
                name=server.name, namespace=server.namespace, propagation_policy="Background"
            )
        except client.exceptions.ApiException as error:
            if error.status != 404:
                raise
