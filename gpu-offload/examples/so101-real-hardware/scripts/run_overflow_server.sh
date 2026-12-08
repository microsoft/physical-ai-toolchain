#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Run a standalone batched policy server outside the Kubernetes cluster.
#
# A stage inside the cluster cascades session loads here once its replicas are
# at offload.batched.maxSessions, so this stands in for a cloud GPU. The server
# runs the same image as the in-cluster stage, speaks plaintext RPC unless a TLS
# identity is given, and prints the host:port endpoint to pass as
# offload.batched.overflowServers.
# cspell:ignore REMOTERHOST

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
readonly SCRIPT_DIR
# shellcheck source=common.sh
source "${SCRIPT_DIR}/common.sh"

usage() {
  cat <<'EOF'
Usage: run_overflow_server.sh [OPTIONS]

Options:
  --image IMAGE          LeRobot image to run (default: lerobot-so101:<pinned version>)
  --policy PATH          Policy directory on this host (default: hostPaths.policy chart default)
  --port PORT            TCP port to listen on (default: 30002)
  --advertise HOST       Address clients use to reach this host (default: first host IP)
  --remote-class PATH    Policy class the clients offload (default: ACTPolicy)
  --max-sessions N       Sessions this server hosts before it refuses loads; 0 = unlimited
  --max-batch N          Requests merged into one forward pass (default: 8); lower it on small GPUs
  --policy-config-overrides JSON
                         Checkpoint config fields to set before loading, e.g.
                         '{"model_params_fp32": false, "n_action_steps": 16}' for GR00T on a 12 GB GPU
  --preprocessor-overrides JSON
                         Processor step fields keyed by registry name, e.g.
                         '{"groot_n1_7_vlm_encode_v1": {"model_name": "/policy/base/processor"}}'
  --policy-dtype DTYPE   Cast the loaded policy's parameters, e.g. bfloat16 to fit GR00T N1.7-3B in 12 GB
  --cuda-compat DIR      Host directory of NVIDIA's CUDA forward-compatibility libraries (for example
                         /usr/local/cuda-13.0/compat from the cuda-compat-13-0 package) when the host
                         driver is older than the CUDA the image's torch was built for, as on Azure vGPU VMs
  --tls-dir DIR          Directory with ca.pem, cert.pem, key.pem from issue_tls_identity.sh;
                         enables mutual TLS so only clients holding a certificate from the
                         same CA can connect, and the stage's redirected clients trust this server
  --zenoh-name NAME      Also serve as zenoh://NAME through a Zenoh router (needs --zenoh-connect and --tls-dir);
                         clients then need no route to this host, only to a router
  --zenoh-connect EPS    Comma-separated Zenoh router endpoints to connect out to, e.g. tcp/10.0.0.4:31447
  --zenoh-tls-dir DIR    ca.pem, cert.pem, key.pem for tls/ router endpoints: the router must present a
                         certificate from ca.pem and admits this server by its own
  --no-tcp               Serve only over Zenoh: no TCP listener, no inbound port at all
  --name NAME            Container name (default: lerobot-overflow-server)
  --metrics-port PORT    Serve the server's sessions and GPU state as JSON on this host port
                         (remoter.serverstats), for the orchestrator's Docker agent
  --label KEY=VALUE      Add a container label; repeatable (the agent tags its servers)
  --idle-exit-s SECONDS  Exit once the server has had no session for this long (REMOTER_IDLE_EXIT_S);
                         the container stays, exited, until it is removed

REMOTER_ADMIN_TOKEN in the environment is passed into the container: the server
then takes move marks for its client connections on the --metrics-port endpoint
from holders of the token (the orchestrator's Docker agent sets it).
  --stop                 Stop and remove the container
  -h, --help             Show this help

The server needs the NVIDIA container runtime (docker --gpus all). It prints
the endpoint on success, for example:

  ./scripts/run_overflow_server.sh --policy /opt/lerobot/policies/pi05 \
    --remote-class lerobot.policies.pi05.modeling_pi05/PI05Policy
  192.168.1.20:30002
EOF
}

