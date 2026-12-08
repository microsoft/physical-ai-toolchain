#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Where each robot of the one-pod-per-robot layout landed, what the server replicas
# did (or, with --orchestrated robots, the servers the orchestrator runs), the
# robots' progress, and their browser views.
set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

fleet_server_line() {  # fleet_server_line RELEASE: the robot's last "[fleet] server ..." line
  kubectl logs -n "${NAMESPACE}" "job/$1-sim-fleet" 2> /dev/null | grep '\[fleet\] server ' | tail -1 || true
}

show_replicas() {  # show_replicas RELEASE...: the controller's replicas and their cascade
  local server="${ROBOT_RELEASE_PREFIX}-0-sim-fleet-remote-server-gpu"
  echo
  echo "Server replicas (pod: address):"
  echo "  \$ kubectl get pods -n ${NAMESPACE} -l app=${server} -o wide"
  kubectl get pods -n "${NAMESPACE}" -l "app=${server}" \
    -o jsonpath='{range .items[*]}    {.metadata.name}: {.status.podIP} on {.spec.nodeName}{"\n"}{end}'

  echo
  echo "Where each robot's session landed:"
  local release line on_overflow=0 on_cluster=0
  for release in "$@"; do
    line="$(fleet_server_line "${release}")"
    echo "    ${release}: ${line:-(no session yet)}"
    if [[ "${line}" == *"${OVERFLOW_HOST}"* ]]; then
      on_overflow=$(( on_overflow + 1 ))
    elif [[ -n "${line}" ]]; then
      on_cluster=$(( on_cluster + 1 ))
    fi
  done
  echo "  => ${on_cluster} robot(s) on the offload node's replicas, ${on_overflow} on the overflow (${OVERFLOW_ADDRESS})"

  echo
  echo "The replicas taking one session each and passing the rest on:"
  echo "  \$ kubectl logs -n ${NAMESPACE} -l app=${server} --prefix | grep -E 'live on this server|cascading'"
  kubectl logs -n "${NAMESPACE}" -l "app=${server}" --prefix --tail=-1 2> /dev/null \
    | grep -v '\] INFO:' | grep -E 'live on this server|cascading' | sed 's/^/    /' || true
}

show_orchestrated() {  # show_orchestrated RELEASE...: the orchestrator's servers and where robots landed
  local release
  local -a rows=()
  for release in "$@"; do
    rows+=("${release}"$'\t'"$(fleet_server_line "${release}")")
  done
  echo
  echo "Servers the orchestrator runs (target, sessions/limit, GPU memory, location):"
  echo "  \$ kubectl exec -n ${CONTROLLER_NAMESPACE} deploy/${ORCHESTRATOR_DEPLOYMENT} -- ... GET http://127.0.0.1:8080/status"
  python3 - "$(orchestrator_status)" "${rows[@]}" << 'PY'
import collections, json, sys

status = json.loads(sys.argv[1] or "{}")
limits = {target["name"]: target["maxSessions"] for target in status.get("targets", [])}
servers = status.get("servers", [])
if not servers:
    print("    (the orchestrator runs no servers, or did not answer)")
for server in servers:
    gpus = ", ".join(f"{g['memory_used_mib']}/{g['memory_total_mib']} MiB" for g in server.get("gpus", [])) or "-"
    sessions = f"{server['sessions']}/{limits.get(server['target'], '?')}"
    print(f"    {server['name']:20} {server['target']:16} {sessions:5} {gpus:18} {server['location'] or '(starting)'}")

# the fleet names a tcp server by host:port and a zenoh server by its full location
targets = {}
for server in servers:
    location = server.get("location") or ""
    targets[location] = targets[location.removeprefix("tcp://")] = server["target"]
counts = collections.Counter()
print()
print("Where each robot's session landed:")
for row in sys.argv[2:]:
    release, _, line = row.partition("\t")
    address = line.split("[fleet] server ", 1)[-1].rsplit(": robots", 1)[0] if line else ""
    target = targets.get(address, "?") if address else ""
    if target:
        counts[target] += 1
    print(f"    {release}: {line or '(no session yet)'}" + (f"  [{target}]" if target else ""))
print("  => " + (", ".join(f"{n} robot(s) on {t}" for t, n in sorted(counts.items())) or "no sessions yet"))
PY
}

main() {
  local -a releases
  mapfile -t releases < <(helm list -n "${NAMESPACE}" -q -f "^${ROBOT_RELEASE_PREFIX}-" 2> /dev/null | sort -V)
  (( ${#releases[@]} > 0 )) || { echo "no robot releases running"; return 0; }

  if helm get values "${releases[0]}" -n "${NAMESPACE}" -o json 2> /dev/null | grep -q '"placement":"orchestrated"'; then
    show_orchestrated "${releases[@]}"
  else
    show_replicas "${releases[@]}"
  fi

  echo
  echo "Progress per robot (task success = cubes lifted / episodes):"
  local release line
  for release in "${releases[@]}"; do
    line="$(kubectl logs -n "${NAMESPACE}" "job/${release}-sim-fleet" 2> /dev/null | grep '\[fleet\] t=' | tail -1 || true)"
    echo "    ${release}: ${line:-(not started)}"
  done

  echo
  echo "Browser views, one per robot (no authentication):"
  local i=0
  for release in "${releases[@]}"; do
    echo "    ${release}: http://${ROBOTS_PUBLIC_IP}:$(( VIEW_NODE_PORT + i ))/"
    i=$(( i + 1 ))
  done
  echo
}

main "$@"; exit $?  # exit before reading further: the file may change while it runs
