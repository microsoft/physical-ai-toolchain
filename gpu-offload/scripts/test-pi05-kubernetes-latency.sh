#!/usr/bin/env bash
# Run opt-in Pi0.5 Kubernetes latency regression validation
# cspell:ignore mutatingwebhookconfigurations
set -o errexit -o nounset -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || (cd "$SCRIPT_DIR/../.." && pwd))"
# shellcheck source=../../scripts/lib/common.sh
source "$REPO_ROOT/scripts/lib/common.sh"

show_help() {
  cat << EOF
Usage: $(basename "$0") [OPTIONS]

Build the current LeRobot/runtime image and run direct, plaintext offload,
AES-GCM offload, and plaintext batch-size-1 Pi0.5 benchmarks.

OPTIONS:
    -h, --help                     Show this help message
    --context NAME                 Kubernetes context override
    --namespace NAME               Test namespace (default: $namespace)
    --node NAME                    GPU node; auto-detected when exactly one exists
    --policy-pvc NAME              Existing Pi0.5 checkpoint PVC
    --policy-path PATH             Container policy path (default: $policy_path)
    --image IMAGE                  Test image (default: $image)
    --image-loader TYPE            auto, containerd, k3s, or kind
    --use-existing-image           Skip building and loading the current image
    --modes LIST                   Comma-separated modes to run (default: $modes)
    --plaintext-mean-ms N          Plaintext mean for a batch1-only comparison
    --plaintext-refill-mean-ms N   Plaintext refill mean for a batch1-only comparison
    --client-memory REQ,LIMIT      Client memory request and limit (default: $client_memory)
    --server-memory REQ,LIMIT      Offload server memory request and limit (default: $server_memory)
    --max-regression-percent N     Historical mean-latency tolerance (default: $max_regression_percent)
    --batch1-tolerance-percent N   Batch-size-1 tolerance over plaintext (default: $batch1_tolerance_percent)
    --config-preview               Print configuration and exit

ENVIRONMENT:
    RUN_PI05_KUBERNETES_TESTS=true is required to execute cluster workloads.
    PI05_TEST_POLICY_PVC may provide --policy-pvc.

EXAMPLES:
    RUN_PI05_KUBERNETES_TESTS=true \\
      PI05_TEST_POLICY_PVC=<claim> \\
      $(basename "$0")
EOF
}

short_revision="$(git -C "$REPO_ROOT" rev-parse --short HEAD)"
kube_context="${KUBERNETES_TEST_CONTEXT:-}"
namespace="${PI05_TEST_NAMESPACE:-lerobot}"
node="${PI05_TEST_NODE:-}"
policy_pvc="${PI05_TEST_POLICY_PVC:-}"
policy_path="${PI05_TEST_POLICY_PATH:-/policy}"
image="${PI05_TEST_IMAGE:-lerobot-so101:pi05-validation-$short_revision}"
image_loader="${PI05_TEST_IMAGE_LOADER:-auto}"
modes="${PI05_TEST_MODES:-direct,plaintext,encrypted,batch1}"
plaintext_mean_ms="${PI05_TEST_PLAINTEXT_MEAN_MS:-}"
plaintext_refill_mean_ms="${PI05_TEST_PLAINTEXT_REFILL_MEAN_MS:-}"
max_regression_percent="${PI05_TEST_MAX_REGRESSION_PERCENT:-15}"
batch1_tolerance_percent="${PI05_TEST_BATCH1_TOLERANCE_PERCENT:-15}"
client_memory="${PI05_TEST_CLIENT_MEMORY:-32Gi,64Gi}"
server_memory="${PI05_TEST_SERVER_MEMORY:-32Gi,64Gi}"
calls="${PI05_TEST_CALLS:-100}"
warmup_calls="${PI05_TEST_WARMUP_CALLS:-10}"
build_image=true
config_preview=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)                         show_help; exit 0 ;;
    --context)                         kube_context="$2"; shift 2 ;;
    --namespace)                       namespace="$2"; shift 2 ;;
    --node)                            node="$2"; shift 2 ;;
    --policy-pvc)                      policy_pvc="$2"; shift 2 ;;
    --policy-path)                     policy_path="$2"; shift 2 ;;
    --image)                           image="$2"; shift 2 ;;
    --image-loader)                    image_loader="$2"; shift 2 ;;
    --use-existing-image)              build_image=false; shift ;;
    --modes)                           modes="$2"; shift 2 ;;
    --plaintext-mean-ms)               plaintext_mean_ms="$2"; shift 2 ;;
    --plaintext-refill-mean-ms)        plaintext_refill_mean_ms="$2"; shift 2 ;;
    --client-memory)                   client_memory="$2"; shift 2 ;;
    --server-memory)                   server_memory="$2"; shift 2 ;;
    --max-regression-percent)          max_regression_percent="$2"; shift 2 ;;
    --batch1-tolerance-percent)        batch1_tolerance_percent="$2"; shift 2 ;;
    --config-preview)                  config_preview=true; shift ;;
    *)                                 fatal "Unknown option: $1" ;;
  esac
