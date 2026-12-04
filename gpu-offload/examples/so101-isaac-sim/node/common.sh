#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Shared by the scripts that run on the cluster's control-plane node: the robot VM on
# Azure, or the lab cluster's control-plane node. ~/xavier-demo/nodes.env, which
# demo.py writes, says which (EDGE=azure|lab) and where every node is.
# shellcheck disable=SC2034  # variables for the scripts that source this file

NODE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
EXAMPLE_DIR="$(cd "${NODE_DIR}/.." && pwd -P)"
HARDWARE_DIR="$(cd "${EXAMPLE_DIR}/../so101-real-hardware" && pwd -P)"
GPU_OFFLOAD_DIR="$(cd "${EXAMPLE_DIR}/../.." && pwd -P)"
DEMO_HOME="${HOME}/xavier-demo"
LOG_DIR="${DEMO_HOME}/logs"
mkdir -p "${LOG_DIR}"

die() { echo "error: $*" >&2; exit 1; }
info() { echo "== $(date -u +%H:%M:%S) $*" >&2; }

[[ -f "${DEMO_HOME}/nodes.env" ]] || die "${DEMO_HOME}/nodes.env is missing; run 'python demo.py copy' (Azure) or 'python demo.py --edge lab setup' from your workstation first"
# shellcheck disable=SC1091
source "${DEMO_HOME}/nodes.env"
# where this cluster's overflow is when it is not the default, written by demo.py setup
# (for example a lab machine reached only through Zenoh, OVERFLOW="lab-machine")
# shellcheck disable=SC1091
[[ -f "${DEMO_HOME}/overflow.env" ]] && source "${DEMO_HOME}/overflow.env"