# First routable IPv4 address of this host; hostname -I is not available everywhere.
host_address() {
  local address=""
  address="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  if [[ -z "${address}" ]] && command -v ip >/dev/null; then
    address="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i <= NF; i++) if ($i == "src") print $(i + 1)}' | head -1 || true)"
  fi
  if [[ -z "${address}" ]]; then
    address="$(python3 -c 'import socket; s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("1.1.1.1", 80)); print(s.getsockname()[0])' 2>/dev/null || true)"
  fi
  printf '%s\n' "${address}"
}

main() {
  local image=""
  local policy="/opt/lerobot/policies/act_so101"
  local port=30002
  local advertise=""
  local remote_class="lerobot.policies.act.modeling_act/ACTPolicy"
  local max_sessions=0
  local max_batch=8
  local policy_config_overrides="" preprocessor_overrides="" policy_dtype=""
  local tls_dir=""
  local cuda_compat=""
  local name="lerobot-overflow-server"
  local zenoh_name="" zenoh_connect="" zenoh_tls_dir="" use_tcp=true
  local metrics_port="" idle_exit_s="" labels=()
  local stop=false

  while (( $# > 0 )); do
    case "$1" in
      --image) require_value "$1" "${2:-}"; image="$2"; shift 2 ;;
      --policy) require_value "$1" "${2:-}"; policy="$2"; shift 2 ;;
      --port) require_value "$1" "${2:-}"; port="$2"; shift 2 ;;
      --advertise) require_value "$1" "${2:-}"; advertise="$2"; shift 2 ;;
      --remote-class) require_value "$1" "${2:-}"; remote_class="$2"; shift 2 ;;
      --max-sessions) require_value "$1" "${2:-}"; max_sessions="$2"; shift 2 ;;
      --max-batch) require_value "$1" "${2:-}"; max_batch="$2"; shift 2 ;;
      --policy-config-overrides) require_value "$1" "${2:-}"; policy_config_overrides="$2"; shift 2 ;;
      --preprocessor-overrides) require_value "$1" "${2:-}"; preprocessor_overrides="$2"; shift 2 ;;
      --policy-dtype) require_value "$1" "${2:-}"; policy_dtype="$2"; shift 2 ;;
      --cuda-compat) require_value "$1" "${2:-}"; cuda_compat="$2"; shift 2 ;;
      --tls-dir) require_value "$1" "${2:-}"; tls_dir="$2"; shift 2 ;;
      --name) require_value "$1" "${2:-}"; name="$2"; shift 2 ;;
      --zenoh-name) require_value "$1" "${2:-}"; zenoh_name="$2"; shift 2 ;;
      --zenoh-connect) require_value "$1" "${2:-}"; zenoh_connect="$2"; shift 2 ;;
      --zenoh-tls-dir) require_value "$1" "${2:-}"; zenoh_tls_dir="$2"; shift 2 ;;
      --no-tcp) use_tcp=false; shift ;;
      --metrics-port) require_value "$1" "${2:-}"; metrics_port="$2"; shift 2 ;;
      --label) require_value "$1" "${2:-}"; labels+=(--label "$2"); shift 2 ;;
      --idle-exit-s) require_value "$1" "${2:-}"; idle_exit_s="$2"; shift 2 ;;
      --stop) stop=true; shift ;;
      -h|--help) usage; return 0 ;;
      *) die "unknown option: $1" ;;
    esac
  done

  require_command docker
  if [[ "${stop}" == true ]]; then
    docker rm -f "${name}" >/dev/null 2>&1 || true
    return 0
  fi

  [[ -z "${image}" ]] && image="lerobot-so101:$(pinned_version)"
  [[ -d "${policy}" ]] || die "policy directory not found: ${policy}"
  require_positive_integer --port "${port}"
  [[ "${max_sessions}" =~ ^[0-9]+$ ]] || die "--max-sessions must be a non-negative integer"
  require_positive_integer --max-batch "${max_batch}"
  [[ -z "${metrics_port}" ]] || require_positive_integer --metrics-port "${metrics_port}"
  [[ -z "${idle_exit_s}" ]] || require_positive_integer --idle-exit-s "${idle_exit_s}"
  local compat_mounts=()
  if [[ -n "${cuda_compat}" ]]; then
    [[ -f "${cuda_compat}/libcuda.so.1" ]] || die "--cuda-compat must point at a directory containing libcuda.so.1"
    compat_mounts=(-v "${cuda_compat}:/usr/local/cuda/compat:ro" -e LD_LIBRARY_PATH=/usr/local/cuda/compat)
  fi
  local tls_mounts=()
  local tls_setting="false"
  if [[ -n "${tls_dir}" ]]; then
    tls_dir="$(cd "${tls_dir}" && pwd -P)"
    local file
    for file in ca.pem cert.pem key.pem; do
      [[ -f "${tls_dir}/${file}" ]] || die "--tls-dir must contain ${file} (see issue_tls_identity.sh)"
    done
    tls_mounts=(
      -v "${tls_dir}:/tls:ro"
      -e REMOTER_TLS_CA=/tls/ca.pem
      -e REMOTER_TLS_CERT=/tls/cert.pem
      -e REMOTER_TLS_KEY=/tls/key.pem
    )
    tls_setting="true"
  fi
  if [[ -n "${zenoh_name}" && -z "${zenoh_connect}" ]]; then
    die "--zenoh-name needs --zenoh-connect (the router to reach clients through)"
  fi
  if [[ -n "${zenoh_name}" && -z "${tls_dir}" ]]; then
    # frames cross the router, so each connection's key is agreed with this identity
    die "--zenoh-name needs --tls-dir: Zenoh connections are encrypted end to end with keys signed by the TLS identity"
  fi
  [[ "${use_tcp}" == true || -n "${zenoh_name}" ]] || die "--no-tcp needs --zenoh-name"
  local zenoh_mounts=() zenoh_tls_env=""
  if [[ -n "${zenoh_tls_dir}" ]]; then
    zenoh_tls_dir="$(cd "${zenoh_tls_dir}" && pwd -P)"
    local file
    for file in ca.pem cert.pem key.pem; do
      [[ -f "${zenoh_tls_dir}/${file}" ]] || die "--zenoh-tls-dir must contain ${file}"
    done
    zenoh_mounts=(-v "${zenoh_tls_dir}:/zenoh-tls:ro")
    zenoh_tls_env=/zenoh-tls
  fi
  if [[ -z "${advertise}" ]]; then
    advertise="$(host_address)"
    [[ -n "${advertise}" ]] || die "could not determine the host address; pass --advertise"
  fi

  # Standalone servers read remote.yaml themselves: no controller rewrites it, so the
  # callable allowlists and stubs must match what the chart renders for the stage.
  local config_dir
  config_dir="$(mktemp -d --suffix=-overflow-server)"
  cat > "${config_dir}/remote.yaml" <<EOF
