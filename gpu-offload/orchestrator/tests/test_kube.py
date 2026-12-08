"""Servers the orchestrator builds from a client workload's orchestrated stage."""

from __future__ import annotations

import kube
import mutate
import yaml
from policy import TargetConfig

STAGE_CM = """
tls: true
serverstages:
  - name: gpu
    placement: orchestrated
    serverimage: lerobot-so101:groot
    env:
      - name: BATCHED_POLICY_MAX_SESSIONS
        value: "4"
      - name: BATCHED_POLICY_OVERFLOW_SERVERS
        value: zenoh://xavier/overflow-lab
"""


def _workload(name="robot-0"):
    workload = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": name,
            "namespace": "robots",
            "uid": f"uid-{name}",
            "labels": {"xavier": "true"},
            "annotations": {"xavierconfig": "remoteablecm: cm\ntls: true\n"},
        },
        "spec": {"template": {"metadata": {}, "spec": {"containers": [
            {"name": "fleet", "image": "so101-sim-fleet:leisaac", "env": []}]}}},
    }  # fmt: skip
    config = mutate.validate_xavier_config(
        {"remoteablecm": "cm", **yaml.safe_load(STAGE_CM)}, source="t", require_remoteablecm=True
    )
    mutate.DoMutate(workload, strict=True, resolved_config=config)
    workload["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "REMOTERPORT", "value": "30001"})
    return workload, config


def _pod(conditions, deleting=False):
    from types import SimpleNamespace as NS

    return NS(
        metadata=NS(deletion_timestamp="now" if deleting else None),
        status=NS(conditions=[NS(type=t, status=s, reason=r, message=m) for t, s, r, m in conditions]),
    )


def test_a_pod_no_node_can_take_is_unschedulable():
    stuck = ("PodScheduled", "False", "Unschedulable", "0/2 nodes are available: 2 Insufficient nvidia.com/gpu.")
    assert kube.unschedulable([_pod([stuck])]) == stuck[3]
    assert kube.unschedulable([_pod([])]) == ""  # the scheduler has not looked yet
    assert kube.unschedulable([_pod([("PodScheduled", "True", "", "")])]) == ""
    assert kube.unschedulable([_pod([stuck], deleting=True)]) == ""
    assert kube.unschedulable([]) == ""


def test_a_server_without_a_gpu_claim_shares_its_gpus():
    assert kube.claims_gpu({"resources": {"limits": {"nvidia.com/gpu": 1, "memory": "16Gi"}}})
    assert not kube.claims_gpu({"resources": {"limits": {"memory": "16Gi"}}})
    assert not kube.claims_gpu({"resources": {"limits": {"nvidia.com/gpu": "0"}}})
    assert not kube.claims_gpu({})


def test_server_is_a_shareable_orchestrator_owned_server_with_its_cascade_off():
    workload, config = _workload()
    request = kube.ServerRequest(
        key=kube.server_key("robots", "lerobot-so101:groot", config, "gpu"),
        image="lerobot-so101:groot",
        namespace="robots",
        workload=workload,
        config=config,
        stage="gpu",
        workload_id="robots/Job/robot-0",
    )
    target = kube.KubernetesTarget(
        TargetConfig(
            "edge",
            "edge",
            "kubernetes",
            max_sessions=2,
            node_selector={"demo.xavier/role": "offload"},
            server_env={"BATCHED_POLICY_PRESSURE_URL": "http://pressure:30003/"},
        ),
        apis=None,
        orchestrator_namespace="xavier-platform",
        metrics_port=9100,
    )

    spec = target.server_spec(request, "xo-abc-1")

    metadata = spec["metadata"]
    assert "ownerReferences" not in metadata, "the orchestrator, not the robot, decides when it goes"
    assert metadata["labels"][kube.MANAGED_LABEL] == "true"
    assert metadata["labels"][kube.TARGET_LABEL] == "edge"
    assert metadata["labels"][mutate.XAVIER_SHAREABLE_LABEL] == "true"
    assert mutate.XAVIER_PLACEMENT_FRONT_LABEL not in metadata["labels"], "a real server, not a front"
    template = spec["spec"]["template"]
    assert template["spec"]["nodeSelector"] == {"demo.xavier/role": "offload"}
    assert spec["spec"]["replicas"] == 1
    # no client watches this routing label: clients arrive only through redirects
    assert template["metadata"]["labels"][mutate.SERVER_SELECTOR_LABEL] == "xo-abc-1"
    env = mutate.env_vars_to_dict(template["spec"]["containers"][0])
    assert env["REMOTER_METRICS_PORT"] == "9100"
    assert env["BATCHED_POLICY_MAX_SESSIONS"] == "2"
    assert env["BATCHED_POLICY_CASCADE_LOCATIONS"] == "" and env["BATCHED_POLICY_OVERFLOW_SERVERS"] == ""
    assert "REMOTER_DISPATCH_HOOK" not in env
    # move marks need the server's own token; the target's serverEnv is added as given
    assert len(env[kube.ADMIN_TOKEN_ENV]) == 32
    assert (
        env[kube.ADMIN_TOKEN_ENV]
        != mutate.env_vars_to_dict(
            target.server_spec(request, "xo-abc-2")["spec"]["template"]["spec"]["containers"][0]
        )[kube.ADMIN_TOKEN_ENV]
    )
    assert env["BATCHED_POLICY_PRESSURE_URL"] == "http://pressure:30003/"
    assert template["spec"]["containers"][0]["image"] == "lerobot-so101:groot"


def test_robots_with_the_same_stage_share_a_key_and_others_do_not():
    _, config = _workload()
    same = kube.server_key("robots", "img", config, "gpu")
    assert same == kube.server_key("robots", "img", yaml.safe_load(yaml.safe_dump(config)), "gpu")
    assert same != kube.server_key("other", "img", config, "gpu")
    assert same != kube.server_key("robots", "img2", config, "gpu")
    changed = yaml.safe_load(yaml.safe_dump(config))
    changed["serverstages"][0]["env"].append({"name": "LEROBOT_POLICY_DTYPE", "value": "bfloat16"})
    assert same != kube.server_key("robots", "img", changed, "gpu")


def test_servers_are_listed_only_in_the_served_namespaces():
    from types import SimpleNamespace

    calls = []

    class Apps:
        def list_namespaced_deployment(self, namespace, label_selector):
            calls.append((namespace, label_selector))
            return SimpleNamespace(items=[])

        def list_deployment_for_all_namespaces(self, label_selector):
            calls.append(("*", label_selector))
            return SimpleNamespace(items=[])

    apis = SimpleNamespace(apps=Apps())
    config = TargetConfig("edge", "edge", "kubernetes")
    scoped = kube.KubernetesTarget(config, apis, orchestrator_namespace="xp", metrics_port=9100, namespaces=("a", "b"))
    assert scoped.refresh() == []
    assert [namespace for namespace, _ in calls] == ["a", "b"]
    calls.clear()
    kube.KubernetesTarget(config, apis, orchestrator_namespace="xp", metrics_port=9100).refresh()
    assert [namespace for namespace, _ in calls] == ["*"]
    assert all(selector == f"{kube.MANAGED_LABEL}=true,{kube.TARGET_LABEL}=edge" for _, selector in calls)


def test_a_listed_server_names_the_workload_and_stage_it_was_built_from():
    from types import SimpleNamespace

    workload, config = _workload()
    request = kube.ServerRequest(
        key="k", image="lerobot-so101:groot", namespace="robots", workload=workload, config=config,
        stage="gpu", workload_id="robots/Job/robot-0", purpose="for a move of tcp://r1:1",
    )  # fmt: skip
    config_target = TargetConfig("edge", "edge", "kubernetes")
    apis = SimpleNamespace(
        apps=SimpleNamespace(list_deployment_for_all_namespaces=lambda label_selector: SimpleNamespace(items=[spec])),
        core=SimpleNamespace(list_namespaced_pod=lambda namespace, label_selector: SimpleNamespace(items=[])),
    )
    target = kube.KubernetesTarget(config_target, apis, orchestrator_namespace="xp", metrics_port=9100)
    spec = target.server_spec(request, "xo-abc-1")

    [state] = target.refresh()

    # the workload, not the move it was started for: a restarted orchestrator resolves it
    assert (state.workload, state.stage) == ("robots/Job/robot-0", "gpu")