export KUBECONFIG="${KUBECONFIG:-${HOME}/.kube/config}"
NAMESPACE="${NAMESPACE:-lerobot}"
RELEASE="${RELEASE:-so101-fleet}"
CONTROLLER_NAMESPACE="xavier-platform"
ORCHESTRATOR_DEPLOYMENT="xavier-platform-gpu-offload-orchestrator"   # setup_orchestrator.sh installs it
MONITORING_NAMESPACE="xavier-monitoring"   # setup_monitoring.sh: Prometheus, dcgm-exporter, Grafana
WORKLOAD_IMAGE="${WORKLOAD_IMAGE:-lerobot-so101:demo-compat}"   # LeRobot + runtime + CUDA forward compatibility for the GRID driver
FLEET_IMAGE="so101-sim-fleet:leisaac"
ASSETS_DIR="${ASSETS_DIR:-${DEMO_HOME}/leisaac_env}"   # leisaac scene on the robot node
EDGE="${EDGE:-azure}"
# the overflow server the in-cluster servers cascade to: on Azure the overflow VM's
# private address; a lab cluster reaches the same VM on its public address, through
# a second server holding an identity from the lab cluster's CA
OVERFLOW_ADDRESS="${OVERFLOW_ADDRESS:-${OVERFLOW_PRIVATE_IP}:${OVERFLOW_PORT}}"
if [[ "${OVERFLOW_ADDRESS}" == zenoh://* ]]; then
  OVERFLOW_HOST="${OVERFLOW_ADDRESS}"   # a name, as the fleet reports it
else
  OVERFLOW_HOST="${OVERFLOW_ADDRESS%:*}"
fi
ZENOH_CONNECT="${ZENOH_CONNECT:-}"   # Zenoh router the robots reach zenoh:// servers through
OVERFLOW_CONTAINER="${OVERFLOW_CONTAINER:-lerobot-overflow-server}"
ROBOT_RELEASE_PREFIX="${ROBOT_RELEASE_PREFIX:-so101-robot}"   # releases of the one-pod-per-robot layout
REMOTE_CLASS="lerobot.policies.smolvla.modeling_smolvla/SmolVLAPolicy"
POLICY_CONFIG_OVERRIDES='{"vlm_model_name": "/policy/base"}'
PREPROCESSOR_OVERRIDES='{"tokenizer_processor": {"tokenizer_name": "/policy/base"}}'

# the orchestrator's GET /status (targets, servers, reservations) as JSON; empty without one
orchestrator_status() {
  kubectl exec -n "${CONTROLLER_NAMESPACE}" "deploy/${ORCHESTRATOR_DEPLOYMENT}" -- python3 -c \
    'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8080/status").read().decode())' 2> /dev/null || true
}

# ssh to a peer by role name (robots, offload, overflow): on Azure through the key
# and host aliases the bootstrap put in ~/.ssh/config; from a lab cluster only the
# overflow VM, as OVERFLOW_SSH (user@public address) with your forwarded agent or keys
on() {
  local host="$1"; shift
  if [[ "${host}" == overflow && "${OVERFLOW_SSH:-}" == none ]]; then
    echo "(the overflow is not reachable from this cluster over SSH)" >&2
    return 1
  fi
  [[ "${host}" == overflow && -n "${OVERFLOW_SSH:-}" ]] && host="${OVERFLOW_SSH}"
  ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new "${host}" "$@"
}

on_azure() {  # on_azure CMD: run on the Azure robot VM, the k3s control plane there
  ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new "${AZURE_SSH}" "$@"
}

# shellcheck disable=SC2088  # the Azure robot VM expands ~
HUB="~/physical-ai-toolchain/gpu-offload/examples/so101-isaac-sim/node/zenoh_hub.sh"  # on the Azure robot VM

# The controller creates its TLS CA on the first TLS workload; create it ahead in the
# same form so the overflow server can hold an identity before any robot starts.
ensure_offload_ca() {
  kubectl get secret -n "${CONTROLLER_NAMESPACE}" xavier-offload-ca > /dev/null 2>&1 && return 0
  local tmp
  tmp="$(mktemp -d)"
  openssl ecparam -name prime256v1 -genkey -noout -out "${tmp}/ca.key"
  openssl pkcs8 -topk8 -nocrypt -in "${tmp}/ca.key" -out "${tmp}/tls.key"
  openssl req -x509 -new -key "${tmp}/tls.key" -sha256 -days 3650 -subj "/CN=xavier-offload-ca" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,digitalSignature,keyCertSign,cRLSign" -out "${tmp}/ca.crt" 2> /dev/null
  kubectl create namespace "${CONTROLLER_NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f - > /dev/null
  kubectl create secret generic xavier-offload-ca -n "${CONTROLLER_NAMESPACE}" \
    --from-file=ca.crt="${tmp}/ca.crt" --from-file=tls.key="${tmp}/tls.key" > /dev/null
  kubectl label secret xavier-offload-ca -n "${CONTROLLER_NAMESPACE}" xavier-tls-ca=true > /dev/null
  rm -rf "${tmp}"
  info "controller: offload CA created"
}

# A read-only hostPath volume for the checkpoint, which must sit at CHECKPOINT_DIR on
# both nodes. The fleet Job claims it and the controller copies the claim onto the
# server it creates (it copies claims, not host paths).
checkpoint_volume() {
  info "cluster: checkpoint volume (${CHECKPOINT_DIR}, present on both nodes)"
  kubectl create namespace "${NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f - > /dev/null
  local existing
  existing="$(kubectl get pv so101-smolvla-cube-model -o jsonpath='{.spec.hostPath.path}' 2> /dev/null || true)"
  if [[ -n "${existing}" ]]; then
    [[ "${existing}" == "${CHECKPOINT_DIR}" ]] \
      || die "PersistentVolume so101-smolvla-cube-model points at ${existing}, not ${CHECKPOINT_DIR}; delete it (and its claim in ${NAMESPACE}) or fix the checkpoint setting"
    return 0
  fi
  kubectl apply -f - > /dev/null << YAML
apiVersion: v1
kind: PersistentVolume
metadata:
  name: so101-smolvla-cube-model
spec:
  accessModes: [ReadOnlyMany]
  capacity: {storage: 4Gi}
  claimRef: {name: so101-smolvla-cube-model, namespace: ${NAMESPACE}}
  hostPath: {path: ${CHECKPOINT_DIR}, type: Directory}
  persistentVolumeReclaimPolicy: Retain
  storageClassName: ""
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: so101-smolvla-cube-model
  namespace: ${NAMESPACE}
spec:
  accessModes: [ReadOnlyMany]
  resources: {requests: {storage: 4Gi}}
  storageClassName: ""
  volumeName: so101-smolvla-cube-model
YAML
}