tls: ${tls_setting}
encryption: false
host: 0.0.0.0
port: ${port}
remoteclasses:
  - "${remote_class}":
      servercallablemethods:
        - select_action
        - predict_action_chunk
        - reset
        - to
        - eval
        - get_batching_stats
  - "remoter.adapters.lerobot_raw_observation/RawObservationSyncInferenceEngine":
      servercallablemethods:
        - __init__
        - start
        - reset
        - get_action
        - get_action_chunk
        - stop
      noremotefuncs:
        - notify_observation
  # the LeRobot-free client surface (simulators), same mapping the chart registers for externalClients
  - "remoter.adapters.lerobot_stubs/PolicyStub":
      servercallablemethods:
        - select_action
        - predict_action_chunk
        - reset
        - to
        - eval
        - get_batching_stats
  - "remoter.adapters.lerobot_stubs/RawObservationEngineStub":
      servercallablemethods:
        - __init__
        - start
        - reset
        - get_action
        - get_action_chunk
        - stop
      noremotefuncs:
        - notify_observation
remotefuncs:
  - "lerobot.rollout.context//_load_pretrained_policy": {}
  - "remoter.adapters.lerobot_raw_observation//load_pretrained_policy": {}
  - "remoter.adapters.lerobot_stubs//load_pretrained_policy_from_path": {}
  - "remoter.adapters.lerobot_stubs//action_feature_names": {}
