#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Prepare a lab Kubernetes cluster for the demo, with the Azure deployment's overflow
# VM as its overflow. Runs on the lab cluster's control-plane node; "python demo.py
# --edge lab setup" writes ~/xavier-demo/nodes.env there and runs this. It builds
# nothing: the images, the controller, and the checkpoint on both nodes come first
# (DEMO.md). It checks those, labels the two nodes with their roles, and starts a
# second overflow server on the Azure VM next to the Azure cluster's own: the same
# image and checkpoint, but an identity from this cluster's CA for the VM's public
# address, on its own port. Safe to re-run. Logs: ~/xavier-demo/logs.
#
# With OVERFLOW_TRANSPORT=zenoh (LAB_OVERFLOW_TRANSPORT in config.env) the overflow
# server has no inbound port at all: it connects out to a Zenoh router in the Azure
# k3s cluster (node/zenoh_hub.sh), this cluster runs a router that connects out to
# that one over mutual TLS (an identity from the Azure cluster's CA, which the hub
# admits), and the robots reach the overflow as
# zenoh://<name> through the router here.
set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

[[ "${EDGE}" == lab ]] || die "nodes.env is for EDGE=${EDGE}; on Azure run setup_demo.sh"

has_image() {  # has_image NODE IMAGE: the kubelet lists it among the node's images
  local names
  names="$(kubectl get node "$1" -o jsonpath='{range .status.images[*]}{range .names[*]}{@}{"\n"}{end}{end}')"
  grep -qE "(^|/)${2//./\\.}$" <<< "${names}"
}

check_image() {  # check_image NODE IMAGE: stop if the node's containerd does not have it
  has_image "$1" "$2" && return 0
  local listed import="docker save $2 | sudo ctr --namespace k8s.io images import - && sudo ctr --namespace k8s.io images label docker.io/library/$2 io.cri-containerd.pinned=pinned"
  listed="$(kubectl get node "$1" -o jsonpath='{range .status.images[*]}x{"\n"}{end}' | grep -c x || true)"
  # the kubelet reports at most 50 images per node: below that the list is complete
  if (( listed < 50 )); then
    die "$1 does not have $2 in its containerd. The kubelet removes unused images when the node's disk passes 85 % (journalctl -u kubelet | grep 'Removing image'); import it again on $1, pinned so that cannot happen again: ${import}"
  fi
  info "warning: $1 does not list $2 among the 50 images it reports; if pods fail with ErrImageNeverPull, on $1: ${import}"
}

check_cluster() {
  info "cluster: $(kubectl config current-context)"
  local node role
  for role in robots offload; do
    node="$([[ "${role}" == robots ]] && echo "${ROBOTS_NODE}" || echo "${OFFLOAD_NODE}")"
    kubectl get node "${node}" > /dev/null 2>&1 || die "node ${node} (${role}) is not in this cluster; fix LAB_${role^^}_NODE in config.env"
    kubectl label node "${node}" "demo.xavier/role=${role}" --overwrite > /dev/null
  done
  kubectl get nodes -L demo.xavier/role
  local gpus
  gpus="$(kubectl get node "${OFFLOAD_NODE}" -o jsonpath='{.status.allocatable.nvidia\.com/gpu}')"
  [[ -n "${gpus}" && "${gpus}" != 0 ]] || die "${OFFLOAD_NODE} does not advertise nvidia.com/gpu (NVIDIA device plugin)"
  kubectl get runtimeclass nvidia > /dev/null 2>&1 || die "no nvidia RuntimeClass (DEMO.md, prerequisites)"
  check_image "${OFFLOAD_NODE}" "${WORKLOAD_IMAGE}"
  check_image "${ROBOTS_NODE}" "${FLEET_IMAGE}"
  kubectl rollout status deployment/xavier-platform-gpu-offload-mutate -n "${CONTROLLER_NAMESPACE}" --timeout=60s > /dev/null 2>&1 \
    || die "the offload controller (release xavier-platform in ${CONTROLLER_NAMESPACE}) is not running (DEMO.md, controller)"
  info "cluster: controller running, ${OFFLOAD_NODE} advertises ${gpus} GPU"
}

check_overflow() {
  info "overflow: checking ${OVERFLOW_SSH} (the Azure deployment's overflow VM)"
  on overflow "docker image inspect ${OVERFLOW_IMAGE} > /dev/null && test -f ${OVERFLOW_CHECKPOINT_DIR}/base/tokenizer.json \
    && test -x ~/physical-ai-toolchain/gpu-offload/examples/so101-real-hardware/scripts/run_overflow_server.sh" \
    || die "${OVERFLOW_SSH} lacks the image, the checkpoint, or the repository; set up the Azure demo first (azure/README.md)"
}

