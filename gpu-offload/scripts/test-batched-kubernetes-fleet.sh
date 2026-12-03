#!/usr/bin/env bash
# Benchmark several SO-101 client pods on one batched server against per-client servers
# cspell:ignore mutatingwebhookconfigurations
set -o errexit -o nounset -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || (cd "$SCRIPT_DIR/../.." && pwd))"
# shellcheck source=../../scripts/lib/common.sh
source "$REPO_ROOT/scripts/lib/common.sh"

show_help() {
  cat << EOF
Usage: $(basename "$0") [OPTIONS]

Run the concurrent batching benchmark from several client pods. In "shared" mode
one release owns a batched server and the other releases join it through
offload.server.sharedWorkload. In "perclient" mode every release gets its own
server with batching disabled. The script aggregates throughput, latency, and
the server batch-size histogram, then requires the shared server to stay within
a tolerance of the per-client total.

OPTIONS:
    -h, --help                   Show this help message
    --context NAME               Kubernetes context override
    --namespace NAME             Test namespace (default: $namespace)
    --node NAME                  GPU node; auto-detected when exactly one exists
    --policy-host-path PATH      Policy directory on the node (default: $policy_host_path)
    --policy-pvc NAME            Existing policy PVC instead of a host path
    --policy-path PATH           Container policy path (default: $policy_path)
    --image IMAGE                Test image (default: $image)
    --image-loader TYPE          auto, containerd, k3s, or kind
    --use-existing-image         Skip building and loading the current image
    --pods N                     Client pods per mode (default: $pods)
    --sessions N                 Sessions per pod (default: $sessions)
    --duration SECONDS           Concurrent phase per pod (default: $duration)
    --baseline-calls N           Calls in the single-session baseline (default: $baseline_calls)
    --max-wait-ms N              Batching window on the shared server (default: $max_wait_ms)
    --max-batch N                Largest batch on the shared server (default: $max_batch)
    --modes LIST                 Comma-separated modes: shared, perclient (default: $modes)
    --tolerance-percent N        Allowed shared throughput shortfall (default: $tolerance_percent)
    --encryption BOOL            AES-GCM RPC for per-client mode (default: $encryption)
    --tls BOOL                   Mutual TLS on every RPC connection, both modes (default: $tls)
    --remote-class PATH          Policy class to offload (default: $remote_class)
    --server-replicas N          Shared-server replicas in shared mode (default: $server_replicas)
    --max-sessions N             Session cap per shared-server replica; 0 disables (default: $max_sessions)
    --overflow-server HOST:PORT  Off-cluster batched server a full stage cascades to (shared mode)
    --pressure-url URL           JSON metric endpoint the shared stage consults before taking a load
    --pressure-max N             Cascade while the metric exceeds this value (default: $pressure_max)
    --gpu-memory-max PERCENT     Cascade while the stage GPU memory is above this percentage (0 = off)
    --config-preview             Print configuration and exit

ENVIRONMENT:
    RUN_BATCHED_KUBERNETES_TESTS=true is required to execute cluster workloads.
    BATCHED_TEST_POLICY_HOST_PATH and BATCHED_TEST_POLICY_PVC provide the policy.

NOTES:
    Shared mode runs plaintext RPC unless --tls true: the controller binds each
    AES-GCM key Secret to the workload that created it, so a joining release
    cannot mount the owner's key, while with mutual TLS every release holds its
    own certificate from the controller CA and the shared server accepts it.
    A host-path policy must be listed in the controller's mutate.allowedHostPaths,
    otherwise the webhook drops it from the server pod; prefer --policy-pvc.

EXAMPLES:
    RUN_BATCHED_KUBERNETES_TESTS=true \\
      BATCHED_TEST_POLICY_HOST_PATH=/opt/lerobot/policies/act_so101 \\
      $(basename "$0") --pods 4 --duration 60
EOF
}

