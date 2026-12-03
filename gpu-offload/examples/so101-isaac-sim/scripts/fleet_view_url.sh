#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Print the browser view address of a sim-fleet release: the node the fleet pod runs on
# plus the view Service's NodePort. The NodePort answers on every address of that node,
# so pass the one your network reaches as NODE_ADDRESS if it is not the node's
# Kubernetes address (a lab-facing interface, for instance).
set -euo pipefail
release="${1:-so101-fleet}"
namespace="${NAMESPACE:-lerobot}"
pod="$(kubectl get pods -n "${namespace}" -l "app.kubernetes.io/instance=${release},app.kubernetes.io/component=fleet" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
[[ -n "${pod}" ]] || { echo "no fleet pod for release ${release} in ${namespace}" >&2; exit 1; }
node="$(kubectl get pod -n "${namespace}" "${pod}" -o jsonpath='{.spec.nodeName}')"
port="$(kubectl get svc -n "${namespace}" -l "app.kubernetes.io/instance=${release}" -o jsonpath='{.items[?(@.spec.type=="NodePort")].spec.ports[0].nodePort}')"
if [[ -n "${NODE_ADDRESS:-}" ]]; then
  addresses=("${NODE_ADDRESS}")
else
  mapfile -t addresses < <(kubectl get node "${node}" -o jsonpath='{range .status.addresses[?(@.type=="ExternalIP")]}{.address}{"\n"}{end}{range .status.addresses[?(@.type=="InternalIP")]}{.address}{"\n"}{end}')
fi
for address in "${addresses[@]}"; do
  echo "http://${address}:${port}/"
done
echo "(pod ${pod} on node ${node}; set NODE_ADDRESS=<ip> for another interface of that node)" >&2
