from __future__ import annotations

import base64
import copy
import http.client
import importlib.util
import json
import os
import threading
import types
from collections.abc import Callable
from typing import Any

import pytest
from kubernetes import client


def _load_mutate_module():
    here = os.path.dirname(__file__)
    modpath = os.path.join(here, "..", "mutate.py")
    spec = importlib.util.spec_from_file_location("gpu_offload_mutate", modpath)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeConfigMap:
    def __init__(self, data):
        self.data = data


class _FakeCoreApi:
    def __init__(self, configmaps=None, secrets=None):
        self.configmaps = configmaps or {}
        self.secrets = secrets or {}
        self.actions = []

    def read_namespaced_config_map(self, name, namespace):
        key = (namespace, name)
        if key not in self.configmaps:
            raise client.exceptions.ApiException(status=404)
        return _FakeConfigMap(self.configmaps[key])

    def read_namespaced_secret(self, name, namespace):
        key = (namespace, name)
        if key not in self.secrets:
            raise client.exceptions.ApiException(status=404)
        return copy.deepcopy(self.secrets[key])

    def create_namespaced_secret(self, namespace, body):
        self.secrets[(namespace, body["metadata"]["name"])] = copy.deepcopy(body)
        self.actions.append(("create-secret", namespace, body["metadata"]["name"]))

    def delete_namespaced_secret(self, name, namespace):
        self.secrets.pop((namespace, name), None)
        self.actions.append(("delete-secret", namespace, name))

    def patch_namespaced_secret(self, name, namespace, body):
        current = self.secrets[(namespace, name)]
        for field, value in copy.deepcopy(body).items():
            if isinstance(value, dict):
                current.setdefault(field, {}).update(value)
            else:
                current[field] = value
        self.actions.append(("patch-secret", namespace, name))


class _FakeAppsApi:
    def __init__(self, *, parent_deployments=None, parent_statefulsets=None, deployments=None):
        self.parent_deployments = parent_deployments or {}
        self.parent_statefulsets = parent_statefulsets or {}
        self.deployments = deployments or {}
        self.actions = []

    def read_namespaced_deployment(self, name, namespace):
        key = (namespace, name)
        if key in self.parent_deployments:
            return copy.deepcopy(self.parent_deployments[key])
        if key not in self.deployments:
            raise client.exceptions.ApiException(status=404)
        return copy.deepcopy(self.deployments[key])

    def read_namespaced_stateful_set(self, name, namespace):
        key = (namespace, name)
        if key not in self.parent_statefulsets:
            raise client.exceptions.ApiException(status=404)
        return copy.deepcopy(self.parent_statefulsets[key])

    def create_namespaced_deployment(self, namespace, body):
        self.deployments[(namespace, body["metadata"]["name"])] = copy.deepcopy(body)
        self.actions.append(("create", namespace, body["metadata"]["name"]))

    def patch_namespaced_deployment(self, name, namespace, body):
        self.deployments[(namespace, name)] = copy.deepcopy(body)
        self.actions.append(("patch", namespace, name))

    def delete_namespaced_deployment(self, name, namespace):
        self.deployments.pop((namespace, name), None)
        self.actions.append(("delete", namespace, name))

    def list_namespaced_deployment(self, namespace, label_selector=None):
        key_filter, _, value_filter = (label_selector or "").partition("=")
        items = []
        for (ns, name), body in self.deployments.items():
            if ns != namespace:
                continue
            metadata = body.get("metadata", {}) or {}
            if label_selector:
                labels = metadata.get("labels", {}) or {}
                if labels.get(key_filter) != value_filter:
                    continue
            owner_references = [
                types.SimpleNamespace(uid=owner.get("uid")) for owner in metadata.get("ownerReferences", []) or []
            ]
            template_labels = body.get("spec", {}).get("template", {}).get("metadata", {}).get("labels")
            items.append(
                types.SimpleNamespace(
                    metadata=types.SimpleNamespace(name=name, owner_references=owner_references),
                    spec=types.SimpleNamespace(
                        template=types.SimpleNamespace(metadata=types.SimpleNamespace(labels=template_labels))
                    ),
                )
            )
        return types.SimpleNamespace(items=items)


class _FakeBatchApi:
    def __init__(self, *, parent_jobs=None):
        self.parent_jobs = parent_jobs or {}

    def read_namespaced_job(self, name, namespace):
        key = (namespace, name)
        if key not in self.parent_jobs:
            raise client.exceptions.ApiException(status=404)
        return copy.deepcopy(self.parent_jobs[key])


def _decode_patch(response):
    return json.loads(base64.b64decode(response["response"]["patch"]).decode("utf-8"))


def _base_workload(kind="Deployment"):
    if kind == "Pod":
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": "client",
                "namespace": "default",
                "uid": "pod-uid",
                "annotations": {"xavierconfig": "remoteablecm: client-cm\n"},
            },
            "spec": {
                "serviceAccountName": "existing-sa",
                "containers": [
                    {
                        "name": "app",
                        "image": "repo/app:1",
                        "command": ["sleep", "3600"],
                    }
                ],
            },
        }
    return {
        "apiVersion": "apps/v1" if kind != "Job" else "batch/v1",
        "kind": kind,
        "metadata": {
            "name": "client",
            "namespace": "default",
            "uid": "workload-uid",
            "annotations": {"xavierconfig": "remoteablecm: client-cm\n"},
        },
        "spec": {
            "template": {
                "metadata": {},
                "spec": {
                    "serviceAccountName": "existing-sa",
                    "containers": [
                        {
                            "name": "app",
                            "image": "repo/app:1",
                            "command": ["sleep", "3600"],
                        }
                    ],
                },
            }
        },
    }


def test_mutation_adds_configmap_volume_env_and_template_labels():
    mod = _load_mutate_module()
    deploy = _base_workload()
    obj = copy.deepcopy(deploy)

    mutated = mod.DoMutate(obj, strict=True)

    assert mutated is True
    spec = obj["spec"]["template"]["spec"]
    container = spec["containers"][0]
    assert any(volume.get("configMap", {}).get("name") == "client-cm" for volume in spec["volumes"])
    assert any(mount.get("name") == "xavierconfig" for mount in container["volumeMounts"])
    assert mod.get_env_var(container, "REMOTER_CONFIG") == "/xavierconfig/remote.yaml"
    assert mod.get_env_var(container, "SERVERLABEL") == "apprmt=client-remote-server"
    assert obj["spec"]["template"]["metadata"]["labels"]["xavier"] == "true"
    assert obj["spec"]["template"]["metadata"]["labels"]["xavier-parent-name"] == "client"
    assert spec["serviceAccountName"] == "existing-sa"


def test_remoteable_container_filter_only_mutates_listed_containers():
    mod = _load_mutate_module()
    deploy = _base_workload()
    deploy["metadata"]["annotations"]["xavierconfig"] = "remoteablecm: client-cm\nremoteableconts:\n  - sidecar\n"
    deploy["spec"]["template"]["spec"]["containers"] = [
        {"name": "app", "image": "repo/app:1"},
        {"name": "sidecar", "image": "repo/sidecar:1"},
    ]

    obj = copy.deepcopy(deploy)
    assert mod.DoMutate(obj, strict=True) is True

    app = next(container for container in obj["spec"]["template"]["spec"]["containers"] if container["name"] == "app")
    sidecar = next(
        container for container in obj["spec"]["template"]["spec"]["containers"] if container["name"] == "sidecar"
    )
    assert app.get("volumeMounts") is None
    assert any(mount.get("name") == "xavierconfig" for mount in sidecar["volumeMounts"])


def test_parent_pod_only_gets_perclient_label_on_xavier_container():
    mod = _load_mutate_module()
    pod = {
        "kind": "Pod",
        "metadata": {
            "name": "client-pod",
            "namespace": "default",
            "labels": {
                "xavier-parent-name": "parent-deployment",
                "xavier-parent-kind": "Deployment",
            },
        },
        "spec": {
            "containers": [
                {"name": "xavier", "env": [{"name": "XAVIER_CONTAINER", "value": "true"}]},
                {"name": "plain"},
            ]
        },
    }

    assert mod.DoMutate(pod) is True
    assert mod.get_env_var(pod["spec"]["containers"][0], "PERCLIENTSERVERLABEL") == "apprmt=client-pod-remote-server"
    assert pod["spec"]["containers"][1].get("env") is None
    assert pod["spec"].get("volumes") is None


def test_generated_parent_pod_defers_perclient_label_to_runtime():
    mod = _load_mutate_module()
    pod = {
        "kind": "Pod",
        "metadata": {
            "generateName": "client-job-",
            "namespace": "default",
            "labels": {
                "xavier-parent-name": "parent-job",
                "xavier-parent-kind": "Job",
            },
        },
        "spec": {
            "containers": [
                {"name": "xavier", "env": [{"name": "XAVIER_CONTAINER", "value": "true"}]},
            ]
        },
    }

    assert mod.DoMutate(pod) is True
    assert mod.get_env_var(pod["spec"]["containers"][0], "PERCLIENTSERVERLABEL") == "unknown"


def test_admission_review_returns_patch_for_opted_workload():
    mod = _load_mutate_module()
    controller = mod.XavierAdmissionController()
    review = {
        "apiVersion": "admission.k8s.io/v1",
        "kind": "AdmissionReview",
        "request": {
            "uid": "1234",
            "operation": "CREATE",
            "object": _base_workload(),
        },
    }

    status_code, response = controller.handle_admission_review(review)

    assert status_code == 200
    assert response["response"]["allowed"] is True
    assert response["response"]["patchType"] == "JSONPatch"
    patch = _decode_patch(response)
    assert any(operation["path"].endswith("/volumes") for operation in patch)
    assert any(
        "xavier-parent-name" in operation["path"] or "xavier-parent-name" in (operation.get("value") or {})
        for operation in patch
    )


def test_admission_review_injects_encryption_secret_by_default():
    mod = _load_mutate_module()
    core_api = _FakeCoreApi({("default", "client-cm"): {"remote.yaml": "serverstages:\n  - name: gpu\n"}})
    controller = mod.XavierAdmissionController(core_api=core_api)
    review = {
        "apiVersion": "admission.k8s.io/v1",
        "kind": "AdmissionReview",
        "request": {
            "uid": "encrypted",
            "operation": "CREATE",
            "object": _base_workload(),
        },
    }

    status_code, response = controller.handle_admission_review(review)

    assert status_code == 200
    assert response["response"]["allowed"] is True
    patch_json = json.dumps(_decode_patch(response))
    assert "client-deployment-remoter-key" in patch_json
    assert "REMOTER_KEY_FILE" in patch_json
    assert mod.REMOTER_KEY_PATH in patch_json


def test_admission_review_allows_explicit_encryption_opt_out():
    mod = _load_mutate_module()
    core_api = _FakeCoreApi(
        {("default", "client-cm"): {"remote.yaml": "encryption: false\nserverstages:\n  - name: gpu\n"}}
    )
    controller = mod.XavierAdmissionController(core_api=core_api)
    review = {
        "apiVersion": "admission.k8s.io/v1",
        "kind": "AdmissionReview",
        "request": {
            "uid": "plaintext",
            "operation": "CREATE",
            "object": _base_workload(),
        },
    }

    status_code, response = controller.handle_admission_review(review)

    assert status_code == 200
    assert response["response"]["allowed"] is True
    patch_json = json.dumps(_decode_patch(response))
    assert "client-deployment-remoter-key" not in patch_json
    assert "REMOTER_KEY_FILE" not in patch_json