short_revision="$(git -C "$REPO_ROOT" rev-parse --short HEAD)"
kube_context="${KUBERNETES_TEST_CONTEXT:-}"
namespace="${BATCHED_TEST_NAMESPACE:-lerobot}"
node="${BATCHED_TEST_NODE:-}"
policy_host_path="${BATCHED_TEST_POLICY_HOST_PATH:-/opt/lerobot/policies/act_so101}"
policy_pvc="${BATCHED_TEST_POLICY_PVC:-}"
policy_path="${BATCHED_TEST_POLICY_PATH:-/policies/act_so101}"
image="${BATCHED_TEST_IMAGE:-lerobot-so101:batched-fleet-$short_revision}"
image_loader="${BATCHED_TEST_IMAGE_LOADER:-auto}"
pods="${BATCHED_TEST_PODS:-4}"
sessions="${BATCHED_TEST_SESSIONS:-1}"
duration="${BATCHED_TEST_DURATION:-60}"
baseline_calls="${BATCHED_TEST_BASELINE_CALLS:-30}"
max_wait_ms="${BATCHED_TEST_MAX_WAIT_MS:-2}"
max_batch="${BATCHED_TEST_MAX_BATCH:-8}"
modes="${BATCHED_TEST_MODES:-shared,perclient}"
tolerance_percent="${BATCHED_TEST_TOLERANCE_PERCENT:-30}"
encryption="${BATCHED_TEST_ENCRYPTION:-true}"
tls="${BATCHED_TEST_TLS:-false}"
remote_class="${BATCHED_TEST_REMOTE_CLASS:-lerobot.policies.act.modeling_act/ACTPolicy}"
server_replicas="${BATCHED_TEST_SERVER_REPLICAS:-1}"
max_sessions="${BATCHED_TEST_MAX_SESSIONS:-0}"
overflow_server="${BATCHED_TEST_OVERFLOW_SERVER:-}"
pressure_url="${BATCHED_TEST_PRESSURE_URL:-}"
pressure_max="${BATCHED_TEST_PRESSURE_MAX:-1.0}"
gpu_memory_max="${BATCHED_TEST_GPU_MEMORY_MAX:-0}"
build_image=true
config_preview=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)              show_help; exit 0 ;;
    --context)              kube_context="$2"; shift 2 ;;
    --namespace)            namespace="$2"; shift 2 ;;
    --node)                 node="$2"; shift 2 ;;
    --policy-host-path)     policy_host_path="$2"; shift 2 ;;
    --policy-pvc)           policy_pvc="$2"; shift 2 ;;
    --policy-path)          policy_path="$2"; shift 2 ;;
    --image)                image="$2"; shift 2 ;;
    --image-loader)         image_loader="$2"; shift 2 ;;
    --use-existing-image)   build_image=false; shift ;;
    --pods)                 pods="$2"; shift 2 ;;
    --sessions)             sessions="$2"; shift 2 ;;
    --duration)             duration="$2"; shift 2 ;;
    --baseline-calls)       baseline_calls="$2"; shift 2 ;;
    --max-wait-ms)          max_wait_ms="$2"; shift 2 ;;
    --max-batch)            max_batch="$2"; shift 2 ;;
    --modes)                modes="$2"; shift 2 ;;
    --tolerance-percent)    tolerance_percent="$2"; shift 2 ;;
    --encryption)           encryption="$2"; shift 2 ;;
    --tls)                  tls="$2"; shift 2 ;;
    --remote-class)         remote_class="$2"; shift 2 ;;
    --server-replicas)      server_replicas="$2"; shift 2 ;;
    --max-sessions)         max_sessions="$2"; shift 2 ;;
    --overflow-server)      overflow_server="$2"; shift 2 ;;
    --pressure-url)         pressure_url="$2"; shift 2 ;;
    --pressure-max)         pressure_max="$2"; shift 2 ;;
    --gpu-memory-max)       gpu_memory_max="$2"; shift 2 ;;
    --config-preview)       config_preview=true; shift ;;
    *)                      fatal "Unknown option: $1" ;;
  esac
done

require_tools docker kubectl helm jq

