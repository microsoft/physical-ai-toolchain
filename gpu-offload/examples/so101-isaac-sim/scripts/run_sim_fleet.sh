#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Run N simulated SO-101 arms against an offload server from the simulator host.
# Writes the client's remote.yaml (server address, TLS identity, stub mapping) and
# starts the fleet image with host networking so livestreaming works.
# cspell:ignore REMOTERHOST glcache computecache

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
readonly SCRIPT_DIR
# shellcheck source=../../so101-real-hardware/scripts/common.sh
source "${SCRIPT_DIR}/../../so101-real-hardware/scripts/common.sh"

usage() {
  cat <<'USAGE'
Usage: run_sim_fleet.sh --server HOST:PORT [OPTIONS] [-- extra sim_fleet.py args]

Options:
  --server HOST:PORT     Offload server the robots load their policy from (required)
  --envs N               Simulated robots (default: 2)
  --duration SECONDS     Run time after all sessions are up (default: 60)
  --policy-path PATH     Checkpoint directory as the server sees it (default: /policy)
  --task ID              Isaac Lab task (default: Lerobot-So101-Teleop-Vials-To-Rack-Eval, which ends episodes on success)
  --tls-dir DIR          Client identity from issue_tls_identity.sh (ca.pem, cert.pem, key.pem)
  --batched BOOL         Server runs the batched shared policy (default: true)
  --livestream           Stream the scene to the Isaac Sim WebRTC client (TCP 49100, UDP 47998)
  --public-ip ADDR       Address the stream advertises to viewers (default: this host's first IP)
  --web-port PORT        Serve a browser view of every arm's camera, server, and latency on this TCP port
  --state-units UNITS    Joint units of the checkpoint: follower (default) or degrees (GR00T sim checkpoints)
  --scene SCENE          workshop (default) or leisaac; leisaac needs --assets and the so101-sim-fleet:leisaac image
  --assets DIR           Host directory with the leisaac_env assets (LightwheelAI/leisaac_env), mounted read-only
  --env KEY=VALUE        Extra environment for the simulator, repeatable (e.g. LEISAAC_CUBE_SCALE=1.1)
  --camera-map MAP       sim=policy camera pairs (default external_D455=top,ego=wrist; GR00T: external_D455=external,ego=wrist)
  --control-hz HZ        Simulator control rate in wall-clock steps per second (default: 30; 0 = unpaced)
  --lockstep             Wait for every arm's policy call before each step (default: reuse late arms' last action)
  --color-by-server      Paint each arm by the server holding its session
  --image IMAGE          Fleet image (default: so101-sim-fleet:latest)
  --report DIR           Directory for the JSON report (default: ./outputs)
  --name NAME            Container name (default: so101-sim-fleet)
  --stop                 Stop a running fleet
  -h, --help             Show this help

The server must have offload.externalClients.enabled=true and list this host in
offload.externalClients.cidrs; with offload.tls=true pass --tls-dir.
USAGE
}