def test_admission_review_passes_through_non_opted_workload():
    mod = _load_mutate_module()
    controller = mod.XavierAdmissionController()
    review = {
        "apiVersion": "admission.k8s.io/v1",
        "kind": "AdmissionReview",
        "request": {
            "uid": "1234",
            "operation": "CREATE",
            "object": {
                "kind": "Deployment",
                "metadata": {"name": "plain", "namespace": "default"},
                "spec": {"template": {"metadata": {}, "spec": {"containers": [{"name": "app"}]}}},
            },
        },
    }

    status_code, response = controller.handle_admission_review(review)

    assert status_code == 200
    assert response["response"]["allowed"] is True
    assert "patch" not in response["response"]


def test_admission_review_denies_malformed_xavierconfig():
    mod = _load_mutate_module()
    controller = mod.XavierAdmissionController()
    review = {
        "apiVersion": "admission.k8s.io/v1",
        "kind": "AdmissionReview",
        "request": {
            "uid": "1234",
            "operation": "CREATE",
            "object": {
                "kind": "Deployment",
                "metadata": {
                    "name": "broken",
                    "namespace": "default",
                    "annotations": {"xavierconfig": "remoteablecm: [unterminated"},
                },
                "spec": {"template": {"metadata": {}, "spec": {"containers": [{"name": "app"}]}}},
            },
        },
    }

    status_code, response = controller.handle_admission_review(review)

    assert status_code == 200
    assert response["response"]["allowed"] is False
    assert "valid YAML" in response["response"]["status"]["message"]


def test_http_server_exposes_health_and_mutate_routes():
    mod = _load_mutate_module()
    controller = mod.XavierAdmissionController()
    server = mod.AdmissionHTTPServer(("127.0.0.1", 0), controller, ssl_context=None)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request("GET", "/healthz?verbose=true")
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read()) == {"status": "ok"}

        connection.request("GET", "/readyz")
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read()) == {"status": "ok"}

        review = {
            "apiVersion": "admission.k8s.io/v1",
            "kind": "AdmissionReview",
            "request": {"uid": "server-test", "operation": "CREATE", "object": _base_workload()},
        }
        payload = json.dumps(review)
        connection.request("POST", "/mutate?timeout=10s", body=payload, headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        body = json.loads(response.read())
        assert response.status == 200
        assert body["response"]["allowed"] is True
        assert body["response"]["patchType"] == "JSONPatch"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_http_readyz_reflects_reconciliation_status():
    mod = _load_mutate_module()
    readiness = {"ready": False}
    controller = mod.XavierAdmissionController(
        readiness_check=lambda: (readiness["ready"], "workers unavailable"),
    )
    server = mod.AdmissionHTTPServer(("127.0.0.1", 0), controller, ssl_context=None)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read()) == {"status": "ok"}

        connection.request("GET", "/readyz")
        response = connection.getresponse()
        assert response.status == 503
        assert json.loads(response.read()) == {"status": "not ready", "reason": "workers unavailable"}

        readiness["ready"] = True
        connection.request("GET", "/readyz")
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read()) == {"status": "ok"}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_controller_readiness_fails_closed_when_check_raises():
    mod = _load_mutate_module()
    controller = mod.XavierAdmissionController(
        readiness_check=lambda: (_ for _ in ()).throw(RuntimeError("broken")),
    )

    assert controller.readiness_status() == (False, "readiness check failed")


def _reconcile_controller(list_pods: Callable[[], Any]) -> types.SimpleNamespace:
    def empty_list() -> types.SimpleNamespace:
        return types.SimpleNamespace(items=[])

    def reconcile_object(_obj: dict[str, Any]) -> None:
        return None

    return types.SimpleNamespace(
        core_api=types.SimpleNamespace(list_pod_for_all_namespaces=list_pods),
        apps_api=types.SimpleNamespace(
            list_deployment_for_all_namespaces=empty_list,
            list_stateful_set_for_all_namespaces=empty_list,
        ),
        batch_api=types.SimpleNamespace(list_job_for_all_namespaces=empty_list),
        reconcile_object=reconcile_object,
    )


def test_reconcile_runtime_retries_initial_sync_before_starting_workers(monkeypatch):
    mod = _load_mutate_module()
    attempts = 0

    def list_pods():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise client.exceptions.ApiException(status=503)
        return types.SimpleNamespace(items=[])

    runtime = mod.ReconcileRuntime(
        _reconcile_controller(list_pods),
        initial_sync_retry_delays=(0.0,),
    )
    monkeypatch.setattr(runtime, "_watch_kind", lambda _kind, _list_fn: runtime.stop_event.wait())

    runtime.start()
    try:
        assert attempts == 2
        assert runtime.initial_sync_complete.is_set()
        assert runtime.readiness_status() == (True, "ready")
        assert set(runtime.threads) == {"Pod", "Deployment", "Job", "StatefulSet"}
    finally:
        runtime.stop()
        for thread in runtime.threads.values():
            thread.join(timeout=5)


def test_reconcile_runtime_remains_unready_during_initial_sync_failures():
    mod = _load_mutate_module()
    retried = threading.Event()
    attempts = 0

    def list_pods():
        nonlocal attempts
        attempts += 1
        if attempts >= 2:
            retried.set()
        raise client.exceptions.ApiException(status=503)

    runtime = mod.ReconcileRuntime(
        _reconcile_controller(list_pods),
        initial_sync_retry_delays=(0.01,),
    )
    thread = threading.Thread(target=runtime.start, daemon=True)
    thread.start()
    try:
        assert retried.wait(timeout=2)
        assert runtime.readiness_status() == (False, "initial reconciliation is pending")
        assert runtime.threads == {}
    finally:
        runtime.stop()
        thread.join(timeout=5)


def test_readyz_remains_unready_until_existing_object_reconciliation_succeeds(monkeypatch):
    mod = _load_mutate_module()
    first_failure = threading.Event()
    allow_success = threading.Event()
    attempts = 0
    controller = _reconcile_controller(
        lambda: types.SimpleNamespace(items=[{"kind": "Pod", "metadata": {"name": "client", "namespace": "default"}}])
    )

    def reconcile_object(_obj: dict[str, Any]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            first_failure.set()
            raise client.exceptions.ApiException(status=503)
        assert allow_success.wait(timeout=2)

    controller.reconcile_object = reconcile_object
    runtime = mod.ReconcileRuntime(controller, initial_sync_retry_delays=(0.0,))
    monkeypatch.setattr(runtime, "_watch_kind", lambda _kind, _list_fn: runtime.stop_event.wait())
    admission_controller = mod.XavierAdmissionController(readiness_check=runtime.readiness_status)
    server = mod.AdmissionHTTPServer(("127.0.0.1", 0), admission_controller, ssl_context=None)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    runtime_thread = threading.Thread(target=runtime.start, daemon=True)
    server_thread.start()
    runtime_thread.start()
    try:
        assert first_failure.wait(timeout=2)
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request("GET", "/readyz")
        response = connection.getresponse()
        assert response.status == 503
        assert json.loads(response.read()) == {
            "status": "not ready",
            "reason": "initial reconciliation is pending",
        }

        allow_success.set()
        assert runtime.initial_sync_complete.wait(timeout=2)
        for _ in range(100):
            ready, _ = runtime.readiness_status()
            if ready:
                break
            threading.Event().wait(0.01)
        assert ready
        connection.request("GET", "/readyz")
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read()) == {"status": "ok"}
        assert attempts == 2
    finally:
        allow_success.set()
        runtime.stop()
        server.shutdown()
        server.server_close()
        runtime_thread.join(timeout=5)
        server_thread.join(timeout=5)
        for worker in runtime.threads.values():
            worker.join(timeout=5)


def test_reconcile_runtime_readiness_detects_dead_worker():
    mod = _load_mutate_module()

    class Worker:
        def __init__(self, alive):
            self.alive = alive

        def is_alive(self):
            return self.alive

    runtime = mod.ReconcileRuntime(_reconcile_controller(lambda: types.SimpleNamespace(items=[])))
    runtime.initial_sync_complete.set()
    runtime.threads = {
        "Pod": Worker(True),
        "Deployment": Worker(False),
        "Job": Worker(True),
        "StatefulSet": Worker(True),
    }
    runtime.worker_available = {kind: True for kind in runtime.threads}

    assert runtime.readiness_status() == (
        False,
        "reconciliation workers unavailable: Deployment",
    )


def test_reconcile_runtime_backs_off_after_watch_failure(monkeypatch):
    mod = _load_mutate_module()
    waits = []

    class FailingWatch:
        def stream(self, _list_fn, timeout_seconds, resource_version):
            assert timeout_seconds == 30
            # the watch must start from the watch cache, not a quorum-read version
            assert resource_version == "0"
            raise RuntimeError("watch failed")

    class StopAfterWait:
        def is_set(self):
            return False

        def wait(self, delay):
            waits.append(delay)
            return True

    runtime = mod.ReconcileRuntime(
        _reconcile_controller(lambda: types.SimpleNamespace(items=[])),
        watch_retry_delays=(0.25, 0.5),
    )
    runtime.stop_event = StopAfterWait()
    runtime.worker_available["Pod"] = True
    monkeypatch.setattr(mod.watch, "Watch", FailingWatch)

    runtime._watch_kind("Pod", lambda: None)

    assert waits == [0.25]
    assert runtime.worker_available["Pod"] is False


def test_a_watch_restart_resumes_from_the_last_version_and_restarts_from_the_cache_after_an_error(monkeypatch):
    """Starting from "0" replays every object as ADDED: only the first watch and one after an error do."""
    mod = _load_mutate_module()
    versions = []
    plan = iter(["ok:41", "ok:57", "fail", "ok:60", "stop"])

    class ScriptedWatch:
        def __init__(self):
            self.resource_version = None

        def stream(self, _list_fn, timeout_seconds, resource_version):
            versions.append(resource_version)
            self.resource_version = resource_version
            step = next(plan)
            if step == "fail":
                raise RuntimeError("410 Gone")
            if step == "stop":
                runtime.stop_event.set()
                return
            self.resource_version = step.split(":")[1]  # events advance it
            yield from ()

    runtime = mod.ReconcileRuntime(
        _reconcile_controller(lambda: types.SimpleNamespace(items=[])), watch_retry_delays=(0.0,)
    )
    monkeypatch.setattr(mod.watch, "Watch", ScriptedWatch)

    runtime._watch_kind("Pod", lambda: None)

    assert versions == ["0", "41", "57", "0", "60"]


def test_validate_xavier_config_rejects_privileged_root_settings():
    mod = _load_mutate_module()

    with pytest.raises(mod.XavierConfigError, match="privileged=true"):
        mod.validate_xavier_config(
            {"remoteablecm": "cm", "securityContext": {"privileged": True}},
            source="annotation",
            require_remoteablecm=True,
        )

    with pytest.raises(mod.XavierConfigError, match="runAsUser=0"):
        mod.validate_xavier_config(
            {"remoteablecm": "cm", "securityContext": {"runAsUser": 0}},
            source="annotation",
            require_remoteablecm=True,
        )


def test_validate_xavier_config_rejects_escalation_capabilities_and_unconfined_seccomp():
    mod = _load_mutate_module()

    with pytest.raises(mod.XavierConfigError, match="allowPrivilegeEscalation=true"):
        mod.validate_xavier_config(
            {"remoteablecm": "cm", "securityContext": {"allowPrivilegeEscalation": True}},
            source="annotation",
            require_remoteablecm=True,
        )

    with pytest.raises(mod.XavierConfigError, match=r"capabilities\.add"):
        mod.validate_xavier_config(
            {"remoteablecm": "cm", "securityContext": {"capabilities": {"add": ["SYS_ADMIN"]}}},
            source="annotation",
            require_remoteablecm=True,
        )

    with pytest.raises(mod.XavierConfigError, match=r"seccompProfile\.type=Unconfined"):
        mod.validate_xavier_config(
            {"remoteablecm": "cm", "securityContext": {"seccompProfile": {"type": "Unconfined"}}},
            source="annotation",
            require_remoteablecm=True,
        )

    # a benign securityContext is still accepted
    normalized = mod.validate_xavier_config(
        {
            "remoteablecm": "cm",
            "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
        },
        source="annotation",
        require_remoteablecm=True,
    )
    assert normalized["securityContext"]["capabilities"]["drop"] == ["ALL"]


