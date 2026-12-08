#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Lab cluster: install the inference placement orchestrator next to the controller,
# with two targets:
#   edge      the offload node, servers as Deployments (Kubernetes target)
#   overflow  the Azure overflow VM, servers as containers its Docker agent starts,
#             reached through the Zenoh routers (no inbound port on the VM)
# Runs on the lab control-plane node after setup_lab.sh (Zenoh transport). Then
# run_demo_per_robot.sh --orchestrated launches robots whose sessions the
# orchestrator places. See specifications/inference-orchestrator.design.md.
#
# Moves: edge servers read a pressure metric from the xavier-pressure service
# (remoter.batching.metrics_server, set with pressure.sh); one held above 0.85 moves
# a robot to the overflow, one held below 0.5 brings it back. The robots' runtime
# carries the move out, so the fleet image gets the current runtime too (-orch).
# With setup_monitoring.sh's Prometheus present, the same trigger is a PromQL query
# over the orchestrator's own xavier_server_pressure (TRIGGER_SOURCE=prometheus);
# without it, the orchestrator reads the servers' pressure directly.
#
# The servers need the runtime's placement front, dispatch hook, metrics endpoint,
# and idle exit, so the workload images get the current runtime layered on top
# (tag suffix -orch) instead of a full rebuild.
set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

ORCH_SUFFIX="-orch"
CONTROLLER_TAG="orch"
ORCHESTRATOR_IMAGE="localhost/xavier-orchestrator:local"
TOKEN_SECRET="xavier-orchestrator-agent"
IMAGES_REBUILT=false
AGENT_NAME="azure-overflow"
AGENT_HOME="xavier-demo/agent"   # on the overflow VM, under the admin's home
PROFILE="so101-smolvla"
EDGE_MAX_SESSIONS="${EDGE_MAX_SESSIONS:-2}"   # robots batched on one edge server
EDGE_MAX_SERVERS="${EDGE_MAX_SERVERS:-1}"
OVERFLOW_MAX_SESSIONS="${OVERFLOW_MAX_SESSIONS:-1}"
IDLE_GRACE_S="${IDLE_GRACE_S:-120}"   # servers without sessions this long are retired
OVERFLOW_IDLE_EXIT_S="${OVERFLOW_IDLE_EXIT_S:-600}"   # the VM's servers exit on their own after this
ZENOH_WHEEL_VERSION="1.10.1"
SITE_PACKAGES="/opt/lerobot/.venv/lib/python3.12/site-packages"
FLEET_SITE_PACKAGES="/workspace/isaaclab/_isaac_sim/kit/python/lib/python3.11/site-packages"
PRESSURE_SERVICE="xavier-pressure"
PRESSURE_PORT=30003
TRIGGER_WINDOW_S="${TRIGGER_WINDOW_S:-30}"   # pressure held this long above high / below low
MOVE_COOLDOWN_S="${MOVE_COOLDOWN_S:-90}"   # a robot just placed or moved stays this long
PROMETHEUS_URL="http://prometheus.${MONITORING_NAMESPACE}.svc:9090"
if [[ -z "${TRIGGER_SOURCE:-}" ]]; then   # prometheus when setup_monitoring.sh ran, else direct
  TRIGGER_SOURCE=direct
  kubectl get service prometheus -n "${MONITORING_NAMESPACE}" > /dev/null 2>&1 && TRIGGER_SOURCE=prometheus
fi

usage() {
  cat << USAGE
Usage: setup_orchestrator.sh [--skip-images] [--remove]

  --skip-images  Keep the -orch workload images and the controller/orchestrator images
  --remove       Uninstall the orchestrator (the controller keeps running) and stop the agent

Environment: EDGE_MAX_SESSIONS (${EDGE_MAX_SESSIONS}), EDGE_MAX_SERVERS (${EDGE_MAX_SERVERS}),
OVERFLOW_MAX_SESSIONS (${OVERFLOW_MAX_SESSIONS}), IDLE_GRACE_S (${IDLE_GRACE_S}),
OVERFLOW_IDLE_EXIT_S (${OVERFLOW_IDLE_EXIT_S}), TRIGGER_WINDOW_S (${TRIGGER_WINDOW_S}),
MOVE_COOLDOWN_S (${MOVE_COOLDOWN_S}), TRIGGER_SOURCE (${TRIGGER_SOURCE}: direct | prometheus).
USAGE
}

