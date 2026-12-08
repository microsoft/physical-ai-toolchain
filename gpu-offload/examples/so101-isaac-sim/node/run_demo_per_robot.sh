#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# The demo with one pod per robot and one server pod per robot, no batching:
#   robot node    N pods, one Isaac Sim arm each (one Helm release per robot)
#   offload node  M server replicas, each taking one robot's session
#   overflow      takes the robots beyond M
# The first robot's release creates a shareable server Deployment with M replicas;
# the other robots join it. A replica that already holds a session redirects a new
# one to a sibling replica, and when every replica is full, to the overflow server:
# the same session-cap cascade the batched demo uses, applied per replica.
#
# With --orchestrated no release owns a server: each robot's placement front asks the
# orchestrator (setup_orchestrator.sh) where its session goes, and the orchestrator
# batches it onto an edge server with room, starts a new one, or starts one on the
# overflow VM.
set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

usage() {
  cat << USAGE
Usage: run_demo_per_robot.sh [--robots N] [--replicas M] [--duration SECONDS] [--orchestrated [--gpu-each]] [--stop]

  --robots N     Robot pods (default: ${ROBOTS})
  --replicas M   Server pods on the offload node, one robot each (default: ${MAX_SESSIONS})
  --duration S   How long each robot runs (default: 1800)
  --orchestrated The orchestrator places every robot's session (--replicas does not apply)
  --gpu-each     With --orchestrated: each server claims a whole GPU (nvidia.com/gpu: 1) instead
                 of sharing the node's; a server no GPU is free for is deleted and its robots
                 go to the next tier
  --stop         Uninstall every robot release (the shared server goes with the last one)
USAGE
}

releases() {
  helm list -n "${NAMESPACE}" -q -f "^${ROBOT_RELEASE_PREFIX}-" 2> /dev/null || true
}

stop_all() {
  local release
  for release in $(releases); do
    helm uninstall "${release}" -n "${NAMESPACE}" --wait > /dev/null 2>&1 || true
  done
}

wait_for_session() {  # wait_for_session RELEASE
  local release="$1" selector waited=0
  selector="app.kubernetes.io/instance=${release},app.kubernetes.io/component=fleet"
  until [[ -n "$(kubectl get pods -n "${NAMESPACE}" -l "${selector}" -o name 2> /dev/null)" ]]; do
    (( waited >= 120 )) && die "${release}: the Job created no pod"
    sleep 2; waited=$(( waited + 2 ))
  done
  waited=0
  until [[ "$(kubectl logs -n "${NAMESPACE}" "job/${release}-sim-fleet" 2> /dev/null || true)" == *"[fleet] server "* ]]; do
    (( waited >= 900 )) && die "${release}: no session after 15 minutes; see kubectl logs -n ${NAMESPACE} job/${release}-sim-fleet"
    sleep 10; waited=$(( waited + 10 ))
  done
}

run_orchestrated() {  # run_orchestrated ROBOTS DURATION SHARE_GPU
  local robots="$1" duration="$2" share_gpu="$3" i
  kubectl get deployment "${ORCHESTRATOR_DEPLOYMENT}" -n "${CONTROLLER_NAMESPACE}" > /dev/null 2>&1 \
    || die "no orchestrator; run setup_orchestrator.sh first"
  local -a common=(
    --namespace "${NAMESPACE}" --create-namespace
    # the robots' runtime carries out the orchestrator's moves: setup_orchestrator.sh layers it on
    --set image.tag=leisaac-orch
    --set serverImage="${WORKLOAD_IMAGE}-orch"
    --set 'nodeSelector.demo\.xavier/role=robots'
    --set 'offload.server.nodeSelector.demo\.xavier/role=offload'
    --set offload.placement=orchestrated
    --set offload.server.shareGpu="${share_gpu}"
    --set policyVolume.existingClaim=so101-smolvla-cube-model
    --set assets.hostPath="${ASSETS_DIR}"
    --set fleet.robots=1
    --set fleet.durationS="${duration}"
    --set offload.policyConfigOverrides.vlm_model_name=/policy/base
    --set offload.preprocessorOverrides.tokenizer_processor.tokenizer_name=/policy/base
    # servers the orchestrator starts on the overflow VM answer as zenoh://xavier/xo-...
    --set 'fleet.overflowServers[0]=zenoh://*'
    --set fleet.colorByServer=true
    --set fleet.zenohConnect="${ZENOH_CONNECT}"
    --set fleet.standby=true
    --set fleet.restartStaggerS=5
  )
  for (( i = 0; i < robots; i++ )); do
    info "robot ${i}: the orchestrator places its session"
    helm upgrade --install "${ROBOT_RELEASE_PREFIX}-${i}" "${EXAMPLE_DIR}/charts/sim-fleet" "${common[@]}" \
      --set fleet.robotNumberOffset="${i}" \
      --set view.nodePort="$(( VIEW_NODE_PORT + i ))" > /dev/null
    # one at a time, so each placement sees the sessions before it
    wait_for_session "${ROBOT_RELEASE_PREFIX}-${i}"
  done
  kubectl get pods -n "${NAMESPACE}" -o wide
  "${NODE_DIR}/demo_status_per_robot.sh"
}