start_overflow() {
  info "overflow: identity from this cluster's CA for ${OVERFLOW_PUBLIC_IP}, server ${OVERFLOW_CONTAINER} on port ${OVERFLOW_PORT}"
  # shellcheck disable=SC2088  # the overflow VM expands ~
  local tls="${DEMO_HOME}/${OVERFLOW_CONTAINER}-tls" remote_tls="~/xavier-demo/${OVERFLOW_CONTAINER}-tls"
  "${HARDWARE_DIR}/scripts/issue_tls_identity.sh" --out "${tls}" --ip "${OVERFLOW_PUBLIC_IP}" \
    --workload-namespace "${NAMESPACE}" > /dev/null
  on overflow "mkdir -p ${remote_tls}"
  tar -C "${tls}" -cf - . | on overflow "tar -xf - -C ${remote_tls}"
  on overflow "cd ~/physical-ai-toolchain/gpu-offload/examples/so101-real-hardware && ./scripts/run_overflow_server.sh \
    --name ${OVERFLOW_CONTAINER} --image ${OVERFLOW_IMAGE} --policy ${OVERFLOW_CHECKPOINT_DIR} --remote-class ${REMOTE_CLASS} \
    --tls-dir ${remote_tls} --advertise ${OVERFLOW_PUBLIC_IP} --port ${OVERFLOW_PORT} --max-batch 4 \
    --policy-config-overrides '${POLICY_CONFIG_OVERRIDES}' --preprocessor-overrides '${PREPROCESSOR_OVERRIDES}'" \
    > "${LOG_DIR}/overflow-start.log" 2>&1 || { cat "${LOG_DIR}/overflow-start.log" >&2; die "overflow server did not start"; }
  # pods leave the lab through the same NAT as this node, so this tests their path too
  timeout 10 bash -c "exec 3<> /dev/tcp/${OVERFLOW_PUBLIC_IP}/${OVERFLOW_PORT}" 2> /dev/null \
    || die "the overflow listens but ${OVERFLOW_PUBLIC_IP}:${OVERFLOW_PORT} is unreachable from here: open the port to this network (ALLOW_CORPNET or OVERFLOW_ALLOWED_CIDRS in config.env, then python demo.py deploy)"
  info "overflow: listening on $(tail -1 "${LOG_DIR}/overflow-start.log"), reachable from the lab"
}

# ---------------------------------------------------------------- Zenoh transport

ZENOH_CHART="${EXAMPLE_DIR}/charts/zenoh-router"

start_azure_router() {
  info "zenoh: the hub router in the Azure k3s cluster (${AZURE_ROBOTS_PUBLIC_IP})"
  on_azure "${HUB} install" || die "the Azure hub router did not install; is the repository on the robot VM current (python demo.py copy --node robots)?"
  timeout 10 bash -c "exec 3<> /dev/tcp/${AZURE_ROBOTS_PUBLIC_IP}/${ZENOH_TLS_PORT}" 2> /dev/null \
    || die "the Azure router runs but ${AZURE_ROBOTS_PUBLIC_IP}:${ZENOH_TLS_PORT} is unreachable from here: open it to this network (ALLOW_CORPNET or OVERFLOW_ALLOWED_CIDRS in config.env, then python demo.py deploy)"
}

start_lab_router() {
  local tls="${DEMO_HOME}/zenoh-lab-router-tls"
  info "zenoh: router in this cluster (${ZENOH_CONNECT}), connected out to tls/${AZURE_ROBOTS_PUBLIC_IP}:${ZENOH_TLS_PORT}"
  # its identity comes from the hub's cluster CA, which the hub admits
  rm -rf "${tls}" && mkdir -p "${tls}"
  on_azure "${HUB} issue zenoh-lab-router" | tar -xf - -C "${tls}"
  kubectl create secret generic zenoh-router-tls -n "${NAMESPACE}" \
    --from-file=ca.pem="${tls}/ca.pem" --from-file=cert.pem="${tls}/cert.pem" --from-file=key.pem="${tls}/key.pem" \
    --dry-run=client -o yaml | kubectl apply -f - > /dev/null
  helm upgrade --install zenoh-router "${ZENOH_CHART}" -n "${NAMESPACE}" \
    --set 'listen={tcp/0.0.0.0:7447}' \
    --set "connect={tls/${AZURE_ROBOTS_PUBLIC_IP}:${ZENOH_TLS_PORT}}" \
    --set tls.secretName=zenoh-router-tls > /dev/null
  kubectl rollout restart deployment/zenoh-router -n "${NAMESPACE}" > /dev/null
  kubectl rollout status deployment/zenoh-router -n "${NAMESPACE}" --timeout=180s > /dev/null
}