containerd_ref() {  # containerd_ref IMAGE: the name containerd stores an image under
  local image="$1" first="${1%%/*}"
  if [[ "${image}" != */* ]]; then
    echo "docker.io/library/${image}"
  elif [[ "${first}" == *.* || "${first}" == *:* || "${first}" == localhost ]]; then
    echo "${image}"
  else
    echo "docker.io/${image}"
  fi
}

import_pinned() {  # import_pinned IMAGE: into this node's containerd, safe from kubelet image GC
  local image="$1"
  info "importing ${image} into containerd on $(hostname)"
  docker save "${image}" | sudo -n ctr --namespace k8s.io images import - > /dev/null
  sudo -n ctr --namespace k8s.io images label "$(containerd_ref "${image}")" io.cri-containerd.pinned=pinned > /dev/null
}

runtime_context() {  # runtime_context DIR [SITE_PACKAGES]: the current runtime and a Dockerfile layering it on
  local dir="$1" site="${2:-${SITE_PACKAGES}}"
  mkdir -p "${dir}"
  tar -C "${GPU_OFFLOAD_DIR}/runtime" --exclude=__pycache__ -cf - remoter | tar -C "${dir}" -xf -
  cat > "${dir}/Dockerfile" << DOCKERFILE
ARG BASE
FROM \${BASE}
COPY remoter ${site}/remoter
DOCKERFILE
}

refresh_fleet_image() {  # on the robots node: the fleet image with the current runtime and sim_fleet.py
  local tmp
  tmp="$(mktemp -d)"
  runtime_context "${tmp}" "${FLEET_SITE_PACKAGES}"
  cp "${EXAMPLE_DIR}/docker/sim_fleet.py" "${tmp}/sim_fleet.py"
  echo "COPY sim_fleet.py /opt/xavier/sim/sim_fleet.py" >> "${tmp}/Dockerfile"
  info "fleet image ${FLEET_IMAGE}${ORCH_SUFFIX} on ${ROBOTS_NODE}: ${FLEET_IMAGE} with the current runtime"
  tar -C "${tmp}" -czf - . | ssh -o BatchMode=yes "${ROBOTS_NODE}" "set -e
    dir=\$(mktemp -d); tar -C \${dir} -xzf -
    docker build -q --build-arg BASE=${FLEET_IMAGE} -t ${FLEET_IMAGE}${ORCH_SUFFIX} \${dir} > /dev/null
    rm -rf \${dir}
    docker save ${FLEET_IMAGE}${ORCH_SUFFIX} | sudo -n ctr --namespace k8s.io images import - > /dev/null
    sudo -n ctr --namespace k8s.io images label $(containerd_ref "${FLEET_IMAGE}${ORCH_SUFFIX}") io.cri-containerd.pinned=pinned > /dev/null"
  rm -rf "${tmp}"
}

install_pressure() {  # the pressure metric edge servers read; pressure.sh sets it
  info "pressure metric ${PRESSURE_SERVICE}.${NAMESPACE}:${PRESSURE_PORT} (starts at 0)"
  kubectl create namespace "${NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f - > /dev/null
  kubectl apply -n "${NAMESPACE}" -f - > /dev/null << YAML
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ${PRESSURE_SERVICE}
spec:
  replicas: 1
  selector: {matchLabels: {app: ${PRESSURE_SERVICE}}}
  template:
    metadata: {labels: {app: ${PRESSURE_SERVICE}}}
    spec:
      nodeSelector: {kubernetes.io/hostname: ${OFFLOAD_NODE}}
      containers:
        - name: metrics
          image: ${WORKLOAD_IMAGE}${ORCH_SUFFIX}
          imagePullPolicy: Never
          command: [python, -m, remoter.batching.metrics_server, --port, "${PRESSURE_PORT}", --initial, '{"pressure": 0.0}']
          ports: [{containerPort: ${PRESSURE_PORT}}]
          resources: {limits: {cpu: 200m, memory: 256Mi}}
---
apiVersion: v1
kind: Service
metadata:
  name: ${PRESSURE_SERVICE}
spec:
  selector: {app: ${PRESSURE_SERVICE}}
  ports: [{port: ${PRESSURE_PORT}, targetPort: ${PRESSURE_PORT}}]
YAML
  kubectl rollout status "deployment/${PRESSURE_SERVICE}" -n "${NAMESPACE}" --timeout=120s > /dev/null
}

refresh_workload_image() {
  local tmp
  tmp="$(mktemp -d)"
  runtime_context "${tmp}"
  info "workload image ${WORKLOAD_IMAGE}${ORCH_SUFFIX}: ${WORKLOAD_IMAGE} with the current runtime"
  docker build -q --build-arg BASE="${WORKLOAD_IMAGE}" -t "${WORKLOAD_IMAGE}${ORCH_SUFFIX}" "${tmp}" > /dev/null
  rm -rf "${tmp}"
  import_pinned "${WORKLOAD_IMAGE}${ORCH_SUFFIX}"
}

build_platform_images() {
  info "controller image localhost/xavier-mutate:${CONTROLLER_TAG}"
  docker build -q -t "localhost/xavier-mutate:${CONTROLLER_TAG}" \
    -f "${GPU_OFFLOAD_DIR}/controller/Containerfile" "${GPU_OFFLOAD_DIR}/controller" > /dev/null
  import_pinned "localhost/xavier-mutate:${CONTROLLER_TAG}"
  info "orchestrator image ${ORCHESTRATOR_IMAGE}"
  "${GPU_OFFLOAD_DIR}/orchestrator/build_image.sh" "${ORCHESTRATOR_IMAGE}" > /dev/null
  import_pinned "${ORCHESTRATOR_IMAGE}"
}

agent_token() {  # the shared token, created once and kept in the cluster
  if ! kubectl get secret "${TOKEN_SECRET}" -n "${CONTROLLER_NAMESPACE}" > /dev/null 2>&1; then
    kubectl create secret generic "${TOKEN_SECRET}" -n "${CONTROLLER_NAMESPACE}" \
      --from-literal=token="$(openssl rand -hex 24)" > /dev/null
  fi
  kubectl get secret "${TOKEN_SECRET}" -n "${CONTROLLER_NAMESPACE}" -o jsonpath='{.data.token}' | base64 -d
}

install_agent() {
  # servers reach the hub on its private port; the agent, which runs containers on
  # request, on its mutual TLS port with an identity of its own from the hub's CA
  local tmp hub="tcp/${AZURE_ROBOTS_PRIVATE_IP}:${ZENOH_PRIVATE_PORT}"
  local agent_hub="tls/${AZURE_ROBOTS_PRIVATE_IP}:${ZENOH_TLS_PORT}"
  local launcher="/home/${DEMO_ADMIN}/physical-ai-toolchain/gpu-offload/examples/so101-real-hardware/scripts/run_overflow_server.sh"
  tmp="$(mktemp -d)"
  runtime_context "${tmp}/image"
  mkdir -p "${tmp}/agent/lib"
  cp "${GPU_OFFLOAD_DIR}/orchestrator/agent.py" "${GPU_OFFLOAD_DIR}/orchestrator/zenohlink.py" "${tmp}/agent/"
  # the VM's system Python has no pip: the abi3 wheel unpacked onto the agent's path
  uvx --from pip==24.3.1 pip download -q --no-deps --only-binary=:all: --platform manylinux2014_x86_64 \
    --python-version 3.10 "eclipse-zenoh==${ZENOH_WHEEL_VERSION}" -d "${tmp}/wheel"
  python3 -m zipfile -e "${tmp}"/wheel/eclipse_zenoh-*.whl "${tmp}/agent/lib"
  # the servers' identity, from this cluster's CA, which the robots' certificates come from:
  # it signs the key each Zenoh connection agrees on, so the routers see only ciphertext
  local server_tls="/home/${DEMO_ADMIN}/${AGENT_HOME}/server-tls"
  "${HARDWARE_DIR}/scripts/issue_tls_identity.sh" --out "${tmp}/agent/server-tls" --name xavier-orchestrated-server \
    --workload-namespace "${NAMESPACE}" > /dev/null
  python3 - "${tmp}/agent/profiles.json" "${launcher}" "${OVERFLOW_IMAGE}${ORCH_SUFFIX}" "${hub}" "${server_tls}" << 'PY'
import json, os, sys
path, launcher, image, hub, server_tls = sys.argv[1:6]
command = [
    launcher, "--image", image, "--policy", os.environ["OVERFLOW_CHECKPOINT_DIR"],
    "--remote-class", os.environ["REMOTE_CLASS"], "--zenoh-connect", hub, "--tls-dir", server_tls,
    "--no-tcp", "--max-batch", "4",
    "--policy-config-overrides", os.environ["POLICY_CONFIG_OVERRIDES"],
    "--preprocessor-overrides", os.environ["PREPROCESSOR_OVERRIDES"],
]
json.dump({os.environ["PROFILE"]: {"command": command, "zenohPrefix": "xavier"}}, open(path, "w"), indent=2)
PY
  agent_token > "${tmp}/agent/token"
  mkdir -p "${tmp}/agent/tls"
  on_azure "${HUB} issue xavier-agent-${AGENT_NAME}" | tar -xf - -C "${tmp}/agent/tls" \
    || die "no Zenoh identity for the agent from the Azure hub (${AZURE_SSH})"
  chmod 600 "${tmp}/agent/token" "${tmp}/agent/tls/key.pem" "${tmp}/agent/server-tls/key.pem"
  cat > "${tmp}/agent/start.sh" << START
#!/bin/sh
# (re)start the agent, for example after the VM restarted: ~/${AGENT_HOME}/start.sh
cd "\$(dirname "\$0")"
pid="\$(cat agent.pid 2> /dev/null)"
if [ -n "\${pid}" ] && grep -q agent.py "/proc/\${pid}/cmdline" 2> /dev/null; then kill "\${pid}"; sleep 1; fi
PYTHONPATH=lib XAVIER_ZENOH_CONNECT=${agent_hub} XAVIER_ZENOH_TLS_DIR=tls \\
  nohup python3 agent.py --name ${AGENT_NAME} --profiles profiles.json --token-file token >> agent.log 2>&1 < /dev/null &
echo \$! > agent.pid
sleep 3; kill -0 "\$(cat agent.pid)" || { tail -20 agent.log; exit 1; }
START
  chmod 755 "${tmp}/agent/start.sh"
  cp "${HARDWARE_DIR}/scripts/run_overflow_server.sh" "${tmp}/run_overflow_server.sh"

  info "overflow VM: runtime image ${OVERFLOW_IMAGE}${ORCH_SUFFIX}, launcher, agent ${AGENT_NAME} on ${agent_hub}"
  tar -C "${tmp}" -czf - image agent run_overflow_server.sh | on overflow "set -e
    rm -rf ~/${AGENT_HOME}.new && mkdir -p ~/${AGENT_HOME}.new && tar -C ~/${AGENT_HOME}.new -xzf -
    docker build -q --build-arg BASE=${OVERFLOW_IMAGE} -t ${OVERFLOW_IMAGE}${ORCH_SUFFIX} ~/${AGENT_HOME}.new/image > /dev/null
    install -m 755 ~/${AGENT_HOME}.new/run_overflow_server.sh ${launcher}
    if [ -f ~/${AGENT_HOME}/agent.pid ]; then kill \$(cat ~/${AGENT_HOME}/agent.pid) 2> /dev/null || true; fi
    rm -rf ~/${AGENT_HOME} && mv ~/${AGENT_HOME}.new/agent ~/${AGENT_HOME} && rm -rf ~/${AGENT_HOME}.new
    ~/${AGENT_HOME}/start.sh"
  rm -rf "${tmp}"
}

edge_triggers() {  # the edge target's trigger, read from the servers or from Prometheus
  if [[ "${TRIGGER_SOURCE}" == prometheus ]]; then
    cat << TRIGGERS
          pressureAvg:
            query: max by (server) (avg_over_time(xavier_server_pressure{target="edge"}[15s]))
            high: 0.85
            low: 0.5
            windowS: ${TRIGGER_WINDOW_S}
TRIGGERS
  else
    echo "          pressure: {high: 0.85, low: 0.5, windowS: ${TRIGGER_WINDOW_S}}"
  fi
}

prometheus_values() {
  [[ "${TRIGGER_SOURCE}" == prometheus ]] && printf '    prometheus:\n      url: %s\n' "${PROMETHEUS_URL}"
  return 0
}

values_file() {  # values_file PATH: the orchestrator's targets for this lab
  # the images were imported above: point at them even if the release last ran from a registry
  cat > "$1" << VALUES
image:
  registry: localhost
  pullPolicy: Never
mutate:
  image:
    repository: xavier-mutate
    tag: ${CONTROLLER_TAG}
    digest: ""
orchestrator:
  enabled: true
  image:
    repository: xavier-orchestrator
    tag: local
  zenohConnect: ${ZENOH_CONNECT}
  agentTokenSecret: ${TOKEN_SECRET}
  nodeSelector:
    kubernetes.io/hostname: ${OFFLOAD_NODE}
  config:
    tierOrder: [edge, robot, overflow]
    metricsPort: 9100
$(prometheus_values)
    defaults:
      idleGraceS: ${IDLE_GRACE_S}
      cooldownS: ${MOVE_COOLDOWN_S}
      thresholds:
        gpuMemoryPercent: 90
    targets:
      - name: edge
        tier: edge
        kind: kubernetes
        nodeSelector:
          demo.xavier/role: offload
        maxServers: ${EDGE_MAX_SERVERS}
        maxSessions: ${EDGE_MAX_SESSIONS}
        triggers:
$(edge_triggers)
        serverEnv:
          BATCHED_POLICY_PRESSURE_URL: http://${PRESSURE_SERVICE}.${NAMESPACE}.svc:${PRESSURE_PORT}/
      - name: azure-overflow
        tier: overflow
        kind: docker
        agent: ${AGENT_NAME}
        profiles:
          "${WORKLOAD_IMAGE}${ORCH_SUFFIX}": ${PROFILE}
        maxServers: 1
        maxSessions: ${OVERFLOW_MAX_SESSIONS}
        idleExitS: ${OVERFLOW_IDLE_EXIT_S}
        networkAllowanceMs: 40
VALUES
}

install_orchestrator() {
  local values
  values="$(mktemp --suffix=.yaml)"
  values_file "${values}"
  info "orchestrator: edge ${EDGE_MAX_SERVERS} server(s) x ${EDGE_MAX_SESSIONS} session(s), overflow 1 x ${OVERFLOW_MAX_SESSIONS}, trigger from ${TRIGGER_SOURCE}"
  helm upgrade xavier-platform "${GPU_OFFLOAD_DIR}/helm/gpu-offload" -n "${CONTROLLER_NAMESPACE}" \
    --reset-then-reuse-values -f "${values}" > /dev/null
  rm -f "${values}"
  if [[ "${IMAGES_REBUILT}" == true ]]; then
    # same tags, new contents: an unchanged spec would keep the old pods running
    kubectl rollout restart "deployment/xavier-platform-gpu-offload-mutate" "deployment/${ORCHESTRATOR_DEPLOYMENT}" \
      -n "${CONTROLLER_NAMESPACE}" > /dev/null
  fi
  kubectl rollout status "deployment/xavier-platform-gpu-offload-mutate" -n "${CONTROLLER_NAMESPACE}" --timeout=180s > /dev/null
  kubectl rollout status "deployment/${ORCHESTRATOR_DEPLOYMENT}" -n "${CONTROLLER_NAMESPACE}" --timeout=180s > /dev/null
}

show_status() {
  local waited=0 status=""
  # the first poll of the Docker agent may still be under way
  while (( waited < 60 )); do
    status="$(orchestrator_status)"
    [[ "${status}" == *'"reachable": true'*'"reachable": true'* ]] && break
    sleep 5; waited=$(( waited + 5 ))
  done
  python3 - "${status:-"{}"}" << 'PY'
import json, sys
for target in json.loads(sys.argv[1]).get("targets", []):
    print(f"   {target['name']:16} {target['tier']:9} {target['kind']:10} reachable={target['reachable']}")
PY
  [[ "${status}" == *'"reachable": true'*'"reachable": true'* ]] || die "a target is unreachable; see kubectl logs -n ${CONTROLLER_NAMESPACE} deploy/${ORCHESTRATOR_DEPLOYMENT} and ~/${AGENT_HOME}/agent.log on the overflow VM"
}

remove() {
  helm upgrade xavier-platform "${GPU_OFFLOAD_DIR}/helm/gpu-offload" -n "${CONTROLLER_NAMESPACE}" \
    --reset-then-reuse-values --set orchestrator.enabled=false > /dev/null
  on overflow "if [ -f ~/${AGENT_HOME}/agent.pid ]; then kill \$(cat ~/${AGENT_HOME}/agent.pid) 2> /dev/null || true; fi" || true
  info "orchestrator removed; servers it started stay until you delete them (label xavier.orchestrator/managed=true)"
}

main() {
  local skip_images=false
  while (( $# > 0 )); do
    case "$1" in
      --skip-images) skip_images=true; shift ;;
      --remove) remove; return 0 ;;
      -h|--help) usage; return 0 ;;
      *) die "unknown option: $1" ;;
    esac
  done
  [[ "${EDGE}" == lab ]] || die "this sets up the lab cluster's orchestrator (EDGE=lab in nodes.env)"
  [[ "${OVERFLOW_TRANSPORT:-tcp}" == zenoh ]] || die "the Docker agent is reached over Zenoh: run setup with LAB_OVERFLOW_TRANSPORT=zenoh first"
  # the overrides are JSON that Python reads from the environment; the shell never splits them
  # shellcheck disable=SC2090
  export OVERFLOW_CHECKPOINT_DIR REMOTE_CLASS POLICY_CONFIG_OVERRIDES PREPROCESSOR_OVERRIDES PROFILE
  if [[ "${skip_images}" != true ]]; then
    refresh_workload_image
    build_platform_images
    refresh_fleet_image
    IMAGES_REBUILT=true
  fi
  install_pressure
  install_agent
  install_orchestrator
  info "orchestrator targets:"
  show_status
  cat << NEXT

Orchestrator ready. Launch robots whose sessions it places:

  ${NODE_DIR}/run_demo_per_robot.sh --orchestrated

Push a robot off the edge and back with the pressure metric:

  ${NODE_DIR}/pressure.sh set 0.95    # held ${TRIGGER_WINDOW_S} s: one robot moves to the overflow
  ${NODE_DIR}/pressure.sh set 0.2     # held ${TRIGGER_WINDOW_S} s: it comes back

NEXT
}

main "$@"; exit $?  # exit before reading further: the file may change while it runs