done

require_tools docker kubectl helm jq

# Memory is REQUEST,LIMIT; the node must fit the client and the server side by side.
[[ "$client_memory" =~ ^[0-9]+[GM]i,[0-9]+[GM]i$ ]] || fatal "--client-memory must look like 32Gi,64Gi"
[[ "$server_memory" =~ ^[0-9]+[GM]i,[0-9]+[GM]i$ ]] || fatal "--server-memory must look like 32Gi,64Gi"
client_memory_request="${client_memory%,*}"
client_memory_limit="${client_memory#*,}"
server_memory_request="${server_memory%,*}"
server_memory_limit="${server_memory#*,}"

if [[ -z "$kube_context" ]]; then
  kube_context="$(kubectl config current-context)"
fi

if [[ -z "$node" ]]; then
  mapfile -t gpu_nodes < <(
    kubectl --context "$kube_context" get nodes -o json |
      jq -r '.items[] | select((.status.allocatable["nvidia.com/gpu"] // "0" | tonumber) > 0) | .metadata.name'
  )
  if [[ "${#gpu_nodes[@]}" -eq 1 ]]; then
    node="${gpu_nodes[0]}"
  elif [[ "$config_preview" != "true" ]]; then
    fatal "Set --node because ${#gpu_nodes[@]} GPU nodes were detected"
  fi
fi

if [[ "$config_preview" == "true" ]]; then
  section "Configuration Preview"
  print_kv "Kubernetes context" "$kube_context"
  print_kv "Namespace" "$namespace"
  print_kv "GPU node" "${node:-<required>}"
  print_kv "Policy PVC" "${policy_pvc:-<required>}"
  print_kv "Policy path" "$policy_path"
  print_kv "Image" "$image"
  print_kv "Build image" "$build_image"
  print_kv "Image loader" "$image_loader"
  print_kv "Modes" "$modes"
  print_kv "Measured calls" "$calls"
  print_kv "Client memory" "$client_memory_request request, $client_memory_limit limit"
  print_kv "Server memory" "$server_memory_request request, $server_memory_limit limit"
  print_kv "Warm-up calls" "$warmup_calls"
  print_kv "Maximum regression" "$max_regression_percent%"
  print_kv "Batch-size-1 tolerance" "$batch1_tolerance_percent%"
  exit 0
fi

[[ "${RUN_PI05_KUBERNETES_TESTS:-}" == "true" ]] ||
  fatal "Set RUN_PI05_KUBERNETES_TESTS=true to run live Pi0.5 Kubernetes validation"
[[ -n "$policy_pvc" ]] || fatal "Set --policy-pvc or PI05_TEST_POLICY_PVC"
[[ -n "$node" ]] || fatal "Set --node or provide exactly one Kubernetes GPU node"
kubectl --context "$kube_context" get pvc "$policy_pvc" --namespace "$namespace" > /dev/null

case "$image_loader" in
  auto)
    if [[ "$kube_context" == "$(kubectl config current-context)" ]] &&
      sudo -n ctr --namespace k8s.io images list > /dev/null 2>&1; then
      image_loader="containerd"
    else
      fatal "Auto image loading requires local containerd access; set --image-loader"
    fi
    ;;
  containerd|k3s|kind) ;;
  *) fatal "Invalid image loader: $image_loader" ;;
esac

webhook_count="$(
  kubectl --context "$kube_context" get mutatingwebhookconfigurations \
    -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' |
    grep -c 'gpu-offload-mutate' || true
)"
[[ "$webhook_count" -gt 0 ]] || fatal "No installed GPU offload mutator was found"
webhook_service="$(
  kubectl --context "$kube_context" get mutatingwebhookconfigurations -o json |
    jq -r '
      .items[]
      | select(.metadata.name | contains("gpu-offload-mutate"))
      | .webhooks[0].clientConfig.service
      | [.namespace, .name]
      | @tsv
    ' |
    head -1
)"
webhook_namespace="${webhook_service%%$'\t'*}"
webhook_name="${webhook_service#*$'\t'}"
[[ -n "$webhook_namespace" && -n "$webhook_name" ]] ||
  fatal "Could not resolve the GPU offload mutator Service"

image_repository="${image%:*}"
image_tag="${image##*:}"
[[ "$image_repository" != "$image_tag" ]] || fatal "--image must include a tag"