probe_failed() {
  # a probe pod that never started is a cluster problem, not a Zenoh one: say which
  local reason
  reason="$(kubectl get events -n "${NAMESPACE}" --field-selector involvedObject.name=zenoh-probe,type=Warning \
    -o jsonpath='{range .items[*]}{.reason}: {.message}{"\n"}{end}' 2> /dev/null | tail -1)"
  [[ -n "${reason}" ]] && die "the probe pod did not run (${reason})"
  tail -5 "${LOG_DIR}/zenoh-probe.log" >&2
  die "no answer from ${OVERFLOW_ADDRESS} through the routers (logs: kubectl logs -n ${NAMESPACE} deploy/zenoh-router)"
}

start_zenoh_overflow() {
  local name="${OVERFLOW_ADDRESS#zenoh://}"
  info "overflow: server ${OVERFLOW_CONTAINER} as ${OVERFLOW_ADDRESS}, connected out to tcp/${AZURE_ROBOTS_PRIVATE_IP}:${ZENOH_PRIVATE_PORT}; no listener"
  # an identity from this cluster's CA, which the robots' certificates come from: it signs
  # the key each Zenoh connection agrees on, so the routers in between see only ciphertext
  # shellcheck disable=SC2088  # the overflow VM expands ~
  local tls="${DEMO_HOME}/${OVERFLOW_CONTAINER}-tls" remote_tls="~/xavier-demo/${OVERFLOW_CONTAINER}-tls"
  "${HARDWARE_DIR}/scripts/issue_tls_identity.sh" --out "${tls}" --workload-namespace "${NAMESPACE}" > /dev/null
  on overflow "mkdir -p ${remote_tls}"
  tar -C "${tls}" -cf - . | on overflow "tar -xf - -C ${remote_tls}"
  on overflow "cd ~/physical-ai-toolchain/gpu-offload/examples/so101-real-hardware && ./scripts/run_overflow_server.sh \
    --name ${OVERFLOW_CONTAINER} --image ${OVERFLOW_IMAGE} --policy ${OVERFLOW_CHECKPOINT_DIR} --remote-class ${REMOTE_CLASS} \
    --tls-dir ${remote_tls} --zenoh-name ${name} --zenoh-connect tcp/${AZURE_ROBOTS_PRIVATE_IP}:${ZENOH_PRIVATE_PORT} --no-tcp --max-batch 4 \
    --policy-config-overrides '${POLICY_CONFIG_OVERRIDES}' --preprocessor-overrides '${PREPROCESSOR_OVERRIDES}'" \
    > "${LOG_DIR}/overflow-start.log" 2>&1 || { cat "${LOG_DIR}/overflow-start.log" >&2; die "overflow server did not start"; }
  # the robots' whole path: a pod here, this cluster's router, the Azure router, the overflow
  info "zenoh: asking for ${OVERFLOW_ADDRESS} from a pod in this cluster"
  kubectl delete pod zenoh-probe -n "${NAMESPACE}" --ignore-not-found > /dev/null
  kubectl run zenoh-probe -n "${NAMESPACE}" --rm -i --restart=Never --quiet \
    --image="${WORKLOAD_IMAGE}" --image-pull-policy=Never \
    --overrides="{\"spec\": {\"nodeSelector\": {\"demo.xavier/role\": \"offload\"}}}" \
    --env="REMOTER_ZENOH_CONNECT=${ZENOH_CONNECT}" --command -- /opt/lerobot/.venv/bin/python -c \
    "import sys; from remoter import msgzenoh; sys.exit(0 if msgzenoh.ping('${name}', timeout=10) else 1)" \
    > "${LOG_DIR}/zenoh-probe.log" 2>&1 \
    || probe_failed
  info "overflow: answering as ${OVERFLOW_ADDRESS} through the routers"
}

main() {
  check_cluster
  ensure_offload_ca
  checkpoint_volume
  check_overflow
  if [[ "${OVERFLOW_TRANSPORT:-tcp}" == zenoh ]]; then
    start_azure_router
    start_lab_router
    start_zenoh_overflow
  else
    start_overflow
  fi
  cat << NEXT

Setup complete. Launch the fleet (${ROBOTS} robots, ${MAX_SESSIONS} sessions on the in-cluster server):

  python demo.py --edge lab run              # one pod, batched server
  python demo.py --edge lab run --per-robot  # one pod per robot, one server per robot

NEXT
}

main "$@"; exit $?  # exit before reading further: the file may change while it runs