main() {
  local server="" envs=2 duration=60 policy_path="/policy" task="Lerobot-So101-Teleop-Vials-To-Rack-Eval"
  local tls_dir="" batched="true" livestream=false public_ip="" web_port="" color=false image="so101-sim-fleet:latest"
  local control_hz="30" lockstep=false state_units="" camera_map="" scene="" assets=""
  local -a env_args=()
  local report_dir="${PWD}/outputs" name="so101-sim-fleet" stop=false
  local -a extra=()
  while (( $# > 0 )); do
    case "$1" in
      --server) require_value "$1" "${2:-}"; server="$2"; shift 2 ;;
      --envs) require_value "$1" "${2:-}"; envs="$2"; shift 2 ;;
      --duration) require_value "$1" "${2:-}"; duration="$2"; shift 2 ;;
      --policy-path) require_value "$1" "${2:-}"; policy_path="$2"; shift 2 ;;
      --task) require_value "$1" "${2:-}"; task="$2"; shift 2 ;;
      --tls-dir) require_value "$1" "${2:-}"; tls_dir="$2"; shift 2 ;;
      --batched) require_value "$1" "${2:-}"; batched="$2"; shift 2 ;;
      --livestream) livestream=true; shift ;;
      --public-ip) require_value "$1" "${2:-}"; public_ip="$2"; shift 2 ;;
      --web-port) require_value "$1" "${2:-}"; web_port="$2"; shift 2 ;;
      --state-units) require_value "$1" "${2:-}"; state_units="$2"; shift 2 ;;
      --camera-map) require_value "$1" "${2:-}"; camera_map="$2"; shift 2 ;;
      --scene) require_value "$1" "${2:-}"; scene="$2"; shift 2 ;;
      --assets) require_value "$1" "${2:-}"; assets="$2"; shift 2 ;;
      --env) require_value "$1" "${2:-}"; env_args+=(-e "$2"); shift 2 ;;
      --control-hz) require_value "$1" "${2:-}"; control_hz="$2"; shift 2 ;;
      --lockstep) lockstep=true; shift ;;
      --color-by-server) color=true; shift ;;
      --image) require_value "$1" "${2:-}"; image="$2"; shift 2 ;;
      --report) require_value "$1" "${2:-}"; report_dir="$2"; shift 2 ;;
      --name) require_value "$1" "${2:-}"; name="$2"; shift 2 ;;
      --stop) stop=true; shift ;;
      --) shift; extra=("$@"); break ;;
      -h|--help) usage; return 0 ;;
      *) die "unknown option: $1" ;;
    esac
  done
  require_command docker
  if [[ "${stop}" == true ]]; then
    docker rm -f "${name}" >/dev/null 2>&1 || true
    return 0
  fi
  [[ -n "${server}" ]] || die "--server HOST:PORT is required"
  require_positive_integer --envs "${envs}"
  [[ "${batched}" == "true" || "${batched}" == "false" ]] || die "--batched must be true or false"

  local policy_impl load_impl
  if [[ "${batched}" == "true" ]]; then
    policy_impl="remoter.adapters.lerobot/BatchedPolicy"
    load_impl="remoter.adapters.lerobot//load_batched_policy_from_path"
  else
    policy_impl="${SIM_FLEET_REMOTE_CLASS:-lerobot.policies.act.modeling_act/ACTPolicy}"
    load_impl="remoter.adapters.lerobot_raw_observation//load_pretrained_policy_from_path"
  fi

  local config_dir
  config_dir="$(mktemp -d --suffix=-sim-fleet)"
  # the client side of the same stubs the server chart registers under externalClients
  cat > "${config_dir}/remote.yaml" <<EOF
tls: $([[ -n "${tls_dir}" ]] && echo true || echo false)
encryption: false
remoteclasses:
  - "remoter.adapters.lerobot_stubs/PolicyStub":
      remoteloc: "${server}"
      servercallablemethods:
        - select_action
        - predict_action_chunk
        - reset
        - to
        - eval
        - get_batching_stats
  - "remoter.adapters.lerobot_stubs/RawObservationEngineStub":
      remoteloc: "${server}"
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
  - "remoter.adapters.lerobot_stubs//load_pretrained_policy_from_path":
      remoteloc: "${server}"
  - "remoter.adapters.lerobot_stubs//action_feature_names":
      remoteloc: "${server}"
stubs:
  "remoter.adapters.lerobot_stubs/PolicyStub": "${policy_impl}"
  "remoter.adapters.lerobot_stubs/RawObservationEngineStub": "remoter.adapters.lerobot_raw_observation/RawObservationSyncInferenceEngine"
  "remoter.adapters.lerobot_stubs//load_pretrained_policy_from_path": "${load_impl}"
  "remoter.adapters.lerobot_stubs//action_feature_names": "remoter.adapters.lerobot_raw_observation//action_feature_names"