[[ "$pods" =~ ^[1-9][0-9]*$ ]] || fatal "--pods must be a positive integer"
[[ "$sessions" =~ ^[1-9][0-9]*$ ]] || fatal "--sessions must be a positive integer"
[[ "$encryption" == "true" || "$encryption" == "false" ]] || fatal "--encryption must be true or false"
[[ "$tls" == "true" || "$tls" == "false" ]] || fatal "--tls must be true or false"
[[ "$server_replicas" =~ ^[1-9][0-9]*$ ]] || fatal "--server-replicas must be a positive integer"
[[ "$max_sessions" =~ ^[0-9]+$ ]] || fatal "--max-sessions must be a non-negative integer"
if [[ "$max_sessions" -gt 0 && "$baseline_calls" -gt 0 ]]; then
  # the baseline session would occupy a capped slot on top of the concurrent sessions
  baseline_calls=0
fi

IFS=',' read -r -a selected_modes <<< "$modes"
for mode in "${selected_modes[@]}"; do
  case "$mode" in
    shared|perclient) ;;
    *) fatal "Invalid mode: $mode" ;;
  esac
done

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
  if [[ -n "$policy_pvc" ]]; then
    print_kv "Policy PVC" "$policy_pvc"
  else
    print_kv "Policy host path" "$policy_host_path"
  fi
  print_kv "Policy path" "$policy_path"
  print_kv "Image" "$image"
  print_kv "Build image" "$build_image"
  print_kv "Image loader" "$image_loader"
  print_kv "Modes" "$modes"
  print_kv "Client pods" "$pods"
  print_kv "Sessions per pod" "$sessions"
  print_kv "Concurrent phase" "${duration}s"
  print_kv "Baseline calls" "$baseline_calls"
  print_kv "Batching window" "${max_wait_ms} ms, batch limit $max_batch"
  print_kv "Per-client encryption" "$encryption"
  print_kv "Mutual TLS" "$tls"
  print_kv "Policy class" "$remote_class"
  print_kv "Shared-server replicas" "$server_replicas, session cap $max_sessions"
  print_kv "Overflow server" "${overflow_server:-none}"
  print_kv "Pressure trigger" "${pressure_url:-none} (max $pressure_max), GPU memory max ${gpu_memory_max}%"
  print_kv "Tolerance" "$tolerance_percent%"
  exit 0
fi

[[ "${RUN_BATCHED_KUBERNETES_TESTS:-}" == "true" ]] ||
  fatal "Set RUN_BATCHED_KUBERNETES_TESTS=true to run live batched Kubernetes benchmarks"
[[ -n "$node" ]] || fatal "Set --node or provide exactly one Kubernetes GPU node"
if [[ -n "$policy_pvc" ]]; then
  kubectl --context "$kube_context" get pvc "$policy_pvc" --namespace "$namespace" > /dev/null
fi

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

image_repository="${image%:*}"
image_tag="${image##*:}"
[[ "$image_repository" != "$image_tag" ]] || fatal "--image must include a tag"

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
  fatal "No installed GPU offload mutator was found"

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