def test_validate_xavier_config_accepts_only_top_level_encryption():
    mod = _load_mutate_module()

    defaulted = mod.validate_xavier_config(
        {"remoteablecm": "cm", "serverstages": [{"name": "gpu"}]},
        source="annotation",
        require_remoteablecm=True,
    )
    normalized = mod.validate_xavier_config(
        {"remoteablecm": "cm", "encryption": "false", "serverstages": [{"name": "gpu"}]},
        source="annotation",
        require_remoteablecm=True,
    )

    assert defaulted["encryption"] is True
    assert normalized["encryption"] is False
    with pytest.raises(mod.XavierConfigError, match="top-level setting"):
        mod.validate_xavier_config(
            {"remoteablecm": "cm", "serverstages": [{"name": "gpu", "encryption": True}]},
            source="annotation",
            require_remoteablecm=True,
        )


@pytest.mark.parametrize("section", ["serverstages", "remoteclasses", "remotefuncs"])
def test_validate_xavier_config_accepts_each_non_empty_execution_section(section: str):
    mod = _load_mutate_module()

    normalized = mod.validate_xavier_config(
        {"remoteablecm": "cm", section: [{"name": "gpu"}]},
        source="annotation",
        require_remoteablecm=True,
        require_execution_section=True,
    )

    assert normalized[section] == [{"name": "gpu"}]


@pytest.mark.parametrize(
    "config",
    [
        {"remoteablecm": "cm"},
        {"remoteablecm": "cm", "serverstages": []},
        {"remoteablecm": "cm", "remoteclasses": [], "remotefuncs": []},
    ],
)
def test_validate_xavier_config_rejects_missing_or_empty_execution_sections(config: dict[str, object]):
    mod = _load_mutate_module()

    with pytest.raises(mod.XavierConfigError, match="non-empty serverstages, remoteclasses, or remotefuncs"):
        mod.validate_xavier_config(
            config,
            source="annotation",
            require_remoteablecm=True,
            require_execution_section=True,
        )


def test_build_desired_server_deployments_merges_supported_schema_fields():
    mod = _load_mutate_module()
    pod = _base_workload(kind="Pod")
    pod["metadata"]["labels"] = {"xavier": "true"}
    pod["spec"]["containers"][0].update(
        {
            "env": [
                {"name": "XAVIER_CONTAINER", "value": "true"},
                {"name": "REMOTERPORT", "value": "30001"},
                {"name": "KEEP_ME", "value": "from-client"},
                {"name": "FROM_FIELD", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
            ],
            "volumeMounts": [
                {"name": "xavierconfig", "mountPath": "/xavierconfig", "readOnly": True},
                {"name": "host-socket", "mountPath": "/socket"},
            ],
        }
    )
    pod["spec"]["volumes"] = [
        {"name": "xavierconfig", "configMap": {"name": "client-cm"}},
        {"name": "host-socket", "hostPath": {"path": "/var/run/docker.sock"}},
    ]
    pod["metadata"]["annotations"]["xavierconfig"] = (
        "remoteablecm: client-cm\nenv:\n  - name: ANNOTATION_ENV\n    value: annotation\n"
    )
    core_api = _FakeCoreApi(
        {
            ("default", "client-cm"): {
                "remote.yaml": (
                    "serverimage: registry/default:1\n"
                    "serverreplicas: 2\n"
                    "encryption: false\n"
                    "remoteableenv:\n"
                    "  - KEEP_ME\n"
                    "  - FROM_FIELD\n"
                    "nodeSelector:\n"
                    "  accelerator: gpu\n"
                    "securityContext:\n"
                    "  runAsNonRoot: true\n"
                    "  runAsUser: 1000\n"
                    "env:\n"
                    "  - name: GLOBAL_ENV\n"
                    "    value: global\n"
                    "resources:\n"
                    "  limits:\n"
                    '    nvidia.com/gpu: "1"\n'
                    "serverstages:\n"
                    '  - name: ""\n'
                    "  - name: perclient\n"
                    "    perclient: true\n"
                    "    serverimage: registry/perclient:2\n"
                    "    serverreplicas: 3\n"
                    "    nodeSelector:\n"
                    "      tier: edge\n"
                    "    securityContext:\n"
                    "      runAsNonRoot: true\n"
                    "      runAsUser: 1001\n"
                    "    env:\n"
                    "      - name: STAGE_ENV\n"
                    "        value: stage\n"
                    "    resources:\n"
                    "      requests:\n"
                    '        cpu: "500m"\n'
                    "  - name: skip\n"
                    "    noserverdeployment: true\n"
                )
            }
        }
    )
    apps_api = _FakeAppsApi()
    batch_api = _FakeBatchApi()

    desired = mod.build_desired_server_deployments(pod, core_api=core_api, apps_api=apps_api, batch_api=batch_api)

    default_deployment = desired["client-remote-server"]
    stage_deployment = desired["client-remote-server-perclient"]
    assert desired["client-remote-server-skip"] is None
    assert default_deployment["spec"]["replicas"] == 2
    assert default_deployment["spec"]["template"]["spec"]["serviceAccountName"] == "existing-sa"
    assert default_deployment["spec"]["template"]["spec"]["nodeSelector"] == {"accelerator": "gpu"}
    assert default_deployment["spec"]["template"]["spec"]["containers"][0]["securityContext"]["runAsUser"] == 1000
    assert (
        default_deployment["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["nvidia.com/gpu"] == "1"
    )
    env_names = {env["name"] for env in default_deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert {"KEEP_ME", "ANNOTATION_ENV", "GLOBAL_ENV", "SERVER", "DEPLOYMENT_NAME", "REMOTER_CONFIG"} <= env_names
    assert any(
        env["name"] == "FROM_FIELD" and "valueFrom" in env
        for env in default_deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    )
    assert all("hostPath" not in volume for volume in default_deployment["spec"]["template"]["spec"].get("volumes", []))
    copied_volume_names = {
        volume["name"] for volume in default_deployment["spec"]["template"]["spec"].get("volumes", [])
    }
    copied_mount_names = {
        mount["name"]
        for mount in default_deployment["spec"]["template"]["spec"]["containers"][0].get("volumeMounts", [])
    }
    assert copied_mount_names == {"xavierconfig"}
    assert copied_mount_names <= copied_volume_names
    assert stage_deployment["spec"]["replicas"] == 3
    assert stage_deployment["spec"]["template"]["spec"]["nodeSelector"] == {"tier": "edge"}
    assert stage_deployment["spec"]["template"]["spec"]["containers"][0]["image"] == "registry/perclient:2"
    assert stage_deployment["spec"]["template"]["spec"]["containers"][0]["securityContext"]["runAsUser"] == 1001
    assert stage_deployment["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"]["cpu"] == "500m"


@pytest.mark.parametrize(
    "labels,env",
    [
        pytest.param({}, [{"name": "REMOTERPORT", "value": "30001"}], id="missing-label"),
        pytest.param({"xavier": "true"}, [], id="missing-remoterport-env"),
        pytest.param({}, [], id="missing-both"),
    ],
)
def test_build_desired_server_deployments_requires_all_opt_in_signals(labels, env):
    mod = _load_mutate_module()
    pod = _base_workload(kind="Pod")
    pod["metadata"]["labels"] = labels
    pod["spec"]["containers"][0]["env"] = env
    core_api = _FakeCoreApi({("default", "client-cm"): {"remote.yaml": 'serverstages:\n  - name: ""\n'}})
    apps_api = _FakeAppsApi()
    batch_api = _FakeBatchApi()

    desired = mod.build_desired_server_deployments(pod, core_api=core_api, apps_api=apps_api, batch_api=batch_api)

    assert desired == {}


def test_build_desired_server_deployments_uses_parent_config_for_perclient_pods():
    mod = _load_mutate_module()
    pod = {
        "kind": "Pod",
        "metadata": {
            "name": "client-pod",
            "namespace": "default",
            "uid": "pod-uid",
            "labels": {
                "xavier-parent-name": "owner",
                "xavier-parent-kind": "Deployment",
            },
        },
        "spec": {
            "containers": [
                {
                    "name": "app",
                    "image": "repo/app:1",
                    "env": [
                        {"name": "XAVIER_CONTAINER", "value": "true"},
                        {"name": "PERCLIENTSERVERLABEL", "value": "apprmt=client-pod-remote-server"},
                    ],
                    "volumeMounts": [{"name": "xavierconfig", "mountPath": "/xavierconfig"}],
                }
            ],
            "volumes": [{"name": "xavierconfig", "configMap": {"name": "client-cm"}}],
        },
    }
    parent = _base_workload()
    parent["metadata"]["name"] = "owner"
    parent["metadata"]["annotations"]["xavierconfig"] = "remoteablecm: client-cm\n"
    parent["spec"]["template"]["spec"]["containers"][0]["env"] = [{"name": "XAVIER_CONTAINER", "value": "true"}]
    core_api = _FakeCoreApi(
        {
            ("default", "client-cm"): {
                "remote.yaml": "encryption: false\nserverstages:\n  - name: perclient\n    perclient: true\n"
            }
        }
    )
    apps_api = _FakeAppsApi(parent_deployments={("default", "owner"): parent})
    batch_api = _FakeBatchApi()

    desired = mod.build_desired_server_deployments(pod, core_api=core_api, apps_api=apps_api, batch_api=batch_api)

    deployment = desired["client-pod-remote-server-perclient"]
    env_dict = {
        env["name"]: env.get("value")
        for env in deployment["spec"]["template"]["spec"]["containers"][0]["env"]
        if "value" in env
    }
    assert env_dict["PERCLIENTSERVERLABEL"] == "apprmt=client-pod-remote-server"


def test_reconcile_named_server_deployment_creates_patches_and_deletes():
    mod = _load_mutate_module()
    apps_api = _FakeAppsApi()
    desired = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "client-remote-server", "namespace": "default"},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": "client-remote-server"}},
            "template": {
                "metadata": {"labels": {"app": "client-remote-server"}},
                "spec": {"containers": [{"name": "remote-server", "image": "repo/server:1"}]},
            },
        },
    }

    assert (
        mod.reconcile_named_server_deployment(
            apps_api, namespace="default", deployment_name="client-remote-server", desired_spec=desired
        )
        == "created"
    )
    assert (
        mod.reconcile_named_server_deployment(
            apps_api, namespace="default", deployment_name="client-remote-server", desired_spec=desired
        )
        == "unchanged"
    )
    patched = copy.deepcopy(desired)
    patched["spec"]["replicas"] = 2
    assert (
        mod.reconcile_named_server_deployment(
            apps_api, namespace="default", deployment_name="client-remote-server", desired_spec=patched
        )
        == "patched"
    )
    assert (
        mod.reconcile_named_server_deployment(
            apps_api, namespace="default", deployment_name="client-remote-server", desired_spec=None
        )
        == "deleted"
    )
    assert apps_api.actions == [
        ("create", "default", "client-remote-server"),
        ("patch", "default", "client-remote-server"),
        ("delete", "default", "client-remote-server"),
    ]