EOF

  local -a tls_args=()
  if [[ -n "${tls_dir}" ]]; then
    tls_dir="$(cd "${tls_dir}" && pwd -P)"
    local file
    for file in ca.pem cert.pem key.pem; do
      [[ -f "${tls_dir}/${file}" ]] || die "--tls-dir must contain ${file}"
    done
    tls_args=(-v "${tls_dir}:/tls:ro" -e REMOTER_TLS_CA=/tls/ca.pem -e REMOTER_TLS_CERT=/tls/cert.pem -e REMOTER_TLS_KEY=/tls/key.pem)
  fi
  local -a fleet_args=(--task "${task}" --num_envs "${envs}" --duration "${duration}" --policy_path "${policy_path}" --report /outputs/sim_fleet_report.json)
  [[ "${color}" == true ]] && fleet_args+=(--color_by_server)
  [[ -n "${state_units}" ]] && fleet_args+=(--state_units "${state_units}")
  [[ -n "${camera_map}" ]] && fleet_args+=(--camera_map "${camera_map}")
  [[ -n "${scene}" ]] && fleet_args+=(--scene "${scene}")
  local -a asset_args=()
  if [[ -n "${assets}" ]]; then
    [[ -d "${assets}/assets" ]] || die "--assets must point at a leisaac_env checkout containing assets/"
    asset_args=(-v "$(cd "${assets}" && pwd -P):/data/leisaac_env:ro" -e LEISAAC_ASSETS_ROOT=/data/leisaac_env/assets)
  fi
  fleet_args+=(--control_hz "${control_hz}")
  [[ "${lockstep}" == true ]] && fleet_args+=(--lockstep)
  if [[ -n "${web_port}" ]]; then
    require_positive_integer --web-port "${web_port}"
    fleet_args+=(--web_port "${web_port}")
    echo "browser view: http://${public_ip:-<this host>}:${web_port}/ (TCP only, no UDP needed)" >&2
  fi
  # the address viewers use for both the WebRTC stream and the browser view
  if [[ -z "${public_ip}" ]]; then
    public_ip="$(hostname -I 2>/dev/null | awk "{print \$1}" || true)"
    [[ -n "${public_ip}" ]] || public_ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk "{for (i = 1; i <= NF; i++) if (\$i == \"src\") print \$(i + 1)}" | head -1 || true)"
  fi
  local -a stream_env=()
  if [[ "${livestream}" == true ]]; then
    fleet_args+=(--livestream 2)
    # Isaac Lab advertises the stream's media endpoint from PUBLIC_IP and defaults it to
    # 127.0.0.1, which leaves a remote viewer with a connected signaling channel and a blank screen
    [[ -n "${public_ip}" ]] || die "could not determine this host's address; pass --public-ip"
    stream_env=(-e "PUBLIC_IP=${public_ip}")
    echo "livestream: point the Isaac Sim WebRTC Streaming Client at ${public_ip} (needs UDP 47998 inbound)" >&2
  else
    fleet_args+=(--headless)
  fi
  mkdir -p "${report_dir}" ~/docker/isaac-sim/cache/{kit,ov,pip,glcache,computecache} ~/docker/isaac-sim/logs

  docker rm -f "${name}" >/dev/null 2>&1 || true
  docker run --rm --name "${name}" --gpus all --network host \
    -e ACCEPT_EULA=Y -e PRIVACY_CONSENT=Y -e PYTHONUNBUFFERED=1 \
    -e REMOTER_CONFIG=/client/remote.yaml \
    -e XAVIER_LOGLEVEL="${SIM_FLEET_LOGLEVEL:-WARNING}" -e XAVIER_PRINTLOGLEVEL="${SIM_FLEET_LOGLEVEL:-WARNING}" \
    -v "${config_dir}:/client:ro" \
    -v "${report_dir}:/outputs" \
    -v ~/docker/isaac-sim/cache/kit:/isaac-sim/kit/cache:rw \
    -v ~/docker/isaac-sim/cache/ov:/root/.cache/ov:rw \
    -v ~/docker/isaac-sim/cache/pip:/root/.cache/pip:rw \
    -v ~/docker/isaac-sim/cache/glcache:/root/.cache/nvidia/GLCache:rw \
    -v ~/docker/isaac-sim/cache/computecache:/root/.nv/ComputeCache:rw \
    -v ~/docker/isaac-sim/logs:/root/.nvidia-omniverse/logs:rw \
    "${tls_args[@]+"${tls_args[@]}"}" \
    "${stream_env[@]+"${stream_env[@]}"}" \
    "${asset_args[@]+"${asset_args[@]}"}" \
    "${env_args[@]+"${env_args[@]}"}" \
    "${image}" python /opt/xavier/sim/sim_fleet.py "${fleet_args[@]}" "${extra[@]+"${extra[@]}"}"
}

main "$@"