load_image() {
  local archive
  archive="$(mktemp --suffix=-batched-fleet.tar)"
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

release_prefix="batched-fleet"
work_dir="$(mktemp -d --suffix=-batched-fleet)"
releases=()

cleanup() {
  local release
  for release in "${releases[@]}"; do
    helm --kube-context "$kube_context" uninstall "$release" --namespace "$namespace" --wait > /dev/null 2>&1 || true
  done
  rm -f "$work_dir"/*.log "$work_dir"/*.json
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

chart="$REPO_ROOT/gpu-offload/examples/so101-real-hardware/charts/lerobot-rollout"

# Per-mode aggregates keyed by mode name.
declare -A total_hz
declare -A mean_ms
declare -A p95_ms
declare -A alone_ms
declare -A batch_sizes
declare -A servers

install_release() {
  local mode="$1"
  local index="$2"
  local release="$3"
  local owner_job="$4"
  local -a args=(
    upgrade --install "$release" "$chart"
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
    --set benchmark.script=batched
    --set "benchmark.sessions=$sessions"
    --set "benchmark.durationSeconds=$duration"
    --set "benchmark.baselineCalls=$baseline_calls"
    --set "rollout.policyPath=$policy_path"
    --set offload.enabled=true
    --set "offload.remoteClass=$remote_class"
    --set offload.rawObservation.enabled=true
    --set offload.logLevel=WARNING
    --set offload.printLogLevel=WARNING
    --set-string "offload.server.nodeSelector.kubernetes\\.io/hostname=$node"
    --set-string "nodeSelector.kubernetes\\.io/hostname=$node"
  )
  args+=(--set "offload.tls=$tls")
  if [[ -n "$policy_pvc" ]]; then
    args+=(--set "policyVolume.existingClaim=$policy_pvc")
  else
    args+=(--set "hostPaths.policy=$policy_host_path")
  fi
  case "$mode" in
    shared)
      args+=(
        --set offload.encryption=false
        --set offload.batched.enabled=true
        --set "offload.batched.maxBatch=$max_batch"
        --set-string "offload.batched.maxWaitMs=$max_wait_ms"
        --set-string offload.batched.logEveryS=15
        --set "offload.batched.maxSessions=$max_sessions"
      )
      if [[ "$index" -eq 1 ]]; then
        args+=(--set "offload.server.replicas=$server_replicas")
        if [[ -n "$overflow_server" ]]; then
          args+=(--set "offload.batched.overflowServers[0]=$overflow_server")
        fi
        if [[ -n "$pressure_url" ]]; then
          args+=(--set "offload.batched.pressureUrl=$pressure_url" --set-string "offload.batched.pressureMax=$pressure_max")
        fi
        args+=(--set "offload.batched.gpuMemoryMaxPercent=$gpu_memory_max")
      fi
      if [[ "$index" -gt 1 ]]; then
        args+=(--set "offload.server.sharedWorkload=$owner_job")
      fi
      ;;
    perclient)
      args+=(
        --set "offload.encryption=$encryption"
        --set offload.batched.enabled=false
      )
      ;;
  esac

  helm --kube-context "$kube_context" status "$release" --namespace "$namespace" > /dev/null 2>&1 &&
    helm --kube-context "$kube_context" uninstall "$release" --namespace "$namespace" --wait
  releases+=("$release")
  wait_for_webhook
  helm "${args[@]}" > /dev/null
}

wait_for_deployment() {
  local deployment="$1"
  local _
  for _ in $(seq 1 180); do
    if kubectl --context "$kube_context" get deployment "$deployment" --namespace "$namespace" > /dev/null 2>&1; then
      kubectl --context "$kube_context" wait --for=condition=available --timeout=300s \
        "deployment/$deployment" --namespace "$namespace" > /dev/null
      return
    fi
    sleep 1
  done
  fatal "Server deployment $deployment was not created"
}

# The webhook copies only allow-listed host paths onto the server. A missing policy
# mount fails much later with an unrelated Hugging Face repo-id error, so check now.
require_server_policy_mount() {
  local deployment="$1"
  local mounted
  mounted="$(
    kubectl --context "$kube_context" get deployment "$deployment" --namespace "$namespace" \
      -o jsonpath='{range .spec.template.spec.containers[0].volumeMounts[*]}{.mountPath}{"\n"}{end}'
  )"
  grep -qx "$policy_path" <<< "$mounted" ||
    fatal "Server $deployment does not mount $policy_path; add the policy host path to the controller's mutate.allowedHostPaths or use --policy-pvc"
}

# A joining release must point its client at the owner's server label; otherwise the
# runtime waits forever for a server that noserverdeployment told the controller not to create.
require_shared_server_label() {
  local job="$1"
  local owner_job="$2"
  local label
  label="$(
    kubectl --context "$kube_context" get "job/$job" --namespace "$namespace" \
      -o jsonpath='{range .spec.template.spec.containers[0].env[?(@.name=="SERVERLABEL")]}{.value}{end}'
  )"
  [[ "$label" == "apprmt=${owner_job}-remote-server" ]] ||
    fatal "$job has SERVERLABEL '$label' instead of the owner's apprmt=${owner_job}-remote-server"
}

# kubectl wait --for=condition=complete blocks until its timeout on a failed Job,
# so poll both terminal conditions instead.
wait_for_job() {
  local job="$1"
  local status
  local _
  for _ in $(seq 1 360); do
    status="$(
      kubectl --context "$kube_context" get "job/$job" --namespace "$namespace" \
        -o jsonpath='{range .status.conditions[*]}{.type}={.status} {end}' 2>/dev/null || true
    )"
    [[ "$status" == *"Complete=True"* || "$status" == *"SuccessCriteriaMet=True"* ]] && return 0
    [[ "$status" == *"Failed=True"* ]] && return 1
    sleep 5
  done
  return 1
}

benchmark_field() {
  local log_file="$1"
  local name="$2"
  grep "^BATCHED_BENCHMARK ${name}=" "$log_file" | tail -1 | cut -d= -f2-
}

run_mode() {
  local mode="$1"
  local owner_release="${release_prefix}-${mode}-1"
  local owner_job="${owner_release}-lerobot-rollout"
  local -a jobs=()
  local index release job log_file concurrent_json baseline_json server_json
  local hz_sum=0 mean_sum=0 p95_max=0 alone_sum=0 sizes="" server_summary=""
  local -a server_locations=()
  local -a baseline_locations=()
  local cascaded_loads=0

  section "Run ${mode} benchmark with ${pods} pod(s) x ${sessions} session(s)"
  for index in $(seq 1 "$pods"); do
    release="${release_prefix}-${mode}-${index}"
    job="${release}-lerobot-rollout"
    jobs+=("$job")
    install_release "$mode" "$index" "$release" "$owner_job"
    if [[ "$mode" == "shared" && "$index" -gt 1 ]]; then
      require_shared_server_label "$job" "$owner_job"
    fi
    if [[ "$mode" == "shared" && "$index" -eq 1 ]]; then
      # joiners look the owner's server up by label, so it must exist before they start
      wait_for_deployment "${owner_job}-remote-server-gpu"
      require_server_policy_mount "${owner_job}-remote-server-gpu"
    fi
  done

  for job in "${jobs[@]}"; do
    wait_for_job "$job" || {
      kubectl --context "$kube_context" logs "job/$job" --namespace "$namespace" --all-containers=true | tail -40 || true
      fatal "$mode benchmark pod $job failed"
    }
  done

  for index in $(seq 1 "$pods"); do
    release="${release_prefix}-${mode}-${index}"
    job="${release}-lerobot-rollout"
    log_file="$work_dir/${mode}-${index}.log"
    kubectl --context "$kube_context" logs "job/$job" --namespace "$namespace" --all-containers=true > "$log_file"
    concurrent_json="$(benchmark_field "$log_file" concurrent)"
    baseline_json="$(benchmark_field "$log_file" baseline)"
    server_json="$(benchmark_field "$log_file" server)"
    [[ -n "$concurrent_json" && -n "$baseline_json" ]] || fatal "$job did not emit benchmark summaries"

    printf '%-22s baseline %8s ms | concurrent %6s calls, %8s Hz, mean %8s ms, p95 %8s ms | batches %s\n' \
      "$job" \
      "$(jq -r '.latency.mean_ms // "n/a"' <<< "$baseline_json")" \
      "$(jq -r '.calls' <<< "$concurrent_json")" \
      "$(jq -r '.throughput_hz' <<< "$concurrent_json")" \
      "$(jq -r '.latency.mean_ms' <<< "$concurrent_json")" \
      "$(jq -r '.latency.p95_ms' <<< "$concurrent_json")" \
      "$(jq -c '.batch_sizes' <<< "$concurrent_json")"

    hz_sum="$(jq -n --argjson a "$hz_sum" --argjson b "$(jq '.throughput_hz' <<< "$concurrent_json")" '$a + $b')"
    mean_sum="$(jq -n --argjson a "$mean_sum" --argjson b "$(jq '.latency.mean_ms' <<< "$concurrent_json")" '$a + $b')"
    p95_max="$(jq -n --argjson a "$p95_max" --argjson b "$(jq '.latency.p95_ms' <<< "$concurrent_json")" '[$a, $b] | max')"
    alone_sum="$(jq -n --argjson a "$alone_sum" --argjson b "$(jq '.latency.mean_ms // 0' <<< "$baseline_json")" '$a + $b')"

    if [[ "$mode" == "shared" ]]; then
      [[ "$(jq -r '.distinct_session_ids' <<< "$concurrent_json")" == "$sessions" ]] ||
        fatal "$job did not receive one batched session per client thread"
      [[ "$server_json" != "null" && -n "$server_json" ]] || fatal "$job could not read server batching statistics"
      # record where each benchmarked session ran: the server record above describes the
      # baseline session, which a pressure trigger can place on a different server
      local session_location
      while IFS= read -r session_location; do
        server_locations+=("$session_location")
      done < <(
        grep "^BATCHED_BENCHMARK session_[0-9]*=" "$log_file" | cut -d= -f2- |
          jq -r '.server.server_location // "unknown"'
      )
      if [[ "$baseline_calls" -gt 0 ]]; then
        baseline_locations+=("$(jq -r '.server_location // "unknown"' <<< "$server_json")")
      fi
      # the last pod to finish has seen every request the shared server handled
      sizes="$(jq -c '.batch_sizes' <<< "$server_json")"
      server_summary="$(jq -r '"\(.requests) requests in \(.batches) batches, \(.forward_ms_per_batch) ms forward per batch"' <<< "$server_json")"
    fi
  done

  total_hz["$mode"]="$(jq -n --argjson a "$hz_sum" '$a * 1000 | round / 1000')"
  mean_ms["$mode"]="$(jq -n --argjson a "$mean_sum" --argjson n "$pods" '$a / $n | . * 1000 | round / 1000')"
  p95_ms["$mode"]="$p95_max"
  alone_ms["$mode"]="$(jq -n --argjson a "$alone_sum" --argjson n "$pods" '$a / $n | . * 1000 | round / 1000')"
  batch_sizes["$mode"]="${sizes:-n/a}"
  servers["$mode"]="${server_summary:-one policy per pod}"

  if [[ "$mode" == "shared" ]]; then
    local distinct_servers
    distinct_servers="$(printf '%s\n' "${server_locations[@]}" | sort -u | wc -l)"
    print_kv "Server pods used" "$distinct_servers (${server_locations[*]})"
    if (( ${#baseline_locations[@]} > 0 )); then
      print_kv "Baseline sessions on" "${baseline_locations[*]}"
    fi
    # server pods log every load they forwarded to a sibling (once per handler; keep the
    # timestamped line only); count them before the uninstall
    cascaded_loads="$(
      kubectl --context "$kube_context" logs --namespace "$namespace" \
        -l "app=${owner_job}-remote-server-gpu" --all-containers=true --tail=-1 2>/dev/null |
        grep -c "INFO remoter.batching.cascade: Server .* cascading load to" || true
    )"
    print_kv "Cascaded loads" "${cascaded_loads:-0} load(s) forwarded to a sibling replica"
    if [[ -n "$pressure_url" ]]; then
      # the metric decides for every load: above the maximum none may stay on the stage
      local pressure_value
      pressure_value="$(curl -fsS --max-time 5 "$pressure_url" 2>/dev/null | jq -r '.pressure // empty' || true)"
      print_kv "Pressure metric" "${pressure_value:-unreadable} (max $pressure_max)"
      if [[ -n "$pressure_value" ]] && awk -v v="$pressure_value" -v m="$pressure_max" 'BEGIN { exit !(v > m) }'; then
        [[ "${cascaded_loads:-0}" -ge $((pods * sessions)) ]] ||
          fatal "Pressure $pressure_value exceeds $pressure_max but only ${cascaded_loads:-0} of $((pods * sessions)) loads cascaded"
        if [[ -n "$overflow_server" && "$server_replicas" -eq 1 ]]; then
          printf '%s\n' "${server_locations[@]}" | grep -vqx "$overflow_server" &&
            fatal "Pressure $pressure_value exceeds $pressure_max but a session stayed on the stage instead of overflow server $overflow_server"
        fi
      fi
    fi
    if [[ "$max_sessions" -gt 0 ]]; then
      # with a cap, the cascade must spread sessions across replicas instead of failing loads
      local expected=$(( pods * sessions < server_replicas ? pods * sessions : server_replicas ))
      if [[ -n "$overflow_server" ]]; then
        if (( pods * sessions > server_replicas * max_sessions )); then
          # the replicas cannot host every session, so at least one must have overflowed
          printf '%s\n' "${server_locations[@]}" | grep -qx "$overflow_server" ||
            fatal "Replicas are full at $server_replicas x $max_sessions sessions but no session reached overflow server $overflow_server"
        fi
      else
        (( pods * sessions <= server_replicas * max_sessions )) ||
          fatal "$((pods * sessions)) sessions exceed $server_replicas replicas x $max_sessions cap; the fleet cannot host them"
        [[ "$distinct_servers" -ge "$expected" ]] ||
          fatal "Session cap $max_sessions should have spread $((pods * sessions)) sessions over $expected server pods, saw $distinct_servers"
      fi
    elif [[ $((pods * sessions)) -gt 1 && "$server_replicas" -eq 1 ]]; then
      # an overflow server keeps its histogram for its whole lifetime and the run does not
      # control when its sessions overlap, so batching is only asserted for sessions on the stage
      if [[ -z "$overflow_server" ]] || ! printf '%s\n' "${server_locations[@]}" | grep -qx "$overflow_server"; then
        [[ "$(jq -r 'to_entries | map(.key | tonumber) | max // 0' <<< "$sizes")" -ge 2 ]] ||
          fatal "Shared server never formed a batch of two or more with $((pods * sessions)) concurrent sessions"
      fi
    fi
  fi

  for release in "${releases[@]}"; do
    helm --kube-context "$kube_context" uninstall "$release" --namespace "$namespace" --wait > /dev/null 2>&1 || true
  done
  releases=()
}

for mode in "${selected_modes[@]}"; do
  run_mode "$mode"
done

if [[ -n "${total_hz[shared]:-}" && -n "${total_hz[perclient]:-}" ]]; then
  jq -n --argjson shared "${total_hz[shared]}" --argjson perclient "${total_hz[perclient]}" \
    --argjson percent "$tolerance_percent" \
    'if $shared >= $perclient * (1 - $percent / 100) then empty else error("short") end' > /dev/null 2>&1 ||
    fatal "Shared server throughput ${total_hz[shared]} Hz is more than ${tolerance_percent}% below per-client ${total_hz[perclient]} Hz"
fi

section "Batched Fleet Summary"
printf '%-10s %10s %14s %12s %10s  %s\n' "Mode" "Alone ms" "Concurrent ms" "p95 ms" "Total Hz" "Server"
for mode in "${selected_modes[@]}"; do
  printf '%-10s %10s %14s %12s %10s  %s\n' \
    "$mode" "${alone_ms[$mode]}" "${mean_ms[$mode]}" "${p95_ms[$mode]}" "${total_hz[$mode]}" "${servers[$mode]}"
done
for mode in "${selected_modes[@]}"; do
  print_kv "Batch sizes ($mode)" "${batch_sizes[$mode]}"
done
print_kv "Kubernetes context" "$kube_context"
print_kv "GPU node" "$node"
print_kv "Image" "$image"
print_kv "Client pods x sessions" "${pods} x ${sessions}"
print_kv "Policy class" "$remote_class"
info "Batched fleet benchmark passed"
