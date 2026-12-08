#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Put an overflow server on a Docker host: copy the workload image, the checkpoint
# directory, the launcher, and a TLS identity over SSH, then start the server there.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
readonly SCRIPT_DIR
HARDWARE_SCRIPTS="$(cd "${SCRIPT_DIR}/../../so101-real-hardware/scripts" && pwd -P)"
readonly HARDWARE_SCRIPTS

usage() {
  cat <<'USAGE'
Usage: ship_overflow_server.sh --host USER@HOST --policy DIR --remote-class PATH [OPTIONS] [-- run_overflow_server.sh args]

Options:
  --host USER@HOST       SSH destination of the overflow host (needs Docker with the NVIDIA runtime)
  --ssh-opts "OPTS"      Extra ssh/scp options, e.g. "-i ~/.ssh/id_ed25519 -o IdentitiesOnly=yes"
  --image IMAGE          Workload image to ship (default: lerobot-so101:groot); a *-compat variant for hosts
                         whose driver predates the image's CUDA, see Dockerfile.cuda-compat
  --policy DIR           Checkpoint directory on this host; copied to ~/<basename> on the overflow host
  --remote-class PATH    Policy class, e.g. lerobot.policies.smolvla.modeling_smolvla/SmolVLAPolicy
  --tls-dir DIR          Identity from issue_tls_identity.sh for the overflow host's address (default: none)
  --advertise HOST       Address clients use to reach the overflow host (default: the --host address)
  --port PORT            Listening port (default: 30002)
  --skip-image           Do not copy the image (already loaded there)
  -h, --help             Show this help

Arguments after -- go to run_overflow_server.sh on the overflow host, for example
--policy-config-overrides '{"vlm_model_name": "/policy/base"}'.
USAGE
}

die() { echo "error: $*" >&2; exit 1; }

main() {
  local host="" ssh_opts="" image="lerobot-so101:groot" policy="" remote_class="" tls_dir="" advertise="" port=30002 skip_image=false
  local -a extra=()
  while (( $# > 0 )); do
    case "$1" in
      --host) host="$2"; shift 2 ;;
      --ssh-opts) ssh_opts="$2"; shift 2 ;;
      --image) image="$2"; shift 2 ;;
      --policy) policy="$2"; shift 2 ;;
      --remote-class) remote_class="$2"; shift 2 ;;
      --tls-dir) tls_dir="$2"; shift 2 ;;
      --advertise) advertise="$2"; shift 2 ;;
      --port) port="$2"; shift 2 ;;
      --skip-image) skip_image=true; shift ;;
      --) shift; extra=("$@"); break ;;
      -h|--help) usage; return 0 ;;
      *) die "unknown option: $1" ;;
    esac
  done
  [[ -n "${host}" && -n "${policy}" && -n "${remote_class}" ]] || { usage; die "--host, --policy and --remote-class are required"; }
  [[ -d "${policy}" ]] || die "policy directory not found: ${policy}"
  [[ -z "${tls_dir}" || -d "${tls_dir}" ]] || die "tls directory not found: ${tls_dir}"
  [[ -n "${advertise}" ]] || advertise="${host#*@}"

  # shellcheck disable=SC2206
  local -a ssh=(ssh ${ssh_opts} -o BatchMode=yes "${host}")
  # shellcheck disable=SC2206
  local -a scp=(scp -q ${ssh_opts} -o BatchMode=yes)
  local policy_name tls_name
  policy_name="$(basename "${policy}")"
  tls_name="$(basename "${tls_dir:-none}")"

  echo "preparing ${host}" >&2
  "${ssh[@]}" "mkdir -p ~/so101/scripts ~/${policy_name}" </dev/null
  "${scp[@]}" "${HARDWARE_SCRIPTS}/run_overflow_server.sh" "${HARDWARE_SCRIPTS}/common.sh" "${host}:~/so101/scripts/"
  echo "copying checkpoint ${policy} (${policy_name})" >&2
  "${scp[@]}" -r "${policy}/." "${host}:~/${policy_name}/"
  local -a tls_args=()
  if [[ -n "${tls_dir}" ]]; then
    "${ssh[@]}" "mkdir -p ~/so101/${tls_name}" </dev/null
    "${scp[@]}" "${tls_dir}"/*.pem "${host}:~/so101/${tls_name}/"
    # shellcheck disable=SC2088  # expanded by the remote shell
    tls_args=(--tls-dir "~/so101/${tls_name}")
  fi
  if [[ "${skip_image}" != true ]]; then
    echo "shipping image ${image} (this is the slow part)" >&2
    docker save "${image}" | "${ssh[@]}" "docker load"
  fi
  echo "starting the overflow server on ${advertise}:${port}" >&2
  "${ssh[@]}" "cd ~/so101 && ./scripts/run_overflow_server.sh --image '${image}' --policy ~/${policy_name} --remote-class '${remote_class}' --advertise '${advertise}' --port '${port}' ${tls_args[*]} $(printf '%q ' "${extra[@]+"${extra[@]}"}")" </dev/null
}

main "$@"; exit $?  # exit before reading further: the file may change while it runs
