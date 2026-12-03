#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Set the pressure metric the orchestrated edge servers report (the xavier-pressure
# service that setup_orchestrator.sh runs: remoter.batching.metrics_server). The
# orchestrator moves one robot off an edge server whose pressure stays at or above
# 0.85 for its trigger window, and brings it back once it stays at or below 0.5.
set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

PRESSURE_SERVICE="xavier-pressure"
PRESSURE_PORT=30003

usage() {
  cat << USAGE
Usage: pressure.sh set VALUE | show | oscillate [LOW HIGH PERIOD_S COUNT]

  set VALUE      e.g. 0.95 (moves a robot out once held), 0.2 (lets it come back)
  show           the current value
  oscillate      flip between LOW and HIGH every PERIOD_S seconds, COUNT times
                 (default 0.8 0.9 10 12): never held for a window, so nothing moves
USAGE
}

request() {  # request METHOD [JSON]: against the metric server, from inside its pod
  kubectl exec -n "${NAMESPACE}" "deploy/${PRESSURE_SERVICE}" -- python -c '
import sys, urllib.request
method, body = sys.argv[1], (sys.argv[2].encode() if len(sys.argv) > 2 else None)
request = urllib.request.Request(f"http://127.0.0.1:{sys.argv[3]}/", data=body, method=method)
print(urllib.request.urlopen(request, timeout=5).read().decode())
' "$1" "${2:-}" "${PRESSURE_PORT}"
}

set_value() {
  [[ "$1" =~ ^[0-9]*\.?[0-9]+$ ]] || die "pressure must be a number, got $1"
  echo "$(date +%T) pressure $(request PUT "{\"pressure\": $1}")"
}

main() {
  case "${1:-}" in
    set) [[ $# -eq 2 ]] || { usage; exit 2; }; set_value "$2" ;;
    show) request GET ;;
    oscillate)
      local low="${2:-0.8}" high="${3:-0.9}" period="${4:-10}" count="${5:-12}" i
      for (( i = 0; i < count; i++ )); do
        if (( i % 2 )); then set_value "${high}"; else set_value "${low}"; fi
        sleep "${period}"
      done
      ;;
    -h|--help|"") usage ;;
    *) usage; exit 2 ;;
  esac
}

main "$@"; exit $?  # exit before reading further: the file may change while it runs