def test_reconcile_named_server_deployment_ignores_kubernetes_defaulted_fields():
    mod = _load_mutate_module()
    desired = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "client-remote-server", "namespace": "default"},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": "client-remote-server"}},
            "template": {
                "metadata": {"labels": {"app": "client-remote-server"}},
                "spec": {"containers": [{"name": "remote-server", "image": "repo/server:1"}]},
            },
        },
    }
    # what the API server actually stores: our desired fields plus values it
    # defaults on our behalf (strategy, revisionHistoryLimit, restartPolicy, ...)
    stored = copy.deepcopy(desired)
    stored["spec"]["revisionHistoryLimit"] = 10
    stored["spec"]["progressDeadlineSeconds"] = 600
    stored["spec"]["strategy"] = {
        "type": "RollingUpdate",
        "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"},
    }
    stored["spec"]["template"]["spec"]["restartPolicy"] = "Always"
    stored["spec"]["template"]["spec"]["dnsPolicy"] = "ClusterFirst"
    stored["spec"]["template"]["spec"]["containers"][0]["terminationMessagePolicy"] = "File"
    apps_api = _FakeAppsApi(deployments={("default", "client-remote-server"): stored})

    outcome = mod.reconcile_named_server_deployment(
        apps_api, namespace="default", deployment_name="client-remote-server", desired_spec=desired
    )

    assert outcome == "unchanged"
    assert apps_api.actions == []


def test_reconcile_object_creates_stable_encryption_secret_and_mounts_it():
    mod = _load_mutate_module()
    deploy = _base_workload()
    deploy["metadata"]["labels"] = {"xavier": "true"}
    mod.DoMutate(
        deploy,
        strict=True,
        resolved_config={"remoteablecm": "client-cm"},
    )
    deploy["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "REMOTERPORT", "value": "30001"})
    core_api = _FakeCoreApi({("default", "client-cm"): {"remote.yaml": 'serverstages:\n  - name: ""\n'}})
    apps_api = _FakeAppsApi()
    batch_api = _FakeBatchApi()

    first = mod.reconcile_object(deploy, core_api=core_api, apps_api=apps_api, batch_api=batch_api)
    secret = core_api.secrets[("default", "client-deployment-remoter-key")]
    first_key = base64.b64decode(secret["data"]["key"])
    server = apps_api.deployments[("default", "client-remote-server")]
    server_spec = server["spec"]["template"]["spec"]
    server_container = server_spec["containers"][0]

    assert first["client-deployment-remoter-key"] == "created"
    assert len(first_key) == 32
    assert secret["metadata"]["ownerReferences"] == [
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "name": "client",
            "uid": "workload-uid",
            "blockOwnerDeletion": True,
        }
    ]
    key_volume = next(volume for volume in server_spec["volumes"] if "secret" in volume)
    assert key_volume["secret"]["secretName"] == "client-deployment-remoter-key"
    key_mount = next(
        mount for mount in server_container["volumeMounts"] if mount["name"] == mod.REMOTER_KEY_VOLUME_NAME
    )
    assert key_mount["mountPath"] == mod.REMOTER_KEY_MOUNT_PATH
    assert mod.get_env_var(server_container, "REMOTER_KEY_FILE") == mod.REMOTER_KEY_PATH

    second = mod.reconcile_object(deploy, core_api=core_api, apps_api=apps_api, batch_api=batch_api)

    assert second["client-deployment-remoter-key"] == "unchanged"
    assert base64.b64decode(core_api.secrets[("default", "client-deployment-remoter-key")]["data"]["key"]) == first_key


def test_reconcile_object_deletes_managed_secret_when_encryption_is_disabled():
    mod = _load_mutate_module()
    deploy = _base_workload()
    deploy["metadata"]["labels"] = {"xavier": "true"}
    deploy["spec"]["template"]["spec"]["containers"][0]["env"] = [
        {"name": "XAVIER_CONTAINER", "value": "true"},
        {"name": "REMOTERPORT", "value": "30001"},
    ]
    secret = mod._create_encryption_secret_spec("client-deployment-remoter-key", "default", deploy)
    core_api = _FakeCoreApi(
        {("default", "client-cm"): {"remote.yaml": 'encryption: false\nserverstages:\n  - name: ""\n'}},
        {("default", "client-deployment-remoter-key"): secret},
    )

    outcomes = mod.reconcile_object(
        deploy,
        core_api=core_api,
        apps_api=_FakeAppsApi(),
        batch_api=_FakeBatchApi(),
    )

    assert outcomes["client-deployment-remoter-key"] == "deleted"
    assert ("default", "client-deployment-remoter-key") not in core_api.secrets