main() {
  local robots="${ROBOTS}" replicas="${MAX_SESSIONS}" duration=1800 stop=false orchestrated=false share_gpu=true
  while (( $# > 0 )); do
    case "$1" in
      --robots) robots="$2"; shift 2 ;;
      --replicas) replicas="$2"; shift 2 ;;
      --duration) duration="$2"; shift 2 ;;
      --stop) stop=true; shift ;;
      --orchestrated) orchestrated=true; shift ;;
      --gpu-each) share_gpu=false; shift ;;
      -h|--help) usage; return 0 ;;
      *) die "unknown option: $1" ;;
    esac
  done
  if [[ "${stop}" == true ]]; then
    stop_all
    info "robots stopped"
    return 0
  fi
  if helm status "${RELEASE}" -n "${NAMESPACE}" > /dev/null 2>&1; then
    die "the batched demo (${RELEASE}) is running; stop it first with run_demo.sh --stop"
  fi
  stop_all

  if [[ "${orchestrated}" == true ]]; then
    run_orchestrated "${robots}" "${duration}" "${share_gpu}"
    return 0
  fi

  local owner="${ROBOT_RELEASE_PREFIX}-0"
  local -a common=(
    --namespace "${NAMESPACE}" --create-namespace
    --set image.tag=leisaac
    --set serverImage="${WORKLOAD_IMAGE}"
    --set 'nodeSelector.demo\.xavier/role=robots'
    --set 'offload.server.nodeSelector.demo\.xavier/role=offload'
    --set policyVolume.existingClaim=so101-smolvla-cube-model
    --set assets.hostPath="${ASSETS_DIR}"
    --set fleet.robots=1
    --set fleet.durationS="${duration}"
    --set offload.policyConfigOverrides.vlm_model_name=/policy/base
    --set offload.preprocessorOverrides.tokenizer_processor.tokenizer_name=/policy/base
    # every robot knows the overflow address, so each pod colors its arm edge or overflow alike
    --set "fleet.overflowServers[0]=${OVERFLOW_ADDRESS}"
    --set fleet.colorByServer=true
    --set fleet.zenohConnect="${ZENOH_CONNECT}"
    # between runs the pods idle with the scene loaded (python demo.py restart); on a restart
    # robot i reconnects 5 s after robot i-1, so they take the replicas and the overflow in order
    --set fleet.standby=true
    --set fleet.restartStaggerS=5
  )
  info "robot 0 creates the shared server: ${replicas} replicas, one session each, no batching, overflow ${OVERFLOW_ADDRESS}"
  helm upgrade --install "${owner}" "${EXAMPLE_DIR}/charts/sim-fleet" "${common[@]}" \
    --set offload.server.shareable=true \
    --set offload.server.replicas="${replicas}" \
    --set offload.server.shareGpu=true \
    --set offload.batched.maxSessions=1 \
    --set offload.batched.maxBatch=1 \
    --set "offload.batched.overflowServers[0]=${OVERFLOW_ADDRESS}" \
    --set view.nodePort="${VIEW_NODE_PORT}" > /dev/null
  wait_for_session "${owner}"
  info "robot 0 has its session"

  local i
  for (( i = 1; i < robots; i++ )); do
    info "robot ${i} joins the shared server"
    helm upgrade --install "${ROBOT_RELEASE_PREFIX}-${i}" "${EXAMPLE_DIR}/charts/sim-fleet" "${common[@]}" \
      --set offload.server.sharedWorkload="${owner}-sim-fleet" \
      --set fleet.robotNumberOffset="${i}" \
      --set view.nodePort="$(( VIEW_NODE_PORT + i ))" > /dev/null
    # one at a time, so each robot sees the sessions the previous ones took
    wait_for_session "${ROBOT_RELEASE_PREFIX}-${i}"
  done
  kubectl get pods -n "${NAMESPACE}" -o wide
  "${NODE_DIR}/demo_status_per_robot.sh"
}

main "$@"; exit $?  # exit before reading further: the file may change while it runs
