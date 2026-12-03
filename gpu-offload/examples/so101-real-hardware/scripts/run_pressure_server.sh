#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Serve a mutable JSON pressure metric on this host (remoter.batching.metrics_server)
# so a batched stage pointed at it through offload.batched.pressureUrl cascades
# session loads while the metric is above offload.batched.pressureMax. The same
# script updates the metric to simulate an overloaded or relieved server.
# cspell:ignore nohup

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
readonly SCRIPT_DIR
# shellcheck source=common.sh
source "${SCRIPT_DIR}/common.sh"

usage() {
  cat <<'USAGE'
Usage: run_pressure_server.sh [OPTIONS]

Options:
  --port PORT          TCP port to serve on (default: 30003)
  --advertise HOST     Address the stage uses to reach this host (default: first host IP)
  --initial JSON       Initial metrics object (default: {"pressure": 0.0})
  --set JSON           PUT this JSON object to the running server and exit
  --stop               Stop the server
  -h, --help           Show this help

Prints the metric URL, for example http://192.168.1.20:30003/, to pass as
offload.batched.pressureUrl. Push the stage into overload and back with:

  ./scripts/run_pressure_server.sh --set '{"pressure": 0.95}'
  ./scripts/run_pressure_server.sh --set '{"pressure": 0.1}'
USAGE
}

# First routable IPv4 address of this host; hostname -I is not available everywhere.
host_address() {
  local address=""
  address="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  if [[ -z "${address}" ]] && command -v ip >/dev/null; then
    address="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i <= NF; i++) if ($i == "src") print $(i + 1)}' | head -1 || true)"
  fi
  printf '%s\n' "${address}"
}

main() {
  local port=30003
  local advertise=""
  local initial='{"pressure": 0.0}'
  local set_json=""
  local stop=false

  while (( $# > 0 )); do
    case "$1" in
      --port) require_value "$1" "${2:-}"; port="$2"; shift 2 ;;
      --advertise) require_value "$1" "${2:-}"; advertise="$2"; shift 2 ;;
      --initial) require_value "$1" "${2:-}"; initial="$2"; shift 2 ;;
      --set) require_value "$1" "${2:-}"; set_json="$2"; shift 2 ;;
      --stop) stop=true; shift ;;
      -h|--help) usage; return 0 ;;
      *) die "unknown option: $1" ;;
    esac
  done

  require_positive_integer --port "${port}"
  local run_dir="${TMPDIR:-/tmp}"
  local pid_file="${run_dir}/lerobot-pressure-server-${port}.pid"
  local log_file="${run_dir}/lerobot-pressure-server-${port}.log"

  if [[ "${stop}" == true ]]; then
    if [[ -f "${pid_file}" ]]; then
      kill "$(cat "${pid_file}")" 2>/dev/null || true
      rm -f "${pid_file}"
    fi
    return 0
  fi
  if [[ -n "${set_json}" ]]; then
    require_command curl
    # pinning-ignore: a request to the local listener, not a download
    curl -fsS -X PUT -H 'Content-Type: application/json' -d "${set_json}" "http://127.0.0.1:${port}/"
    echo
    return 0
  fi

  require_command python3
  require_command curl
  if [[ -z "${advertise}" ]]; then
    advertise="$(host_address)"
    [[ -n "${advertise}" ]] || die "could not determine the host address; pass --advertise"
  fi

  if [[ -f "${pid_file}" ]] && kill -0 "$(cat "${pid_file}")" 2>/dev/null; then
    printf 'http://%s:%s/\n' "${advertise}" "${port}"
    return 0
  fi
  # stdlib-only module, so it runs as a plain script on a host without the runtime installed
  nohup python3 "${SCRIPT_DIR}/../../../runtime/remoter/batching/metrics_server.py" \
    --port "${port}" --initial "${initial}" >"${log_file}" 2>&1 &
  echo $! > "${pid_file}"

  # wait for the listener rather than trusting the process state
  local attempt
  for attempt in $(seq 1 20); do
    # pinning-ignore: a probe of the local listener, not a download
    if curl -fsS "http://127.0.0.1:${port}/" >/dev/null 2>&1; then
      printf 'http://%s:%s/\n' "${advertise}" "${port}"
      return 0
    fi
    sleep 0.5
  done
  tail -20 "${log_file}" >&2 || true
  die "pressure server did not start on port ${port} (attempt ${attempt})"
}

main "$@"