stubs:
  "${remote_class}": "remoter.adapters.lerobot/BatchedPolicy"
  "lerobot.rollout.context//_load_pretrained_policy": "remoter.adapters.lerobot//load_batched_policy"
  "remoter.adapters.lerobot_raw_observation//load_pretrained_policy": "remoter.adapters.lerobot//load_batched_policy"
  "remoter.adapters.lerobot_stubs/PolicyStub": "remoter.adapters.lerobot/BatchedPolicy"
  "remoter.adapters.lerobot_stubs/RawObservationEngineStub": "remoter.adapters.lerobot_raw_observation/RawObservationSyncInferenceEngine"
  "remoter.adapters.lerobot_stubs//load_pretrained_policy_from_path": "remoter.adapters.lerobot//load_batched_policy_from_path"
  "remoter.adapters.lerobot_stubs//action_feature_names": "remoter.adapters.lerobot_raw_observation//action_feature_names"
EOF

  docker rm -f "${name}" >/dev/null 2>&1 || true
  docker run -d --name "${name}" --gpus all --network host \
    "${labels[@]}" \
    -v "${policy}:/policy:ro" \
    -v "${config_dir}:/overflow:ro" \
    "${tls_mounts[@]}" \
    "${compat_mounts[@]}" \
    -e SERVER=true \
    -e REMOTER_CONFIG=/overflow/remote.yaml \
    -e REMOTERPORT="${port}" \
    -e REMOTERHOST="${advertise}" \
    -e REMOTER_THREADPOOL_WORKERS=16 \
    -e BATCHED_POLICY_MAX_SESSIONS="${max_sessions}" \
    -e BATCHED_POLICY_MAX_BATCH="${max_batch}" \
    -e LEROBOT_POLICY_CONFIG_OVERRIDES="${policy_config_overrides}" \
    -e LEROBOT_PREPROCESSOR_OVERRIDES="${preprocessor_overrides}" \
    -e LEROBOT_POLICY_DTYPE="${policy_dtype}" \
    -e BATCHED_POLICY_LOG_EVERY_S=15 \
    -e USE_TCP="${use_tcp}" \
    -e REMOTER_ZENOH_NAME="${zenoh_name}" \
    -e REMOTER_ZENOH_CONNECT="${zenoh_connect}" \
    -e REMOTER_ZENOH_TLS_DIR="${zenoh_tls_env}" \
    -e REMOTER_METRICS_PORT="${metrics_port}" \
    -e REMOTER_IDLE_EXIT_S="${idle_exit_s}" \
    -e REMOTER_ADMIN_TOKEN \
    "${zenoh_mounts[@]}" \
    -e XAVIER_LOGLEVEL=WARNING -e XAVIER_PRINTLOGLEVEL=WARNING \
    --entrypoint python "${image}" -m remoter.autoremote >/dev/null

  # wait for the listener rather than trusting the container state
  local attempt
  local probe="import socket; socket.create_connection(('127.0.0.1', ${port}), timeout=1).close()"
  if [[ "${use_tcp}" != true ]]; then
    # no listener to probe: ask the server through the router
    probe="import sys; from remoter import msgzenoh; sys.exit(0 if msgzenoh.ping('${zenoh_name}', timeout=2) else 1)"
  fi
  for attempt in $(seq 1 60); do
    # its own LOGDIR: the probe and the starting server would otherwise race to create ~/logs
    if docker exec -e LOGDIR=/tmp/readiness-logs \
        -e REMOTER_ZENOH_CONNECT="${zenoh_connect}" -e REMOTER_ZENOH_TLS_DIR="${zenoh_tls_env}" \
        "${name}" python -c "${probe}" >/dev/null 2>&1; then
      [[ "${use_tcp}" == true ]] && printf '%s:%s\n' "${advertise}" "${port}"
      [[ -n "${zenoh_name}" ]] && printf 'zenoh://%s\n' "${zenoh_name}"
      return 0
    fi
    if [[ "$(docker inspect -f '{{.State.Running}}' "${name}" 2>/dev/null)" != "true" ]]; then
      docker logs "${name}" 2>&1 | tail -20 >&2
      die "overflow server exited during startup"
    fi
    sleep 2
  done
  docker logs "${name}" 2>&1 | tail -20 >&2
  die "overflow server did not start listening on port ${port} (attempt ${attempt})"
}

main "$@"
