#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Run once on the robot node (the k3s control plane) after "python demo.py copy";
# "python demo.py setup" runs it over SSH. It waits for the three VMs to finish their
# first-boot setup, builds the images where they run, installs the offload
# controller, and starts the overflow server, so run_demo.sh only has to install the
# fleet. Takes about 15 minutes, most of it image builds; safe to re-run, finished
# steps are skipped. Logs: ~/xavier-demo/logs.
set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

WORKSHOP_COMMIT="${WORKSHOP_COMMIT:-ce807d99724cb65671abec01f908a2fcb4a6eab7}"
SMOLVLM_REPO="HuggingFaceTB/SmolVLM2-500M-Video-Instruct"
SMOLVLM_REVISION="7b375e1b73b11138ff12fe22c8f2822d8fe03467"
REBUILD_FLEET=false   # --rebuild-fleet: rebuild the fleet image even if present
REBUILD_CONTROLLER=false   # --rebuild-controller: rebuild the controller image even if present
SKIP_OVERFLOW=false   # --skip-overflow: leave the overflow VM as it is
DEVICE_PLUGIN="nvcr.io/nvidia/k8s-device-plugin:v0.17.4@sha256:3c54348fe5a57e5700e7d8068e7531d2ef2d5f3ccb70c8f6bac0953432527abd"

# ssh to a VM by its alias from ~/.ssh/config. Unlike `on`, this ignores where
# overflow.env says this cluster's overflow is: setup prepares the three VMs whatever
# serves as the overflow.
vm() {
  local host="$1"; shift
  ssh -o BatchMode=yes "${host}" "$@"
}

bootstrap_state() {  # bootstrap_state HOST -> done | failed | running
  local cmd='if [ -f /var/lib/xavier-demo/bootstrap.done ]; then echo done; elif [ -f /var/lib/xavier-demo/bootstrap.failed ]; then echo failed; else echo running; fi'
  if [[ "$1" == robots ]]; then bash -c "${cmd}"; else vm "$1" "${cmd}"; fi
}

wait_for_bootstrap() {
  local host state waited=0
  for host in robots offload overflow; do
    while :; do
      state="$(bootstrap_state "${host}" 2> /dev/null || echo unreachable)"
      case "${state}" in
        done) info "${host}: first-boot setup done"; break ;;
        failed)
          vm "${host}" "sudo tail -30 /var/log/xavier-demo-bootstrap.log" >&2 || true
          die "${host}: first-boot setup failed (log above, full log /var/log/xavier-demo-bootstrap.log on ${host})" ;;
      esac
      (( waited % 120 == 0 )) && info "${host}: first-boot setup ${state} (GPU driver, Docker, k3s); waiting"
      (( waited >= 3600 )) && die "${host}: first-boot setup still ${state} after an hour"
      sleep 15; waited=$(( waited + 15 ))
    done
  done
}

check_copies() {
  local host
  for host in robots offload overflow; do
    if [[ "${host}" == robots ]]; then
      [[ -f "${CHECKPOINT_DIR}/model.safetensors" ]] || die "checkpoint missing on robots; run python demo.py copy"
    else
      vm "${host}" "test -f ${CHECKPOINT_DIR}/model.safetensors && test -f ~/xavier-demo/nodes.env && test -d ~/physical-ai-toolchain/gpu-offload" \
        || die "${host} is missing the repo or checkpoint; run python demo.py copy"
    fi
  done
}