def test_reconcile_object_rejects_managed_encryption_secret_owned_by_another_workload():
    mod = _load_mutate_module()
    deploy = _base_workload()
    deploy["metadata"]["labels"] = {"xavier": "true"}
    mod.DoMutate(
        deploy,
        strict=True,
        resolved_config={"remoteablecm": "client-cm"},
    )
    deploy["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "REMOTERPORT", "value": "30001"})
    secret = mod._create_encryption_secret_spec("client-deployment-remoter-key", "default", deploy)
    secret["metadata"]["ownerReferences"][0]["uid"] = "stale-workload-uid"
    core_api = _FakeCoreApi(
        {("default", "client-cm"): {"remote.yaml": 'serverstages:\n  - name: ""\n'}},
        {("default", "client-deployment-remoter-key"): secret},
    )

    with pytest.raises(mod.XavierConfigError, match="is not owned by Deployment 'client'"):
        mod.reconcile_object(
            deploy,
            core_api=core_api,
            apps_api=_FakeAppsApi(),
            batch_api=_FakeBatchApi(),
        )

    assert core_api.actions == []


def test_reconcile_object_does_not_delete_managed_encryption_secret_owned_by_another_workload():
    mod = _load_mutate_module()
    deploy = _base_workload()
    deploy["metadata"]["labels"] = {"xavier": "true"}
    deploy["spec"]["template"]["spec"]["containers"][0]["env"] = [
        {"name": "XAVIER_CONTAINER", "value": "true"},
        {"name": "REMOTERPORT", "value": "30001"},
    ]
    secret = mod._create_encryption_secret_spec("client-deployment-remoter-key", "default", deploy)
    secret["metadata"]["ownerReferences"][0]["name"] = "other-client"
    core_api = _FakeCoreApi(
        {("default", "client-cm"): {"remote.yaml": 'encryption: false\nserverstages:\n  - name: ""\n'}},
        {("default", "client-deployment-remoter-key"): secret},
    )

    with pytest.raises(mod.XavierConfigError, match="is not owned by Deployment 'client'"):
        mod.reconcile_object(
            deploy,
            core_api=core_api,
            apps_api=_FakeAppsApi(),
            batch_api=_FakeBatchApi(),
        )

    assert ("default", "client-deployment-remoter-key") in core_api.secrets
    assert core_api.actions == []


def test_reconcile_object_rejects_pre_created_unmanaged_encryption_secret():
    mod = _load_mutate_module()
    deploy = _base_workload()
    deploy["metadata"]["labels"] = {"xavier": "true"}
    mod.DoMutate(
        deploy,
        strict=True,
        resolved_config={"remoteablecm": "client-cm"},
    )
    deploy["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "REMOTERPORT", "value": "30001"})
    secret = mod._create_encryption_secret_spec("client-deployment-remoter-key", "default", deploy)
    secret["metadata"]["labels"] = {}
    core_api = _FakeCoreApi(
        {("default", "client-cm"): {"remote.yaml": 'serverstages:\n  - name: ""\n'}},
        {("default", "client-deployment-remoter-key"): secret},
    )

    with pytest.raises(mod.XavierConfigError, match="is not managed by the GPU offload controller"):
        mod.reconcile_object(
            deploy,
            core_api=core_api,
            apps_api=_FakeAppsApi(),
            batch_api=_FakeBatchApi(),
        )

    assert core_api.actions == []


def test_reconcile_object_deletes_server_deployment_for_removed_stage():
    mod = _load_mutate_module()
    deploy = _base_workload()
    deploy["metadata"]["labels"] = {"xavier": "true"}
    deploy["spec"]["template"]["spec"]["containers"][0]["env"] = [
        {"name": "XAVIER_CONTAINER", "value": "true"},
        {"name": "REMOTERPORT", "value": "30001"},
    ]
    # a server Deployment left over from a stage that no longer exists in serverstages,
    # owned by this same parent (matching what create_server_deployment_spec sets)
    stale_name = "client-remote-server-stale"
    apps_api = _FakeAppsApi(
        deployments={
            ("default", stale_name): {
                "metadata": {
                    "name": stale_name,
                    "namespace": "default",
                    "labels": {"xavierdeployment": "true"},
                    "ownerReferences": [{"uid": "workload-uid"}],
                },
                "spec": {},
            }
        }
    )
    core_api = _FakeCoreApi(
        {("default", "client-cm"): {"remote.yaml": 'encryption: false\nserverstages:\n  - name: ""\n'}}
    )
    batch_api = _FakeBatchApi()

    outcomes = mod.reconcile_object(deploy, core_api=core_api, apps_api=apps_api, batch_api=batch_api)

    assert outcomes["client-remote-server"] == "created"
    assert outcomes[stale_name] == "deleted"
    assert ("default", stale_name) not in apps_api.deployments


def test_reconcile_object_does_not_delete_unowned_deployment_with_same_name_prefix():
    mod = _load_mutate_module()
    # an unrelated, non-opted-in Pod that happens to share a name with a
    # Deployment which legitimately owns "client-remote-server"
    pod = {
        "kind": "Pod",
        "metadata": {"name": "client", "namespace": "default", "uid": "unrelated-pod-uid"},
        "spec": {"containers": [{"name": "app", "image": "repo/app:1"}]},
    }
    active_name = "client-remote-server"
    apps_api = _FakeAppsApi(
        deployments={
            ("default", active_name): {
                "metadata": {
                    "name": active_name,
                    "namespace": "default",
                    "labels": {"xavierdeployment": "true"},
                    "ownerReferences": [{"uid": "some-other-deployments-uid"}],
                },
                "spec": {},
            }
        }
    )
    core_api = _FakeCoreApi()
    batch_api = _FakeBatchApi()

    outcomes = mod.reconcile_object(pod, core_api=core_api, apps_api=apps_api, batch_api=batch_api)

    assert outcomes == {}
    assert ("default", active_name) in apps_api.deployments


def test_create_server_deployment_spec_excludes_secret_bearing_volumes():
    mod = _load_mutate_module()
    pod = _base_workload(kind="Pod")
    pod["metadata"]["labels"] = {"xavier": "true"}
    pod["spec"]["containers"][0].update(
        {
            "env": [{"name": "XAVIER_CONTAINER", "value": "true"}, {"name": "REMOTERPORT", "value": "30001"}],
            "volumeMounts": [
                {"name": "creds", "mountPath": "/creds"},
                {"name": "proj-creds", "mountPath": "/proj-creds"},
                {"name": "config", "mountPath": "/config"},
            ],
        }
    )
    pod["spec"]["volumes"] = [
        {"name": "creds", "secret": {"secretName": "db-password"}},
        {
            "name": "proj-creds",
            "projected": {"sources": [{"secret": {"name": "db-password"}}, {"downwardAPI": {"items": []}}]},
        },
        {"name": "config", "configMap": {"name": "app-config"}},
    ]
    core_api = _FakeCoreApi(
        {("default", "client-cm"): {"remote.yaml": 'encryption: false\nserverstages:\n  - name: ""\n'}}
    )
    apps_api = _FakeAppsApi()
    batch_api = _FakeBatchApi()

    desired = mod.build_desired_server_deployments(pod, core_api=core_api, apps_api=apps_api, batch_api=batch_api)

    server_spec = desired["client-remote-server"]["spec"]["template"]["spec"]
    volume_names = {volume["name"] for volume in server_spec.get("volumes", [])}
    mount_names = {mount["name"] for mount in server_spec["containers"][0].get("volumeMounts", [])}
    assert volume_names == {"config"}
    assert mount_names == {"config"}


def test_create_server_deployment_spec_only_forwards_allow_listed_env():
    mod = _load_mutate_module()
    pod = _base_workload(kind="Pod")
    pod["metadata"]["labels"] = {"xavier": "true"}
    pod["spec"]["containers"][0]["env"] = [
        {"name": "XAVIER_CONTAINER", "value": "true"},
        {"name": "REMOTERPORT", "value": "30001"},
        {"name": "API_TOKEN", "value": "super-secret"},
        {"name": "SAFE_VALUE", "value": "ok-to-forward"},
        {"name": "FROM_SECRET", "valueFrom": {"secretKeyRef": {"name": "db", "key": "password"}}},
    ]
    core_api = _FakeCoreApi(
        {
            ("default", "client-cm"): {
                "remote.yaml": "\n".join(
                    ["encryption: false", "serverstages:", '  - name: ""', "remoteableenv:", "  - SAFE_VALUE", ""]
                )
            }
        }
    )
    apps_api = _FakeAppsApi()
    batch_api = _FakeBatchApi()

    desired = mod.build_desired_server_deployments(pod, core_api=core_api, apps_api=apps_api, batch_api=batch_api)

    env_names = {
        env["name"] for env in desired["client-remote-server"]["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert "SAFE_VALUE" in env_names
    assert "API_TOKEN" not in env_names
    assert "FROM_SECRET" not in env_names


def test_deployment_name_truncates_and_hashes_when_too_long():
    mod = _load_mutate_module()
    metadata = {"name": "a" * 80}

    name = mod._deployment_name(metadata, "stage-one")

    assert len(name) <= 63
    # deterministic: same inputs produce the same bounded name
    assert name == mod._deployment_name(metadata, "stage-one")
    # a different stage for the same long base name produces a different result
    assert name != mod._deployment_name(metadata, "stage-two")


def test_server_selector_truncates_and_hashes_when_too_long():
    mod = _load_mutate_module()
    metadata = {"name": "pi05-validation-plaintext-lerobot-rollout-999rv"}

    selector = mod._server_selector_value(metadata, "gpu")

    assert len(selector) <= 63
    assert selector == mod._server_selector_value(metadata, "gpu")
    assert selector != mod._server_selector_value(metadata, "other")


def test_forbidden_mutations_are_not_applied():
    mod = _load_mutate_module()
    pod = _base_workload(kind="Pod")
    pod["spec"]["containers"][0]["securityContext"] = {"runAsUser": 1000}
    obj = copy.deepcopy(pod)

    assert mod.DoMutate(obj, strict=True) is True
    assert obj["spec"]["containers"][0]["command"] == ["sleep", "3600"]
    assert obj["spec"].get("serviceAccountName") == "existing-sa"
    assert all("hostPath" not in volume for volume in obj["spec"].get("volumes", []))
    assert obj["spec"]["containers"][0]["securityContext"]["runAsUser"] == 1000


def test_server_pod_template_is_independent_of_client_volume_order():
    """A restart re-renders every server; the template must hash identically each time."""
    mod = _load_mutate_module()
    core_api = _FakeCoreApi(
        {("default", "client-cm"): {"remote.yaml": "encryption: false\nserverstages:\n  - name: gpu\n"}}
    )
    templates = []
    for volumes in (
        [
            {"name": "xavierconfig", "configMap": {"name": "client-cm"}},
            {"name": "policy", "persistentVolumeClaim": {"claimName": "model", "readOnly": True}},
        ],
        [
            {"name": "policy", "persistentVolumeClaim": {"claimName": "model", "readOnly": True}},
            {"name": "xavierconfig", "configMap": {"name": "client-cm"}},
        ],
    ):
        pod = _base_workload(kind="Pod")
        pod["metadata"]["labels"] = {"xavier": "true"}
        pod["spec"]["containers"][0]["env"] = [
            {"name": "XAVIER_CONTAINER", "value": "true"},
            {"name": "REMOTERPORT", "value": "30001"},
        ]
        pod["spec"]["containers"][0]["volumeMounts"] = [
            {"name": volume["name"], "mountPath": f"/{volume['name']}", "readOnly": True} for volume in volumes
        ]
        pod["spec"]["volumes"] = list(volumes)
        desired = mod.build_desired_server_deployments(
            pod, core_api=core_api, apps_api=_FakeAppsApi(), batch_api=_FakeBatchApi()
        )
        templates.append(desired["client-remote-server-gpu"]["spec"]["template"])

    assert templates[0] == templates[1]
    names = [volume["name"] for volume in templates[0]["spec"]["volumes"]]
    assert names == sorted(names)


# ---------------------------------------------------------------- mutual TLS


def _tls_workload():
    deploy = _base_workload()
    deploy["metadata"]["labels"] = {"xavier": "true"}
    deploy["metadata"]["annotations"] = {"xavierconfig": "remoteablecm: client-cm\ntls: true\n"}
    return deploy


def _load_cert(secret, name):
    from cryptography import x509

    return x509.load_pem_x509_certificate(base64.b64decode(secret["data"][name]))


def test_validate_xavier_config_tls_is_top_level_and_turns_the_message_layer_off():
    mod = _load_mutate_module()
    with_tls = mod.validate_xavier_config(
        {"remoteablecm": "cm", "tls": "true", "serverstages": [{"name": "gpu"}]},
        source="annotation",
        require_remoteablecm=True,
    )
    both = mod.validate_xavier_config(
        {"remoteablecm": "cm", "tls": True, "encryption": True, "serverstages": [{"name": "gpu"}]},
        source="annotation",
        require_remoteablecm=True,
    )
    without = mod.validate_xavier_config(
        {"remoteablecm": "cm", "serverstages": [{"name": "gpu"}]}, source="annotation", require_remoteablecm=True
    )

    assert with_tls["tls"] is True and with_tls["encryption"] is False
    assert both["tls"] is True and both["encryption"] is True
    assert without["tls"] is False and without["encryption"] is True
    with pytest.raises(mod.XavierConfigError, match="top-level setting"):
        mod.validate_xavier_config(
            {"remoteablecm": "cm", "serverstages": [{"name": "gpu", "tls": True}]},
            source="annotation",
            require_remoteablecm=True,
        )


def test_do_mutate_mounts_the_tls_secret_and_skips_the_key_secret():
    mod = _load_mutate_module()
    deploy = _tls_workload()
    changed = mod.DoMutate(deploy, strict=True, resolved_config={"remoteablecm": "client-cm", "tls": True})
    pod_spec = deploy["spec"]["template"]["spec"]
    container = pod_spec["containers"][0]

    assert changed is True
    tls_volume = next(volume for volume in pod_spec["volumes"] if volume["name"] == mod.REMOTER_TLS_VOLUME_NAME)
    assert tls_volume["secret"]["secretName"] == "client-deployment-remoter-tls"
    assert not any(volume["name"] == mod.REMOTER_KEY_VOLUME_NAME for volume in pod_spec["volumes"])
    mount = next(mount for mount in container["volumeMounts"] if mount["name"] == mod.REMOTER_TLS_VOLUME_NAME)
    assert mount["mountPath"] == mod.REMOTER_TLS_MOUNT_PATH and mount["readOnly"] is True
    for name, value in mod.REMOTER_TLS_ENV.items():
        assert mod.get_env_var(container, name) == value
    assert mod.get_env_var(container, "REMOTER_KEY_FILE") is None
    assert mod.has_tls_secret_mount(pod_spec, container, "client-deployment-remoter-tls") is True


def test_reconcile_object_issues_a_workload_certificate_from_the_controller_ca(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    deploy = _tls_workload()
    mod.DoMutate(deploy, strict=True, resolved_config={"remoteablecm": "client-cm", "tls": True})
    deploy["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "REMOTERPORT", "value": "30001"})
    core_api = _FakeCoreApi({("default", "client-cm"): {"remote.yaml": 'tls: true\nserverstages:\n  - name: ""\n'}})
    apps_api = _FakeAppsApi()
    batch_api = _FakeBatchApi()

    first = mod.reconcile_object(deploy, core_api=core_api, apps_api=apps_api, batch_api=batch_api)

    assert first["client-deployment-remoter-tls"] == "created"
    assert "client-deployment-remoter-key" not in first  # tls replaces the message-layer key
    ca_secret = core_api.secrets[("xavier-platform", mod.DEFAULT_TLS_CA_SECRET_NAME)]
    assert ca_secret["metadata"]["labels"] == {mod.XAVIER_TLS_CA_SECRET_LABEL: "true"}
    workload_secret = core_api.secrets[("default", "client-deployment-remoter-tls")]
    assert workload_secret["type"] == "kubernetes.io/tls"
    assert workload_secret["metadata"]["ownerReferences"][0]["name"] == "client"
    assert set(workload_secret["data"]) == {"ca.crt", "tls.crt", "tls.key"}

    ca_cert = _load_cert(ca_secret, "ca.crt")
    leaf = _load_cert(workload_secret, "tls.crt")
    assert leaf.issuer == ca_cert.subject
    from cryptography.hazmat.primitives.asymmetric import ec

    ca_cert.public_key().verify(leaf.signature, leaf.tbs_certificate_bytes, ec.ECDSA(leaf.signature_hash_algorithm))
    assert workload_secret["data"]["ca.crt"] == ca_secret["data"]["ca.crt"]

    server = apps_api.deployments[("default", "client-remote-server")]
    server_spec = server["spec"]["template"]["spec"]
    server_container = server_spec["containers"][0]
    assert any(volume["name"] == mod.REMOTER_TLS_VOLUME_NAME for volume in server_spec["volumes"])
    assert not any(volume["name"] == mod.REMOTER_KEY_VOLUME_NAME for volume in server_spec["volumes"])
    for name, value in mod.REMOTER_TLS_ENV.items():
        assert mod.get_env_var(server_container, name) == value
    assert mod.get_env_var(server_container, "REMOTER_KEY_FILE") is None

    second = mod.reconcile_object(deploy, core_api=core_api, apps_api=apps_api, batch_api=batch_api)
    assert second["client-deployment-remoter-tls"] == "unchanged"
    assert core_api.secrets[("default", "client-deployment-remoter-tls")]["data"] == workload_secret["data"]


def test_two_workloads_share_one_ca(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    core_api = _FakeCoreApi({("default", "client-cm"): {"remote.yaml": 'tls: true\nserverstages:\n  - name: ""\n'}})
    issuers = []
    for name in ("robot-a", "robot-b"):
        deploy = _tls_workload()
        deploy["metadata"]["name"] = name
        mod.DoMutate(deploy, strict=True, resolved_config={"remoteablecm": "client-cm", "tls": True})
        deploy["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "REMOTERPORT", "value": "30001"})
        mod.reconcile_object(deploy, core_api=core_api, apps_api=_FakeAppsApi(), batch_api=_FakeBatchApi())
        issuers.append(_load_cert(core_api.secrets[("default", f"{name}-deployment-remoter-tls")], "tls.crt").issuer)
    assert issuers[0] == issuers[1]
    assert (
        sum(
            1
            for action in core_api.actions
            if action == ("create-secret", "xavier-platform", mod.DEFAULT_TLS_CA_SECRET_NAME)
        )
        == 1
    )


def test_reconcile_object_rejects_tls_secret_owned_by_another_workload(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    deploy = _tls_workload()
    mod.DoMutate(deploy, strict=True, resolved_config={"remoteablecm": "client-cm", "tls": True})
    deploy["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "REMOTERPORT", "value": "30001"})
    stranger = copy.deepcopy(deploy)
    stranger["metadata"]["uid"] = "someone-else"
    core_api = _FakeCoreApi({("default", "client-cm"): {"remote.yaml": 'tls: true\nserverstages:\n  - name: ""\n'}})
    mod.reconcile_object(stranger, core_api=core_api, apps_api=_FakeAppsApi(), batch_api=_FakeBatchApi())
    with pytest.raises(mod.XavierConfigError, match="not owned by"):
        mod.reconcile_object(deploy, core_api=core_api, apps_api=_FakeAppsApi(), batch_api=_FakeBatchApi())


def test_reconcile_object_rejects_tls_mismatch_with_the_admitted_client(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    deploy = _tls_workload()
    mod.DoMutate(deploy, strict=True, resolved_config={"remoteablecm": "client-cm", "tls": False})  # admitted plain
    deploy["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "REMOTERPORT", "value": "30001"})
    core_api = _FakeCoreApi({("default", "client-cm"): {"remote.yaml": 'tls: true\nserverstages:\n  - name: ""\n'}})
    with pytest.raises(mod.XavierConfigError, match="tls setting does not match"):
        mod.reconcile_object(deploy, core_api=core_api, apps_api=_FakeAppsApi(), batch_api=_FakeBatchApi())


def test_network_policy_admits_configured_external_cidrs(monkeypatch):
    mod = _load_mutate_module()
    deploy = _base_workload()
    deploy["metadata"]["labels"] = {"xavier": "true"}
    deploy["metadata"]["annotations"] = {
        "xavierconfig": "remoteablecm: client-cm\nnetworkPolicyAllowedCidrs: [192.0.2.10/32, 198.51.100.0/24]\n"
    }
    mod.DoMutate(deploy, strict=True, resolved_config={"remoteablecm": "client-cm"})
    deploy["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "REMOTERPORT", "value": "30001"})
    core_api = _FakeCoreApi(
        {
            ("default", "client-cm"): {
                "remote.yaml": (
                    'networkPolicyAllowedCidrs:\n  - 192.0.2.10/32\n  - 198.51.100.0/24\nserverstages:\n  - name: ""\n'
                )
            }
        }
    )
    apps_api = _FakeAppsApi()
    mod.reconcile_object(deploy, core_api=core_api, apps_api=apps_api, batch_api=_FakeBatchApi())
    server = apps_api.deployments[("default", "client-remote-server")]
    assert server["metadata"]["annotations"][mod.XAVIER_NETWORK_POLICY_CIDRS_ANNOTATION] == (
        "192.0.2.10/32,198.51.100.0/24"
    )
    policy = mod.create_server_network_policy_spec(server)
    assert policy["spec"]["ingress"][0]["from"] == [
        {"podSelector": {}},
        {"ipBlock": {"cidr": "192.0.2.10/32"}},
        {"ipBlock": {"cidr": "198.51.100.0/24"}},
    ]


def test_network_policy_cidrs_are_validated_and_top_level():
    mod = _load_mutate_module()
    normalized = mod.validate_xavier_config(
        {"remoteablecm": "cm", "networkPolicyAllowedCidrs": ["10.0.0.7"], "serverstages": [{"name": "gpu"}]},
        source="annotation",
        require_remoteablecm=True,
    )
    assert normalized["networkPolicyAllowedCidrs"] == ["10.0.0.7/32"]
    with pytest.raises(mod.XavierConfigError, match="not a valid CIDR"):
        mod.validate_xavier_config(
            {"remoteablecm": "cm", "networkPolicyAllowedCidrs": ["robots"], "serverstages": [{"name": "gpu"}]},
            source="annotation",
            require_remoteablecm=True,
        )
    with pytest.raises(mod.XavierConfigError, match="top-level setting"):
        mod.validate_xavier_config(
            {"remoteablecm": "cm", "serverstages": [{"name": "gpu", "networkPolicyAllowedCidrs": ["10.0.0.0/8"]}]},
            source="annotation",
            require_remoteablecm=True,
        )


# ---------------------------------------------------------------- shared servers


class _SharingCoreApi(_FakeCoreApi):
    """Core API fake that also stores the ConfigMaps and ServiceAccounts a shareable server owns."""

    def __init__(self, configmaps=None, secrets=None):
        super().__init__(configmaps, secrets)
        self.owned_configmaps = {}
        self.service_accounts = {}

    def read_namespaced_config_map(self, name, namespace):
        if (namespace, name) in self.owned_configmaps:
            return copy.deepcopy(self.owned_configmaps[(namespace, name)])
        return super().read_namespaced_config_map(name, namespace)

    def create_namespaced_config_map(self, namespace, body):
        self.owned_configmaps[(namespace, body["metadata"]["name"])] = copy.deepcopy(body)

    def patch_namespaced_config_map(self, name, namespace, body):
        self.owned_configmaps[(namespace, name)] = copy.deepcopy(body)

    def read_namespaced_service_account(self, name, namespace):
        if (namespace, name) not in self.service_accounts:
            raise client.exceptions.ApiException(status=404)
        return copy.deepcopy(self.service_accounts[(namespace, name)])

    def create_namespaced_service_account(self, namespace, body):
        self.service_accounts[(namespace, body["metadata"]["name"])] = copy.deepcopy(body)

    def patch_namespaced_service_account(self, name, namespace, body):
        self.service_accounts[(namespace, name)] = copy.deepcopy(body)


class _FakeRbacApi:
    def __init__(self):
        self.objects = {}

    def _read(self, kind, name, namespace):
        if (kind, namespace, name) not in self.objects:
            raise client.exceptions.ApiException(status=404)
        return copy.deepcopy(self.objects[(kind, namespace, name)])

    def read_namespaced_role(self, name, namespace):
        return self._read("Role", name, namespace)

    def read_namespaced_role_binding(self, name, namespace):
        return self._read("RoleBinding", name, namespace)

    def create_namespaced_role(self, namespace, body):
        self.objects[("Role", namespace, body["metadata"]["name"])] = copy.deepcopy(body)

    def create_namespaced_role_binding(self, namespace, body):
        self.objects[("RoleBinding", namespace, body["metadata"]["name"])] = copy.deepcopy(body)

    def patch_namespaced_role(self, name, namespace, body):
        self.objects[("Role", namespace, name)] = copy.deepcopy(body)

    def patch_namespaced_role_binding(self, name, namespace, body):
        self.objects[("RoleBinding", namespace, name)] = copy.deepcopy(body)


def _shared_workload(name, uid, cm):
    deploy = _base_workload()
    deploy["metadata"].update({"name": name, "uid": uid, "labels": {"xavier": "true"}})
    deploy["metadata"]["annotations"] = {"xavierconfig": f"remoteablecm: {cm}\ntls: true\n"}
    return deploy


def _admit(mod, deploy, cm_text):
    config = mod.validate_xavier_config(
        {"remoteablecm": "x", **__import__("yaml").safe_load(cm_text)}, source="t", require_remoteablecm=True
    )
    mod.DoMutate(deploy, strict=True, resolved_config=config)
    deploy["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "REMOTERPORT", "value": "30001"})
    return deploy


OWNER_CM = "tls: true\nserverstages:\n  - name: gpu\n    shareable: true\n"
JOINER_CM = "tls: true\nserverstages:\n  - name: gpu\n    sharedworkload: robot-a\n"


def test_shared_stage_validation():
    mod = _load_mutate_module()
    joiner = mod.validate_xavier_config(
        {"remoteablecm": "cm", "tls": True, "serverstages": [{"name": "gpu", "sharedworkload": "robot-a"}]},
        source="t",
        require_remoteablecm=True,
    )
    assert joiner["serverstages"][0]["noserverdeployment"] is True
    with pytest.raises(mod.XavierConfigError, match="cannot both join"):
        mod.validate_xavier_config(
            {"remoteablecm": "cm", "serverstages": [{"name": "gpu", "sharedworkload": "a", "shareable": True}]},
            source="t",
            require_remoteablecm=True,
        )


def test_joining_client_is_pointed_at_the_shared_server():
    mod = _load_mutate_module()
    joiner = _admit(mod, _shared_workload("robot-b", "uid-b", "b-cm"), JOINER_CM)
    container = joiner["spec"]["template"]["spec"]["containers"][0]
    assert mod.get_env_var(container, "SERVERLABEL") == mod.getserverlabel("robot-a")


def test_shareable_server_owns_its_config_identity_and_account(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    core_api = _SharingCoreApi({("default", "a-cm"): {"remote.yaml": OWNER_CM}})
    apps_api, rbac_api = _FakeAppsApi(), _FakeRbacApi()
    owner = _admit(mod, _shared_workload("robot-a", "uid-a", "a-cm"), OWNER_CM)

    mod.reconcile_object(owner, core_api=core_api, apps_api=apps_api, batch_api=_FakeBatchApi(), rbac_api=rbac_api)
    # the fake does not assign uids; the API server would
    server = apps_api.deployments[("default", "robot-a-remote-server-gpu")]
    server["metadata"]["uid"] = "server-uid"
    outcomes = mod.reconcile_object(
        owner, core_api=core_api, apps_api=apps_api, batch_api=_FakeBatchApi(), rbac_api=rbac_api
    )

    name = "robot-a-remote-server-gpu"
    own = mod.shared_server_resource_names(name)
    pod_spec = server["spec"]["template"]["spec"]
    assert server["metadata"]["labels"][mod.XAVIER_SHAREABLE_LABEL] == "true"
    assert pod_spec["serviceAccountName"] == own["serviceaccount"]
    volumes = {volume["name"]: volume for volume in pod_spec["volumes"]}
    assert volumes[mod.XAVIER_CONFIG_VOLUME_NAME]["configMap"]["name"] == own["configmap"]
    assert volumes[mod.REMOTER_TLS_VOLUME_NAME]["secret"]["secretName"] == own["tls"]
    server_owner = [{"apiVersion": "apps/v1", "kind": "Deployment", "name": name, "uid": "server-uid",
                     "blockOwnerDeletion": True}]  # fmt: skip
    cm = core_api.owned_configmaps[("default", own["configmap"])]
    assert cm["data"] == {"remote.yaml": OWNER_CM} and cm["metadata"]["ownerReferences"] == server_owner
    tls = core_api.secrets[("default", own["tls"])]
    assert tls["data"] == core_api.secrets[("default", mod.tls_secret_name(owner))]["data"]
    assert tls["metadata"]["ownerReferences"] == server_owner
    assert core_api.service_accounts[("default", own["serviceaccount"])]["metadata"]["ownerReferences"] == server_owner
    role = rbac_api.objects[("Role", "default", own["serviceaccount"])]
    assert role["rules"][0]["resources"] == ["pods"] and role["metadata"]["ownerReferences"] == server_owner
    assert outcomes[f"rolebinding/{own['serviceaccount']}"] == "created"


def test_shareable_server_requires_tls():
    mod = _load_mutate_module()
    deploy = _base_workload()
    deploy["metadata"]["labels"] = {"xavier": "true"}
    config = mod.validate_xavier_config(
        {"remoteablecm": "cm", "serverstages": [{"name": "gpu", "shareable": True}]},
        source="t",
        require_remoteablecm=True,
    )
    mod.DoMutate(deploy, strict=True, resolved_config=config)
    with pytest.raises(mod.XavierConfigError, match="needs tls"):
        mod.create_server_deployment_spec(deploy["metadata"], deploy["spec"]["template"]["spec"], config, "gpu", deploy)


class _MergingAppsApi(_FakeAppsApi):
    """Patches merge into metadata, as the API server's strategic merge does."""

    def patch_namespaced_deployment(self, name, namespace, body):
        current = self.deployments[(namespace, name)]
        if isinstance(body, list):  # JSON patch: the operations this controller sends
            for operation in body:
                field = operation["path"].rsplit("/", 1)[1]
                if operation["op"] == "test" and current["metadata"].get(field) != operation["value"]:
                    raise client.exceptions.ApiException(status=422)
                if operation["op"] == "replace":
                    current["metadata"][field] = copy.deepcopy(operation["value"])
        else:
            current.setdefault("metadata", {}).update(copy.deepcopy(body.get("metadata", {})))
        self.actions.append(("patch", namespace, name))


def test_join_adds_an_owner_once_and_waits_for_the_creator():
    mod = _load_mutate_module()
    apps_api = _MergingAppsApi()
    joiner = _shared_workload("robot-b", "uid-b", "b-cm")

    assert mod.join_shared_server(apps_api, namespace="default", deployment_name="s", client_obj=joiner) == "waiting"

    apps_api.deployments[("default", "s")] = {"metadata": {"name": "s", "labels": {}}}
    outcome = mod.join_shared_server(apps_api, namespace="default", deployment_name="s", client_obj=joiner)
    assert outcome == "not-shareable"
    assert "ownerReferences" not in apps_api.deployments[("default", "s")]["metadata"], (
        "a non-shareable server is left alone"
    )

    creator_ref = {"apiVersion": "apps/v1", "kind": "Deployment", "name": "robot-a", "uid": "uid-a"}
    apps_api.deployments[("default", "s")] = {
        "metadata": {"name": "s", "labels": {mod.XAVIER_SHAREABLE_LABEL: "true"}, "ownerReferences": [creator_ref]}
    }
    assert mod.join_shared_server(apps_api, namespace="default", deployment_name="s", client_obj=joiner) == "joined"
    owners = apps_api.deployments[("default", "s")]["metadata"]["ownerReferences"]
    assert [owner["uid"] for owner in owners] == ["uid-a", "uid-b"]
    patches = len(apps_api.actions)
    mod.join_shared_server(apps_api, namespace="default", deployment_name="s", client_obj=joiner)
    assert len(apps_api.actions) == patches, "already an owner: no patch"


def test_creator_reconcile_keeps_owners_other_clients_added():
    mod = _load_mutate_module()
    desired = {"metadata": {"name": "s", "labels": {"a": "1"}, "ownerReferences": [{"uid": "uid-a", "name": "a"}]},
               "spec": {"replicas": 1}}  # fmt: skip
    apps_api = _FakeAppsApi(deployments={("default", "s"): copy.deepcopy(desired)})
    apps_api.deployments[("default", "s")]["metadata"]["ownerReferences"].append({"uid": "uid-b", "name": "b"})

    outcome = mod.reconcile_named_server_deployment(
        apps_api, namespace="default", deployment_name="s", desired_spec=desired
    )
    assert outcome == "unchanged", "an extra owner is not drift"

    changed = copy.deepcopy(desired)
    changed["spec"]["replicas"] = 2
    assert (
        mod.reconcile_named_server_deployment(apps_api, namespace="default", deployment_name="s", desired_spec=changed)
        == "patched"
    )
    owners = apps_api.deployments[("default", "s")]["metadata"]["ownerReferences"]
    assert {owner["uid"] for owner in owners} == {"uid-a", "uid-b"}


ORCHESTRATED_CM = (
    "tls: true\nserverstages:\n  - name: gpu\n    placement: orchestrated\n"
    "    resources:\n      limits:\n        nvidia.com/gpu: 1\n"
    "    env:\n      - name: NVIDIA_VISIBLE_DEVICES\n        value: all\n      - name: KEEP\n        value: '1'\n"
)


def test_orchestrated_stage_gets_a_placement_front(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    deploy = _admit(mod, _shared_workload("robot-a", "uid-a", "a-cm"), ORCHESTRATED_CM)
    config = mod.validate_xavier_config(
        {"remoteablecm": "a-cm", **__import__("yaml").safe_load(ORCHESTRATED_CM)}, source="t", require_remoteablecm=True
    )

    front = mod.create_server_deployment_spec(
        deploy["metadata"], deploy["spec"]["template"]["spec"], config, "gpu", deploy
    )

    container = front["spec"]["template"]["spec"]["containers"][0]
    env = mod.env_vars_to_dict(container)
    assert front["spec"]["replicas"] == 1
    assert front["metadata"]["labels"][mod.XAVIER_PLACEMENT_FRONT_LABEL] == "true"
    assert "resources" not in container, "a front needs no GPU"
    assert "NVIDIA_VISIBLE_DEVICES" not in env and env["KEEP"] == "1"
    assert env["REMOTER_DISPATCH_HOOK"] == "remoter.placementfront:dispatch"
    assert env["XAVIER_ORCHESTRATOR_URL"] == "http://xavier-orchestrator.xavier-platform.svc:8080"
    assert env["XAVIER_PLACEMENT_WORKLOAD"] == "default/Deployment/robot-a"
    assert env["XAVIER_PLACEMENT_STAGE"] == "gpu"
    # the front proves to the orchestrator which pod it is
    volumes = {volume["name"]: volume for volume in front["spec"]["template"]["spec"]["volumes"]}
    token = volumes[mod.ORCHESTRATOR_TOKEN_VOLUME]["projected"]["sources"][0]["serviceAccountToken"]
    assert token == {"audience": "xavier-orchestrator", "expirationSeconds": 3600, "path": "token"}
    mounts = {mount["name"]: mount for mount in container["volumeMounts"]}
    assert mounts[mod.ORCHESTRATOR_TOKEN_VOLUME]["mountPath"] == "/var/run/secrets/xavier/orchestrator"
    assert env["XAVIER_ORCHESTRATOR_TOKEN_FILE"] == "/var/run/secrets/xavier/orchestrator/token"
    # clients reach it through the stage's routing label, as they would the server
    labels = front["spec"]["template"]["metadata"]["labels"]
    assert labels[mod.SERVER_SELECTOR_LABEL] == mod._server_selector_value(deploy["metadata"], "gpu")


def test_orchestrated_placement_validation():
    mod = _load_mutate_module()
    with pytest.raises(mod.XavierConfigError, match="placement must be"):
        mod.validate_xavier_config(
            {"remoteablecm": "cm", "serverstages": [{"name": "gpu", "placement": "anywhere"}]},
            source="t",
            require_remoteablecm=True,
        )
    with pytest.raises(mod.XavierConfigError, match="cannot combine placement"):
        mod.validate_xavier_config(
            {"remoteablecm": "cm", "serverstages": [{"name": "gpu", "placement": "orchestrated", "shareable": True}]},
            source="t",
            require_remoteablecm=True,
        )
    deploy = _base_workload()
    deploy["metadata"]["labels"] = {"xavier": "true"}
    config = mod.validate_xavier_config(
        {"remoteablecm": "cm", "serverstages": [{"name": "gpu", "placement": "orchestrated"}]},
        source="t",
        require_remoteablecm=True,
    )
    mod.DoMutate(deploy, strict=True, resolved_config=config)
    with pytest.raises(mod.XavierConfigError, match="needs tls"):
        mod.create_server_deployment_spec(deploy["metadata"], deploy["spec"]["template"]["spec"], config, "gpu", deploy)


SPREAD_OWNER_CM = (
    "tls: true\nserverstages:\n  - name: gpu\n    shareable: true\n"
    "    nodeSelector:\n      - {zone: a}\n      - {zone: b}\n"
)


def _reconcile_shared(mod, workload, core_api, apps_api, rbac_api):
    return mod.reconcile_object(
        workload, core_api=core_api, apps_api=apps_api, batch_api=_FakeBatchApi(), rbac_api=rbac_api
    )


def test_a_client_joins_every_node_of_a_fanned_out_shareable_server(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    core_api = _SharingCoreApi(
        {("default", "a-cm"): {"remote.yaml": SPREAD_OWNER_CM}, ("default", "b-cm"): {"remote.yaml": JOINER_CM}}
    )
    apps_api, rbac_api = _MergingAppsApi(), _FakeRbacApi()
    owner = _admit(mod, _shared_workload("robot-a", "uid-a", "a-cm"), SPREAD_OWNER_CM)
    _reconcile_shared(mod, owner, core_api, apps_api, rbac_api)
    servers = sorted(name for (_, name) in apps_api.deployments)
    assert len(servers) == 2 and all("-selector-" in name for name in servers)

    joiner = _admit(mod, _shared_workload("robot-b", "uid-b", "b-cm"), JOINER_CM)
    outcomes = _reconcile_shared(mod, joiner, core_api, apps_api, rbac_api)

    assert {outcomes[f"join/{name}"] for name in servers} == {"joined"}
    for name in servers:
        owners = apps_api.deployments[("default", name)]["metadata"]["ownerReferences"]
        assert [owner["uid"] for owner in owners] == ["uid-a", "uid-b"]


def test_a_joiner_waits_while_the_shared_server_does_not_exist_yet(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    core_api = _SharingCoreApi({("default", "b-cm"): {"remote.yaml": JOINER_CM}})
    joiner = _admit(mod, _shared_workload("robot-b", "uid-b", "b-cm"), JOINER_CM)
    outcomes = _reconcile_shared(mod, joiner, core_api, _MergingAppsApi(), _FakeRbacApi())
    assert outcomes["join/robot-a-remote-server-gpu"] == "waiting"


def test_a_server_being_deleted_is_not_joined():
    mod = _load_mutate_module()
    apps_api = _MergingAppsApi()
    apps_api.deployments[("default", "s")] = {
        "metadata": {"name": "s", "labels": {mod.XAVIER_SHAREABLE_LABEL: "true"},
                     "deletionTimestamp": "2026-11-30T00:00:00Z", "ownerReferences": [{"uid": "uid-a"}]}
    }  # fmt: skip
    joiner = _shared_workload("robot-b", "uid-b", "b-cm")
    assert mod.join_shared_server(apps_api, namespace="default", deployment_name="s", client_obj=joiner) == "deleting"
    owners = apps_api.deployments[("default", "s")]["metadata"]["ownerReferences"]
    assert [owner["uid"] for owner in owners] == ["uid-a"]


def test_dropping_a_stage_releases_a_shared_server_other_clients_still_use(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    core_api = _SharingCoreApi({("default", "a-cm"): {"remote.yaml": OWNER_CM}})
    apps_api, rbac_api = _MergingAppsApi(), _FakeRbacApi()
    owner = _admit(mod, _shared_workload("robot-a", "uid-a", "a-cm"), OWNER_CM)
    labels = {mod.XAVIER_DEPLOYMENT_LABEL: "true", mod.XAVIER_SHAREABLE_LABEL: "true"}
    # a stage robot-a no longer has: shared with robot-b, and robot-a's alone
    apps_api.deployments[("default", "robot-a-remote-server-old")] = {
        "metadata": {"name": "robot-a-remote-server-old", "labels": labels, "resourceVersion": "7",
                     "ownerReferences": [{"uid": "uid-a", "name": "robot-a"}, {"uid": "uid-b", "name": "robot-b"}]}
    }  # fmt: skip
    apps_api.deployments[("default", "robot-a-remote-server-mine")] = {
        "metadata": {"name": "robot-a-remote-server-mine", "labels": labels,
                     "ownerReferences": [{"uid": "uid-a", "name": "robot-a"}]}
    }  # fmt: skip

    outcomes = _reconcile_shared(mod, owner, core_api, apps_api, rbac_api)

    assert outcomes["robot-a-remote-server-old"] == "released"
    kept = apps_api.deployments[("default", "robot-a-remote-server-old")]["metadata"]["ownerReferences"]
    assert [owner["uid"] for owner in kept] == ["uid-b"]
    assert ("default", "robot-a-remote-server-mine") not in apps_api.deployments


def test_a_users_object_with_a_derived_name_is_neither_overwritten_nor_reused(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    core_api = _SharingCoreApi({("default", "a-cm"): {"remote.yaml": OWNER_CM}})
    apps_api, rbac_api = _FakeAppsApi(), _FakeRbacApi()
    owner = _admit(mod, _shared_workload("robot-a", "uid-a", "a-cm"), OWNER_CM)
    _reconcile_shared(mod, owner, core_api, apps_api, rbac_api)
    apps_api.deployments[("default", "robot-a-remote-server-gpu")]["metadata"]["uid"] = "server-uid"
    users = {"metadata": {"name": "robot-a-remote-server-gpu-config", "labels": {"team": "theirs"}},
             "data": {"keep": "me"}}  # fmt: skip
    core_api.owned_configmaps[("default", "robot-a-remote-server-gpu-config")] = copy.deepcopy(users)

    with pytest.raises(mod.XavierConfigError, match="already exists and was not created by the controller"):
        _reconcile_shared(mod, owner, core_api, apps_api, rbac_api)
    assert core_api.owned_configmaps[("default", "robot-a-remote-server-gpu-config")] == users


def _ca_and_leaf(mod):
    from cryptography import x509

    ca_cert_pem, ca_key_pem = mod.generate_ca()
    cert_pem, _ = mod.issue_workload_certificate(ca_cert_pem, ca_key_pem, "robot", "robots")
    return ca_cert_pem, ca_key_pem, x509.load_pem_x509_certificate(cert_pem), cert_pem


def test_certificates_carry_the_key_identifiers_strict_verifiers_need():
    from cryptography import x509

    mod = _load_mutate_module()
    ca_cert_pem, _, leaf, _ = _ca_and_leaf(mod)
    ca = x509.load_pem_x509_certificate(ca_cert_pem)
    ski = ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
    aki = leaf.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value
    assert aki.key_identifier == ski.digest
    leaf.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    assert leaf.extensions.get_extension_for_class(x509.KeyUsage).value.digital_signature


def _leaf(ca_cert_pem, ca_key_pem, *, age_days, lifetime_days, key_identifiers=True):
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    ca = x509.load_pem_x509_certificate(ca_cert_pem)
    ca_key = serialization.load_pem_private_key(ca_key_pem, password=None)
    key = ec.generate_private_key(ec.SECP256R1())
    start = dt.datetime.now(dt.UTC) - dt.timedelta(days=age_days)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "robot")]))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(start + dt.timedelta(days=lifetime_days))
    )
    if key_identifiers:
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key()), critical=False
        )
    return builder.sign(ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)


def test_when_a_workload_certificate_is_issued_again():
    mod = _load_mutate_module()
    ca_cert_pem, ca_key_pem, _, cert_pem = _ca_and_leaf(mod)
    assert mod.certificate_needs_reissue(cert_pem, ca_cert_pem, ca_cert_pem) is None
    near_end = _leaf(ca_cert_pem, ca_key_pem, age_days=340, lifetime_days=365)
    assert "expires" in mod.certificate_needs_reissue(near_end, ca_cert_pem, ca_cert_pem)
    short_but_fresh = _leaf(ca_cert_pem, ca_key_pem, age_days=1, lifetime_days=30)
    assert mod.certificate_needs_reissue(short_but_fresh, ca_cert_pem, ca_cert_pem) is None
    no_aki = _leaf(ca_cert_pem, ca_key_pem, age_days=1, lifetime_days=365, key_identifiers=False)
    assert "authority key identifier" in mod.certificate_needs_reissue(no_aki, ca_cert_pem, ca_cert_pem)
    other_ca_pem, _ = mod.generate_ca()
    assert "CA certificate changed" in mod.certificate_needs_reissue(cert_pem, other_ca_pem, ca_cert_pem)
    assert "not issued by the current CA" in mod.certificate_needs_reissue(cert_pem, other_ca_pem, other_ca_pem)
    # the runtime checks a peer's namespace: a certificate must name the one it is used in
    assert mod.certificate_needs_reissue(cert_pem, ca_cert_pem, ca_cert_pem, "robots") is None
    assert "namespace other" in mod.certificate_needs_reissue(cert_pem, ca_cert_pem, ca_cert_pem, "other")
    assert "namespace robots" in mod.certificate_needs_reissue(short_but_fresh, ca_cert_pem, ca_cert_pem, "robots")


def test_workload_certificates_name_their_namespace():
    from cryptography import x509

    mod = _load_mutate_module()
    _, _, leaf, _ = _ca_and_leaf(mod)
    names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert names.get_values_for_type(x509.DNSName) == ["robot"]
    assert names.get_values_for_type(x509.UniformResourceIdentifier) == [
        "spiffe://xavier.offload/ns/robots/workload/robot"
    ]


def test_the_ca_secret_namespace_is_configurable(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    monkeypatch.delenv(mod.TLS_CA_NAMESPACE_ENV, raising=False)
    assert mod.tls_ca_namespace() == "xavier-platform"
    monkeypatch.setenv(mod.TLS_CA_NAMESPACE_ENV, "xavier-ca")
    core_api = _FakeCoreApi()
    mod.ensure_offload_ca(core_api)
    assert ("xavier-ca", mod.DEFAULT_TLS_CA_SECRET_NAME) in core_api.secrets
    assert not any(namespace == "xavier-platform" for namespace, _ in core_api.secrets)


def test_reconcile_renews_a_certificate_near_its_end(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    deploy = _tls_workload()
    mod.DoMutate(deploy, strict=True, resolved_config={"remoteablecm": "client-cm", "tls": True})
    deploy["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "REMOTERPORT", "value": "30001"})
    core_api = _FakeCoreApi({("default", "client-cm"): {"remote.yaml": 'tls: true\nserverstages:\n  - name: ""\n'}})
    apps_api = _FakeAppsApi()
    mod.reconcile_object(deploy, core_api=core_api, apps_api=apps_api, batch_api=_FakeBatchApi())
    ca_secret = core_api.secrets[("xavier-platform", mod.DEFAULT_TLS_CA_SECRET_NAME)]
    ca_cert_pem = base64.b64decode(ca_secret["data"]["ca.crt"])
    ca_key_pem = base64.b64decode(ca_secret["data"]["tls.key"])
    secret = core_api.secrets[("default", "client-deployment-remoter-tls")]
    old = _leaf(ca_cert_pem, ca_key_pem, age_days=340, lifetime_days=365)
    secret["data"]["tls.crt"] = base64.b64encode(old).decode("ascii")

    outcomes = mod.reconcile_object(deploy, core_api=core_api, apps_api=apps_api, batch_api=_FakeBatchApi())

    assert outcomes["client-deployment-remoter-tls"] == "renewed"
    renewed = core_api.secrets[("default", "client-deployment-remoter-tls")]
    assert renewed["metadata"]["ownerReferences"][0]["name"] == "client"
    assert (
        mod.certificate_needs_reissue(
            base64.b64decode(renewed["data"]["tls.crt"]),
            ca_cert_pem,
            base64.b64decode(renewed["data"]["ca.crt"]),
            "default",
        )
        is None
    )


def test_reconcile_renews_a_certificate_that_names_no_namespace(monkeypatch):
    """Certificates from before the namespace check are replaced on the next reconcile."""
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    deploy = _tls_workload()
    mod.DoMutate(deploy, strict=True, resolved_config={"remoteablecm": "client-cm", "tls": True})
    deploy["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "REMOTERPORT", "value": "30001"})
    core_api = _FakeCoreApi({("default", "client-cm"): {"remote.yaml": 'tls: true\nserverstages:\n  - name: ""\n'}})
    apps_api = _FakeAppsApi()
    mod.reconcile_object(deploy, core_api=core_api, apps_api=apps_api, batch_api=_FakeBatchApi())
    ca_secret = core_api.secrets[("xavier-platform", mod.DEFAULT_TLS_CA_SECRET_NAME)]
    ca_cert_pem = base64.b64decode(ca_secret["data"]["ca.crt"])
    ca_key_pem = base64.b64decode(ca_secret["data"]["tls.key"])
    secret = core_api.secrets[("default", "client-deployment-remoter-tls")]
    assert (
        mod.reconcile_object(deploy, core_api=core_api, apps_api=apps_api, batch_api=_FakeBatchApi())[
            "client-deployment-remoter-tls"
        ]
        == "unchanged"
    )
    fresh_but_bare = _leaf(ca_cert_pem, ca_key_pem, age_days=1, lifetime_days=365)
    secret["data"]["tls.crt"] = base64.b64encode(fresh_but_bare).decode("ascii")

    outcomes = mod.reconcile_object(deploy, core_api=core_api, apps_api=apps_api, batch_api=_FakeBatchApi())

    assert outcomes["client-deployment-remoter-tls"] == "renewed"


def _legacy_ca_core_api(mod):
    """A fake API holding a CA without a subject key identifier, as earlier controllers made."""
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "xavier-offload-ca")])
    now = dt.datetime.now(dt.UTC)
    legacy = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now).not_valid_after(now + dt.timedelta(days=10))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)
    )  # fmt: skip
    key_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    secret_name = mod.DEFAULT_TLS_CA_SECRET_NAME
    core_api = _FakeCoreApi(
        secrets={
            ("xavier-platform", secret_name): {
                "metadata": {"name": secret_name},
                "data": {
                    "ca.crt": base64.b64encode(legacy).decode("ascii"),
                    "tls.key": base64.b64encode(key_pem).decode("ascii"),
                },
            }
        }
    )
    return core_api, legacy, key_pem, key, name


def _stored_ca(core_api, mod) -> bytes:
    return base64.b64decode(core_api.secrets[("xavier-platform", mod.DEFAULT_TLS_CA_SECRET_NAME)]["data"]["ca.crt"])


def test_a_ca_without_a_key_identifier_is_upgraded_and_keeps_its_certificates_valid(monkeypatch):
    from cryptography import x509

    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    core_api, legacy, key_pem, key, name = _legacy_ca_core_api(mod)
    old_leaf_pem, _ = mod.issue_workload_certificate(legacy, key_pem, "robot", "robots")

    cert_pem, _ = mod.ensure_offload_ca(core_api)

    upgraded = x509.load_pem_x509_certificate(cert_pem)
    upgraded.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    assert upgraded.subject == name and upgraded.public_key() == key.public_key()
    assert _stored_ca(core_api, mod) == cert_pem
    x509.load_pem_x509_certificate(old_leaf_pem).verify_directly_issued_by(upgraded)
    assert mod.ensure_offload_ca(core_api)[0] == cert_pem, "upgraded once"


def test_controller_startup_upgrades_an_existing_ca_before_any_workload(monkeypatch):
    from cryptography import x509

    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    core_api, _, _, key, name = _legacy_ca_core_api(mod)
    controller = _reconcile_controller(lambda: types.SimpleNamespace(items=[]))
    controller.core_api = core_api
    runtime = mod.ReconcileRuntime(controller)
    # stop right after the initial sync instead of watching
    monkeypatch.setattr(runtime, "reconcile_existing_objects", runtime.stop_event.set)

    runtime.start()

    # off-cluster identities can now be signed with an authority key identifier
    upgraded = x509.load_pem_x509_certificate(_stored_ca(core_api, mod))
    upgraded.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    assert upgraded.subject == name and upgraded.public_key() == key.public_key()
    assert mod.upgrade_existing_offload_ca(core_api) is False, "upgraded once"


def test_controller_startup_creates_no_ca(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    core_api = _FakeCoreApi()

    assert mod.upgrade_existing_offload_ca(core_api) is False
    assert core_api.secrets == {}


def test_a_ca_created_concurrently_by_another_replica_is_used(monkeypatch):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.CONTROLLER_NAMESPACE_ENV, "xavier-platform")
    theirs_cert, theirs_key = mod.generate_ca()

    class _RacingCoreApi(_FakeCoreApi):
        def create_namespaced_secret(self, namespace, body):
            # the other replica's Secret lands between our read and our create
            self.secrets[(namespace, body["metadata"]["name"])] = {
                "metadata": {"name": body["metadata"]["name"]},
                "data": {
                    "ca.crt": base64.b64encode(theirs_cert).decode(),
                    "tls.key": base64.b64encode(theirs_key).decode(),
                },
            }
            raise client.exceptions.ApiException(status=409)

    assert mod.ensure_offload_ca(_RacingCoreApi()) == (theirs_cert, theirs_key)


@pytest.mark.parametrize("days", ["0", "1", "soon", ""])
def test_an_invalid_certificate_lifetime_is_a_config_error(monkeypatch, days):
    mod = _load_mutate_module()
    monkeypatch.setenv(mod.TLS_CERT_DAYS_ENV, days)
    with pytest.raises(mod.XavierConfigError, match="XAVIER_TLS_CERT_DAYS"):
        mod.workload_certificate_days()
