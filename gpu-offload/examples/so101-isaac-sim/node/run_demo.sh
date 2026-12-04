#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Launch the simulated fleet: one Helm release whose Job runs Isaac Sim with N arms
# on the robot node. The controller creates the policy server on the offload node;
# that server accepts M sessions and sends the rest to the overflow server.
set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

usage() {
  cat << USAGE
Usage: run_demo.sh [--robots N] [--max-sessions M] [--duration SECONDS] [--stop]

  --robots N         Simulated arms (default from nodes.env: ${ROBOTS})
  --max-sessions M   Sessions the in-cluster server accepts (default: ${MAX_SESSIONS})
  --duration S       How long the fleet runs (default: 1800)
  --stop             Uninstall the fleet release
USAGE
}

main() {
  local robots="${ROBOTS}" max_sessions="${MAX_SESSIONS}" duration=1800 stop=false
  while (( $# > 0 )); do
    case "$1" in
      --robots) robots="$2"; shift 2 ;;
      --max-sessions) max_sessions="$2"; shift 2 ;;
      --duration) duration="$2"; shift 2 ;;
      --stop) stop=true; shift ;;
      -h|--help) usage; return 0 ;;
      *) die "unknown option: $1" ;;
    esac
  done
  if [[ "${stop}" == true ]]; then
    helm uninstall "${RELEASE}" -n "${NAMESPACE}" --wait 2> /dev/null || true
    info "fleet stopped"
    return 0
  fi
  # A finished Job cannot be updated in place, and the controller builds the server
  # from the Job it admits: start from a clean release every time.
  helm uninstall "${RELEASE}" -n "${NAMESPACE}" --wait > /dev/null 2>&1 || true
  if [[ -n "$(helm list -n "${NAMESPACE}" -q -f "^${ROBOT_RELEASE_PREFIX}-" 2> /dev/null)" ]]; then
    die "the one-pod-per-robot layout is running; stop it first with run_demo_per_robot.sh --stop"
  fi

  info "installing ${RELEASE}: ${robots} robots, server cap ${max_sessions}, overflow ${OVERFLOW_ADDRESS}"
  set -x
  helm upgrade --install "${RELEASE}" "${EXAMPLE_DIR}/charts/sim-fleet" \
    --namespace "${NAMESPACE}" --create-namespace \
    --set image.tag=leisaac \
    --set serverImage="${WORKLOAD_IMAGE}" \
    --set 'nodeSelector.demo\.xavier/role=robots' \
    --set 'offload.server.nodeSelector.demo\.xavier/role=offload' \
    --set policyVolume.existingClaim=so101-smolvla-cube-model \
    --set assets.hostPath="${ASSETS_DIR}" \
    --set fleet.robots="${robots}" \
    --set fleet.durationS="${duration}" \
    --set offload.batched.maxSessions="${max_sessions}" \
    --set "offload.batched.overflowServers[0]=${OVERFLOW_ADDRESS}" \
    --set offload.policyConfigOverrides.vlm_model_name=/policy/base \
    --set offload.preprocessorOverrides.tokenizer_processor.tokenizer_name=/policy/base \
    --set fleet.colorByServer=true \
    --set fleet.zenohConnect="${ZENOH_CONNECT}" \
    --set fleet.standby=true \
    --set view.nodePort="${VIEW_NODE_PORT}"
  { set +x; } 2> /dev/null

  info "waiting for the fleet and server pods (Isaac Sim needs about two minutes to load the scene)"
  local selector="app.kubernetes.io/instance=${RELEASE},app.kubernetes.io/component=fleet" waited=0
  # kubectl wait fails at once if the Job has not created its pod yet
  until [[ -n "$(kubectl get pods -n "${NAMESPACE}" -l "${selector}" -o name 2> /dev/null)" ]]; do
    (( waited >= 120 )) && die "the fleet Job created no pod; see kubectl describe job -n ${NAMESPACE} ${RELEASE}-sim-fleet"
    sleep 2; waited=$(( waited + 2 ))
  done
  kubectl wait -n "${NAMESPACE}" --for=condition=Ready pod -l "${selector}" --timeout=600s > /dev/null
  waited=0
  # read the log into a variable before searching it: with pipefail, `kubectl logs | grep -q`
  # fails once the log outgrows the pipe buffer, because grep exits at the first match
  # and kubectl dies of SIGPIPE writing the rest
  until [[ "$(kubectl logs -n "${NAMESPACE}" "job/${RELEASE}-sim-fleet" 2> /dev/null || true)" == *"[fleet] server "* ]]; do
    (( waited >= 600 )) && die "the fleet did not open its sessions in 10 minutes; see kubectl logs -n ${NAMESPACE} job/${RELEASE}-sim-fleet"
    sleep 10; waited=$(( waited + 10 ))
  done
  kubectl get pods -n "${NAMESPACE}" -o wide
  "${NODE_DIR}/demo_status.sh"
}

main "$@"; exit $?  # exit before reading further: the file may change while it runs