cluster_gpu() {
  info "cluster: waiting for both nodes"
  kubectl wait --for=condition=Ready node --all --timeout=600s > /dev/null
  [[ "$(kubectl get nodes --no-headers | wc -l)" -ge 2 ]] || die "the offload node has not joined k3s (check journalctl -u k3s-agent on it)"
  kubectl get nodes -L demo.xavier/role
  info "cluster: NVIDIA device plugin"
  kubectl apply -f - > /dev/null << YAML
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata:
  name: nvidia
handler: nvidia
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: nvidia-device-plugin-daemonset
  namespace: kube-system
spec:
  selector:
    matchLabels:
      name: nvidia-device-plugin-ds
  template:
    metadata:
      labels:
        name: nvidia-device-plugin-ds
    spec:
      priorityClassName: system-node-critical
      tolerations:
        - operator: Exists
      containers:
        - name: nvidia-device-plugin-ctr
          image: ${DEVICE_PLUGIN}
          env:
            - name: FAIL_ON_INIT_ERROR
              value: "true"
          securityContext:
            privileged: true
          volumeMounts:
            - name: device-plugin
              mountPath: /var/lib/kubelet/device-plugins
      volumes:
        - name: device-plugin
          hostPath:
            path: /var/lib/kubelet/device-plugins
YAML
  kubectl rollout status daemonset/nvidia-device-plugin-daemonset -n kube-system --timeout=600s > /dev/null
  local node gpus waited=0
  node="$(kubectl get nodes -l demo.xavier/role=offload -o jsonpath='{.items[0].metadata.name}')"
  until gpus="$(kubectl get node "${node}" -o jsonpath='{.status.allocatable.nvidia\.com/gpu}')" && [[ -n "${gpus}" && "${gpus}" != 0 ]]; do
    (( waited >= 300 )) && die "the offload node does not advertise nvidia.com/gpu"
    sleep 5; waited=$(( waited + 5 ))
  done
  info "cluster: offload node ${node} advertises ${gpus} GPU"
}

fetch_assets() {
  # the SmolVLA backbone's tokenizer and processor configuration (no weights), and
  # the leisaac scene, both public on the Hugging Face Hub
  if [[ ! -f "${CHECKPOINT_DIR}/base/tokenizer.json" ]]; then
    info "assets: ${SMOLVLM_REPO} processor files into the checkpoint's base/"
    docker run --rm -v "${CHECKPOINT_DIR}:/ckpt" python:3.12-slim sh -c "
      pip install -q 'huggingface_hub>=0.30,<2' && python -c \"
from huggingface_hub import snapshot_download
snapshot_download('${SMOLVLM_REPO}', revision='${SMOLVLM_REVISION}', local_dir='/ckpt/base',
                  allow_patterns=['*.json', '*.txt'])\" && chown -R $(id -u):$(id -g) /ckpt/base" > "${LOG_DIR}/assets.log" 2>&1
    rm -rf "${CHECKPOINT_DIR}/base/.cache"
  fi
  local host
  for host in offload overflow; do
    [[ "${host}" == overflow && "${SKIP_OVERFLOW}" == true ]] && continue
    tar -C "${CHECKPOINT_DIR}" -cf - base | vm "${host}" "tar -xf - -C ${CHECKPOINT_DIR}"
  done
  if [[ ! -d "${DEMO_HOME}/leisaac_env/assets" ]]; then
    info "assets: LightwheelAI/leisaac_env scene (about 1 GB)"
    docker run --rm -v "${DEMO_HOME}:/demo" python:3.12-slim sh -c "
      pip install -q 'huggingface_hub>=0.30,<2' && python -c \"
from huggingface_hub import snapshot_download
snapshot_download('LightwheelAI/leisaac_env', local_dir='/demo/leisaac_env')\" && chown -R $(id -u):$(id -g) /demo/leisaac_env" >> "${LOG_DIR}/assets.log" 2>&1
    rm -rf "${DEMO_HOME}/leisaac_env/.cache"
  fi
}

