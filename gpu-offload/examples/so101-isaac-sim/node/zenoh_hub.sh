#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# The Zenoh hub: a router in the Azure k3s cluster that both demo directions use.
# Runs on the Azure robot VM (the k3s control plane); demo.py and setup_lab.sh call it
# over SSH. It listens on two NodePorts of the robot VM:
#   ZENOH_PRIVATE_PORT (31447)  tcp, for peers on the private network (the overflow VM)
#   ZENOH_TLS_PORT (31448)      tls, opened to CorpNet; admits only peers holding a
#                               certificate from this cluster's CA
# and on the in-cluster Service zenoh-router.xavier-zenoh:7447 for pods here. Every peer
# identity comes from this cluster's CA, so a lab cluster's router and a lab machine
# serving as this cluster's overflow can use the hub at the same time.
#
#   zenoh_hub.sh install        install or update the router (idempotent)
#   zenoh_hub.sh issue NAME     write a tar of ca.pem, cert.pem, key.pem for a peer to stdout
#   zenoh_hub.sh probe NAME     ask for zenoh://NAME from a pod in this cluster
set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

HUB_NAMESPACE="xavier-zenoh"
HUB_SECRET="zenoh-router-tls"
HUB_CONNECT="tcp/zenoh-router.${HUB_NAMESPACE}.svc.cluster.local:7447"
ZENOH_PRIVATE_PORT="${ZENOH_PRIVATE_PORT:-31447}"
ZENOH_TLS_PORT="${ZENOH_TLS_PORT:-31448}"

cluster_ca() {
  kubectl get secret -n "${CONTROLLER_NAMESPACE}" xavier-offload-ca -o jsonpath='{.data.ca\.crt}' | base64 -d
}

install_hub() {
  kubectl create namespace "${HUB_NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f - > /dev/null
  local current reissue=false
  current="$(kubectl get secret -n "${HUB_NAMESPACE}" "${HUB_SECRET}" -o jsonpath='{.data.ca\.pem}' 2> /dev/null | base64 -d || true)"
  # an identity from another CA (an earlier version issued it from a lab cluster's) is replaced
  if [[ "${current}" != "$(cluster_ca)" ]]; then
    local tmp
    tmp="$(mktemp -d)"
    "${HARDWARE_DIR}/scripts/issue_tls_identity.sh" --out "${tmp}" --name zenoh-hub \
      --ip "${ROBOTS_PUBLIC_IP}" --ip "${ROBOTS_PRIVATE_IP}" > /dev/null
    kubectl create secret generic "${HUB_SECRET}" -n "${HUB_NAMESPACE}" \
      --from-file=ca.pem="${tmp}/ca.pem" --from-file=cert.pem="${tmp}/cert.pem" --from-file=key.pem="${tmp}/key.pem" \
      --dry-run=client -o yaml | kubectl apply -f - > /dev/null
    rm -rf "${tmp}"
    reissue=true
    info "zenoh hub: identity from this cluster's CA for ${ROBOTS_PUBLIC_IP}"
  fi
  helm upgrade --install zenoh-router "${EXAMPLE_DIR}/charts/zenoh-router" -n "${HUB_NAMESPACE}" \
    --set 'listen={tcp/0.0.0.0:7447,tls/0.0.0.0:7448}' \
    --set tls.secretName="${HUB_SECRET}" --set service.type=NodePort \
    --set 'service.ports[0].name=tcp' --set service.ports[0].port=7447 --set service.ports[0].nodePort="${ZENOH_PRIVATE_PORT}" \
    --set 'service.ports[1].name=tls' --set service.ports[1].port=7448 --set service.ports[1].nodePort="${ZENOH_TLS_PORT}" \
    --set 'nodeSelector.demo\.xavier/role=robots' > /dev/null
  # the router reads its certificate at start
  [[ "${reissue}" == true ]] && kubectl rollout restart deployment/zenoh-router -n "${HUB_NAMESPACE}" > /dev/null
  kubectl rollout status deployment/zenoh-router -n "${HUB_NAMESPACE}" --timeout=180s > /dev/null
  info "zenoh hub: tls ${ROBOTS_PUBLIC_IP}:${ZENOH_TLS_PORT}, tcp ${ROBOTS_PRIVATE_IP}:${ZENOH_PRIVATE_PORT}, in cluster ${HUB_CONNECT}"
}

issue_peer() {  # issue_peer NAME: tar of the identity on stdout, nothing else
  local tmp
  tmp="$(mktemp -d)"
  "${HARDWARE_DIR}/scripts/issue_tls_identity.sh" --out "${tmp}" --name "$1" --workload-namespace "${NAMESPACE}" > /dev/null
  tar -C "${tmp}" -cf - ca.pem cert.pem key.pem
  rm -rf "${tmp}"
}

probe() {  # probe NAME: a pod here asks for zenoh://NAME through the hub
  local name="${1#zenoh://}"
  kubectl create namespace "${NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f - > /dev/null
  kubectl delete pod zenoh-probe -n "${NAMESPACE}" --ignore-not-found > /dev/null
  kubectl run zenoh-probe -n "${NAMESPACE}" --rm -i --restart=Never --quiet \
    --image="${WORKLOAD_IMAGE}" --image-pull-policy=Never \
    --overrides='{"spec": {"nodeSelector": {"demo.xavier/role": "offload"}}}' \
    --env="REMOTER_ZENOH_CONNECT=${HUB_CONNECT}" --command -- /opt/lerobot/.venv/bin/python -c \
    "import sys; from remoter import msgzenoh; sys.exit(0 if msgzenoh.ping('${name}', timeout=10) else 1)"
}

main() {
  case "${1:-}" in
    install) install_hub ;;
    issue) [[ -n "${2:-}" ]] || die "usage: zenoh_hub.sh issue NAME"; issue_peer "$2" ;;
    probe) [[ -n "${2:-}" ]] || die "usage: zenoh_hub.sh probe NAME"; probe "$2" ;;
    *) die "usage: zenoh_hub.sh install | issue NAME | probe NAME" ;;
  esac
}

main "$@"; exit $?  # exit before reading further: the file may change while it runs