load_image() {
  local archive
  archive="$(mktemp --suffix=-pi05-validation.tar)"
  if ! docker save --output "$archive" "$image"; then
    rm -f "$archive"
    fatal "Failed to export $image"
  fi
  case "$image_loader" in
    containerd) sudo -n ctr --namespace k8s.io images import "$archive" ;;
    k3s) sudo -n k3s ctr images import "$archive" ;;
    kind)
      KIND_EXPERIMENTAL_PROVIDER=podman kind load image-archive "$archive" \
        --name "${kube_context#kind-}"
      ;;
  esac
  rm -f "$archive"
}

release_prefix="pi05-validation"
work_dir="$(mktemp -d --suffix=-pi05-validation)"
releases=()

cleanup() {
  local release
  for release in "${releases[@]}"; do
    helm --kube-context "$kube_context" uninstall "$release" --namespace "$namespace" --wait > /dev/null 2>&1 || true
  done
  rm -f "$work_dir"/*.log
  rmdir "$work_dir" 2>/dev/null || true
}
trap cleanup EXIT

if [[ "$build_image" == "true" ]]; then
  section "Build Test Image"
  "$REPO_ROOT/gpu-offload/examples/so101-real-hardware/scripts/build_container.sh" \
    --image "$image_repository" \
    --tag "$image_tag"
  load_image
fi

declare -A mean_ms
declare -A p50_ms
declare -A refill_mean_ms
IFS=',' read -r -a selected_modes <<< "$modes"

for mode in "${selected_modes[@]}"; do
  case "$mode" in
    direct|plaintext|encrypted|tls|batch1) ;;
    *) fatal "Invalid benchmark mode: $mode" ;;
  esac
done

wait_for_webhook() {
  local endpoint=""
  local _
  for _ in $(seq 1 180); do
    endpoint="$(
      kubectl --context "$kube_context" get endpoints "$webhook_name" \
        --namespace "$webhook_namespace" \
        -o jsonpath='{.subsets[0].addresses[0].ip}' 2>/dev/null || true
    )"
    [[ -n "$endpoint" ]] && return
    sleep 1
  done
  fatal "GPU offload mutator Service $webhook_namespace/$webhook_name has no ready endpoint"
}

run_mode() {
  local mode="$1"
  local release="${release_prefix}-${mode}"
  local job="${release}-lerobot-rollout"
  local log_file="$work_dir/$mode.log"
  local all_json
  local refill_json
  local -a args=(
    upgrade --install "$release"
    "$REPO_ROOT/gpu-offload/examples/so101-real-hardware/charts/lerobot-rollout"
    --kube-context "$kube_context"
    --namespace "$namespace"
    --create-namespace
    --set "image.repository=$image_repository"
    --set-string "image.tag=$image_tag"
    --set image.pullPolicy=Never
    --set runtimeClass.name=nvidia
    --set job.suspend=false
    --set job.activeDeadlineSeconds=1800
    --set benchmark.enabled=true
    --set "benchmark.calls=$calls"
    --set "benchmark.warmupCalls=$warmup_calls"
    --set "policyVolume.existingClaim=$policy_pvc"
    --set "rollout.policyPath=$policy_path"
    --set offload.remoteClass=lerobot.policies.pi05.modeling_pi05/PI05Policy
    --set resources.requests.cpu=2
    --set "resources.requests.memory=$client_memory_request"
    --set "resources.limits.memory=$client_memory_limit"
    --set securityContext.privileged=false
    --set-string "nodeSelector.kubernetes\\.io/hostname=$node"
  )

  helm --kube-context "$kube_context" status "$release" --namespace "$namespace" > /dev/null 2>&1 &&
    helm --kube-context "$kube_context" uninstall "$release" --namespace "$namespace" --wait
  releases+=("$release")

  case "$mode" in
    direct)
      args+=(--set-string "resources.limits.nvidia\\.com/gpu=1")
      ;;
    plaintext|encrypted|tls|batch1)
      args+=(
        --set offload.enabled=true
        --set "offload.encryption=$([[ "$mode" == "encrypted" ]] && echo true || echo false)"
        --set "offload.tls=$([[ "$mode" == "tls" ]] && echo true || echo false)"
        --set offload.logLevel=WARNING
        --set offload.printLogLevel=WARNING
        --set "offload.server.resources.requests.memory=$server_memory_request"
        --set "offload.server.resources.limits.memory=$server_memory_limit"
        --set-string "offload.server.resources.limits.nvidia\\.com/gpu=1"
        --set-string "offload.server.nodeSelector.kubernetes\\.io/hostname=$node"
      )
      if [[ "$mode" == "batch1" ]]; then
        args+=(
          --set offload.batched.enabled=true
          --set offload.batched.maxBatch=1
          --set-string offload.batched.maxWaitMs=0
          --set-string offload.batched.logEveryS=0
        )
      fi
      ;;
  esac

  section "Run Pi0.5 ${mode} Benchmark"
  wait_for_webhook
  helm "${args[@]}"
  if [[ "$mode" == "batch1" ]]; then
    remote_config="$(
      kubectl --context "$kube_context" get configmap "${job}-offload" \
        --namespace "$namespace" \
        -o jsonpath='{.data.remote\.yaml}'
    )"
    grep -q 'BatchedPolicy' <<< "$remote_config" ||
      fatal "Batch-size-1 configuration did not map the policy class"
    grep -q 'load_batched_policy' <<< "$remote_config" ||
      fatal "Batch-size-1 configuration did not map the policy loader"
    grep -q 'BATCHED_POLICY_MAX_BATCH' <<< "$remote_config" ||
      fatal "Batch-size-1 configuration did not set the server batch limit"
  fi
  if ! kubectl --context "$kube_context" wait --for=condition=complete \
    "job/$job" --namespace "$namespace" --timeout=1800s; then
    kubectl --context "$kube_context" logs "job/$job" --namespace "$namespace" --all-containers=true || true
    kubectl --context "$kube_context" describe "job/$job" --namespace "$namespace" || true
    fatal "Pi0.5 $mode benchmark failed"
  fi
  kubectl --context "$kube_context" logs "job/$job" --namespace "$namespace" \
    --all-containers=true | tee "$log_file"
  all_json="$(grep '^SYNTHETIC_BENCHMARK all=' "$log_file" | tail -1 | cut -d= -f2-)"
  refill_json="$(grep '^SYNTHETIC_BENCHMARK chunk_refill=' "$log_file" | tail -1 | cut -d= -f2-)"
  [[ -n "$all_json" && -n "$refill_json" ]] || fatal "Pi0.5 $mode benchmark did not emit latency summaries"
  mean_ms["$mode"]="$(jq -r '.mean_ms' <<< "$all_json")"
  p50_ms["$mode"]="$(jq -r '.p50_ms' <<< "$all_json")"
  refill_mean_ms["$mode"]="$(jq -r '.mean_ms' <<< "$refill_json")"
  helm --kube-context "$kube_context" uninstall "$release" --namespace "$namespace" --wait
}

assert_within_percent() {
  local label="$1"
  local actual="$2"
  local reference="$3"
  local percent="$4"
  awk -v actual="$actual" -v reference="$reference" -v percent="$percent" \
    'BEGIN { exit !(actual <= reference * (1 + percent / 100)) }' ||
    fatal "$label latency $actual ms exceeds $reference ms by more than $percent%"
}

for mode in "${selected_modes[@]}"; do
  run_mode "$mode"
done

for mode in "${selected_modes[@]}"; do
  case "$mode" in
    direct)
      assert_within_percent "Direct mean" "${mean_ms[direct]}" 45.481 "$max_regression_percent"
      ;;
    plaintext)
      assert_within_percent "Plaintext mean" "${mean_ms[plaintext]}" 53.258 "$max_regression_percent"
      plaintext_mean_ms="${mean_ms[plaintext]}"
      plaintext_refill_mean_ms="${refill_mean_ms[plaintext]}"
      ;;
    encrypted)
      assert_within_percent "Encrypted mean" "${mean_ms[encrypted]}" 59.186 "$max_regression_percent"
      ;;
  esac
done

if [[ -n "${mean_ms[batch1]:-}" ]]; then
  [[ -n "$plaintext_mean_ms" && -n "$plaintext_refill_mean_ms" ]] ||
    fatal "Batch-size-1 requires plaintext mode or both plaintext reference options"
  assert_within_percent "Batch-size-1 mean" "${mean_ms[batch1]}" "$plaintext_mean_ms" "$batch1_tolerance_percent"
  assert_within_percent \
    "Batch-size-1 refill mean" \
    "${refill_mean_ms[batch1]}" \
    "$plaintext_refill_mean_ms" \
    "$batch1_tolerance_percent"
fi

section "Deployment Summary"
printf '%-12s %12s %12s %16s\n' "Mode" "Mean ms" "p50 ms" "Refill mean ms"
for mode in "${selected_modes[@]}"; do
  printf '%-12s %12s %12s %16s\n' \
    "$mode" "${mean_ms[$mode]}" "${p50_ms[$mode]}" "${refill_mean_ms[$mode]}"
done
print_kv "Kubernetes context" "$kube_context"
print_kv "GPU node" "$node"
print_kv "Image" "$image"
info "Pi0.5 Kubernetes latency validation passed"
