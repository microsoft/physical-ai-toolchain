#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Show where every robot's session landed, what the server's cap did, the fleet's
# latest progress, and the browser address. Safe to run any time during a demo.
set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

main() {
  local job="job/${RELEASE}-sim-fleet"
  local server="deploy/${RELEASE}-sim-fleet-remote-server-gpu"

  echo
  echo "Sessions per server, from the fleet:"
  echo "  \$ kubectl logs -n ${NAMESPACE} ${job} | grep '\[fleet\] server '"
  kubectl logs -n "${NAMESPACE}" "${job}" 2> /dev/null | grep '\[fleet\] server ' | sed 's/^/    /' || echo "    (fleet not started)"

  echo
  echo "The in-cluster server accepting ${MAX_SESSIONS} and turning the rest away:"
  echo "  \$ kubectl logs -n ${NAMESPACE} ${server} | grep -E 'live on this server|cascading'"
  kubectl logs -n "${NAMESPACE}" "${server}" 2> /dev/null | grep -v '^INFO:' | grep -E 'live on this server|cascading' | sed 's/^/    /' || echo "    (server not started)"

  local cluster overflow
  cluster="$(kubectl logs -n "${NAMESPACE}" "${job}" 2> /dev/null | grep '\[fleet\] server ' | grep -v "${OVERFLOW_HOST}" | grep -o 'robots \[.*\]' | tr -cd '0-9,' | tr ',' '\n' | grep -c . || true)"
  overflow="$(kubectl logs -n "${NAMESPACE}" "${job}" 2> /dev/null | grep '\[fleet\] server ' | grep "${OVERFLOW_HOST}" | grep -o 'robots \[.*\]' | tr -cd '0-9,' | tr ',' '\n' | grep -c . || true)"
  echo
  echo "  => ${cluster} robot(s) on the cluster server, ${overflow} on the overflow (${OVERFLOW_ADDRESS})"

  echo
  echo "Sessions the overflow server holds:"
  echo "  \$ ssh ${OVERFLOW_SSH:-overflow} docker logs ${OVERFLOW_CONTAINER} 2>&1 | grep 'live on this server'"
  on overflow "docker logs ${OVERFLOW_CONTAINER} 2>&1 | grep -v '^INFO:' | grep 'live on this server' | tail -3" 2> /dev/null | sed 's/^/    /' || true

  echo
  echo "Fleet progress (every 10 s; task success = cubes lifted / episodes):"
  echo "  \$ kubectl logs -n ${NAMESPACE} -f ${job} | grep '\[fleet\] t='"
  kubectl logs -n "${NAMESPACE}" "${job}" 2> /dev/null | grep '\[fleet\] t=' | tail -2 | sed 's/^/    /' || true

  echo
  echo "Browser view (no authentication; python demo.py view shows every robot in one tab):"
  echo "    http://${ROBOTS_PUBLIC_IP}:${VIEW_NODE_PORT}/"
  echo
}

main "$@"; exit $?  # exit before reading further: the file may change while it runs