import_local() {  # import_local IMAGE: docker image into this node's k3s containerd
  docker save "$1" | sudo k3s ctr images import - > /dev/null
  # pinned: nothing pulls it, so the kubelet's image garbage collection would delete it
  # whenever no pod runs it and the disk fills up
  local ref="$1"
  [[ "${ref}" == */* ]] || ref="docker.io/library/${ref}"
  sudo k3s ctr images label "${ref}" io.cri-containerd.pinned=pinned > /dev/null
}

build_robot_images() {
  {
    set -euo pipefail
    if [[ "${REBUILD_CONTROLLER}" == true || "$(sudo k3s ctr images ls -q)" != *"localhost/xavier-mutate:local"* ]]; then
      docker build -t localhost/xavier-mutate:local -f "${GPU_OFFLOAD_DIR}/controller/Containerfile" "${GPU_OFFLOAD_DIR}/controller"
      import_local localhost/xavier-mutate:local
    fi
    if [[ "${REBUILD_FLEET}" == true || "$(sudo k3s ctr images ls -q)" != *"docker.io/library/${FLEET_IMAGE}"* ]]; then
      WORKSHOP_COMMIT="${WORKSHOP_COMMIT}" "${EXAMPLE_DIR}/scripts/build_container.sh" --workdir "${HOME}/so101-workshop"
      "${EXAMPLE_DIR}/scripts/build_leisaac_image.sh" --workdir "${HOME}/leisaac"
      import_local "${FLEET_IMAGE}"
    fi
    echo ROBOT_IMAGES_DONE
  } > "${LOG_DIR}/build-robots.log" 2>&1
}

build_server_images() {
  vm offload "bash -s" > "${LOG_DIR}/build-offload.log" 2>&1 << REMOTE
set -euo pipefail
if [[ "\$(sudo k3s ctr images ls -q)" != *"docker.io/library/${WORKLOAD_IMAGE}"* ]]; then
  cd ~/physical-ai-toolchain/gpu-offload/examples/so101-real-hardware
  ./scripts/build_container.sh --tag demo
  docker build -f docker/Dockerfile.cuda-compat --build-arg BASE=lerobot-so101:demo -t ${WORKLOAD_IMAGE} docker
  docker save ${WORKLOAD_IMAGE} | sudo k3s ctr images import - > /dev/null
  sudo k3s ctr images label docker.io/library/${WORKLOAD_IMAGE} io.cri-containerd.pinned=pinned > /dev/null
fi
echo OFFLOAD_IMAGES_DONE
REMOTE
  # the overflow runs the same image under Docker: copy it across the private network
  if [[ "${SKIP_OVERFLOW}" != true ]] && ! vm overflow "docker image inspect ${WORKLOAD_IMAGE} > /dev/null 2>&1"; then
    vm offload "docker save ${WORKLOAD_IMAGE}" | vm overflow "docker load" >> "${LOG_DIR}/build-offload.log" 2>&1
  fi
  echo OVERFLOW_IMAGE_DONE >> "${LOG_DIR}/build-offload.log"
}

build_images() {
  info "images: building in parallel (logs: ${LOG_DIR}/build-robots.log, build-offload.log)"
  info "images: robots builds Isaac Sim + leisaac (about 15 min), offload builds LeRobot (about 10 min); skipped if present"
  build_robot_images & local robots_pid=$!
  build_server_images & local servers_pid=$!
  local failed=0
  wait "${servers_pid}" || { failed=1; tail -20 "${LOG_DIR}/build-offload.log" >&2; }
  wait "${robots_pid}" || { failed=1; tail -20 "${LOG_DIR}/build-robots.log" >&2; }
  (( failed == 0 )) || die "an image build failed (log tail above)"
  info "images: ${FLEET_IMAGE} on robots, ${WORKLOAD_IMAGE} on offload and overflow"
}

install_controller() {
  info "controller: installing the offload controller on the robot node"
  helm upgrade --install xavier-platform "${GPU_OFFLOAD_DIR}/helm/gpu-offload" \
    --namespace "${CONTROLLER_NAMESPACE}" --create-namespace \
    --set image.registry=localhost --set mutate.image.repository=xavier-mutate \
    --set mutate.image.tag=local --set image.pullPolicy=Never \
    --set 'mutateScheduling.nodeSelector.demo\.xavier/role=robots' > /dev/null
  # the image keeps its tag when rebuilt, so the pod only picks it up on a restart
  [[ "${REBUILD_CONTROLLER}" == true ]] && kubectl rollout restart deployment/xavier-platform-gpu-offload-mutate -n "${CONTROLLER_NAMESPACE}" > /dev/null
  kubectl rollout status deployment/xavier-platform-gpu-offload-mutate -n "${CONTROLLER_NAMESPACE}" --timeout=300s > /dev/null
  ensure_offload_ca
}

start_overflow() {
  info "overflow: issuing its identity from the cluster CA and starting the server on ${OVERFLOW_PRIVATE_IP}:${OVERFLOW_PORT}"
  local tls="${DEMO_HOME}/overflow-tls"
  "${HARDWARE_DIR}/scripts/issue_tls_identity.sh" --out "${tls}" --ip "${OVERFLOW_PRIVATE_IP}" \
    --workload-namespace "${NAMESPACE}" > /dev/null
  vm overflow "mkdir -p ~/xavier-demo/overflow-tls"
  tar -C "${tls}" -cf - . | vm overflow "tar -xf - -C ~/xavier-demo/overflow-tls"
  vm overflow "cd ~/physical-ai-toolchain/gpu-offload/examples/so101-real-hardware && ./scripts/run_overflow_server.sh \
    --image ${WORKLOAD_IMAGE} --policy ${CHECKPOINT_DIR} --remote-class ${REMOTE_CLASS} \
    --tls-dir ~/xavier-demo/overflow-tls --advertise ${OVERFLOW_PRIVATE_IP} --port ${OVERFLOW_PORT} --max-batch 4 \
    --policy-config-overrides '${POLICY_CONFIG_OVERRIDES}' --preprocessor-overrides '${PREPROCESSOR_OVERRIDES}'" \
    > "${LOG_DIR}/overflow-start.log" 2>&1 || { cat "${LOG_DIR}/overflow-start.log" >&2; die "overflow server did not start"; }
  info "overflow: listening on $(tail -1 "${LOG_DIR}/overflow-start.log")"
}

usage() {
  cat << USAGE
Usage: setup_demo.sh [--rebuild-fleet] [--rebuild-controller] [--skip-overflow]

  --rebuild-fleet   Rebuild the fleet image (${FLEET_IMAGE}) even if present, to pick up
                    changes to sim_fleet.py or the leisaac patch; Docker's cache keeps it short
  --rebuild-controller
                    Rebuild the offload controller image (xavier-mutate) even if present, to pick
                    up controller changes such as shareable servers; its pod restarts
  --skip-overflow   Leave the overflow VM alone: no files, no image, no server restart
                    (for example while a lab cluster uses it, DEMO.md)
USAGE
}

main() {
  while (( $# > 0 )); do
    case "$1" in
      --rebuild-fleet) REBUILD_FLEET=true; shift ;;
      --rebuild-controller) REBUILD_CONTROLLER=true; shift ;;
      --skip-overflow) SKIP_OVERFLOW=true; shift ;;
      -h|--help) usage; return 0 ;;
      *) die "unknown option: $1" ;;
    esac
  done
  wait_for_bootstrap
  # the first boot added this user to the docker group; a login opened before it
  # finished does not have the group yet
  if ! docker info > /dev/null 2>&1; then
    info "re-running under the docker group"
    exec sg docker -c "$(printf '%q ' "$0" "$@")"
  fi
  check_copies
  cluster_gpu
  fetch_assets
  build_images
  install_controller
  checkpoint_volume
  if [[ "${SKIP_OVERFLOW}" == true ]]; then
    info "overflow: left as it is (--skip-overflow)"
  else
    start_overflow
  fi
  cat << NEXT

Setup complete. Launch the fleet (${ROBOTS} robots, ${MAX_SESSIONS} sessions on the in-cluster server):

  python demo.py run          (from your workstation; here: ${NODE_DIR}/run_demo.sh)

NEXT
}

main "$@"; exit $?  # exit before reading further: the file may change while it runs
