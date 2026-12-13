#!/usr/bin/env bash
# GPU-free import smoke for a training/evaluation domain.
# Installs a domain's locked dependencies and imports it to catch syntax,
# import, dependency-resolution, and interpreter/ABI regressions without a GPU.
#
#   cpu   mode: standard runner; CPU torch wheels via `uv --torch-backend cpu`.
#               Catches syntax/import/resolution errors on every PR.
#   image mode: run INSIDE the domain's real runtime container; installs the
#               PR's committed lock exactly as production does and imports the
#               domain on the real interpreter. Catches the interpreter/ABI-at-
#               import class. Expects the repository mounted at the CWD.
# cspell:ignore redir
set -o errexit -o nounset -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || (cd "$SCRIPT_DIR/../.." && pwd))"
# shellcheck source=../../scripts/lib/common.sh
source "$REPO_ROOT/scripts/lib/common.sh"

# Pinned uv for in-container bootstrap, mirroring training/rl/scripts/setup_isaac_runtime.sh.
UV_VERSION="0.12.20"
UV_SHA256="6590717592ace991ff83a63fef799e3ad9d33ecc8f96c5d6bdd732496e79337f"

show_help() {
    cat << EOF
Usage: $(basename "$0") DOMAIN [OPTIONS]

Install a domain's locked dependencies and import it, GPU-free.

DOMAIN:
    rl            Reinforcement learning (training/rl), Python 3.12
    il            Imitation learning / LeRobot (training/il/lerobot), Python 3.12
    vla           Vision-language-action / LeRobot (training/vla/lerobot), Python 3.12
    evaluation    Software-in-the-loop evaluation (evaluation), Python 3.12
    vlm-judge     VLM-as-judge optional runtime (evaluation/vlm_judge), Python 3.12
    osmo-replay   OSMO-to-AzureML replay mirror (workflows/osmo), Python 3.11
    gpu-smoke     Azure ML GPU smoke job (training/smoke), Python 3.11, cpu mode only
    azureml-register  Azure ML register-model component (workflows/azureml/scripts), Python 3.12, cpu mode only
    osmo-proxy    Azure ML-to-OSMO proxy job (workflows/azureml/osmo-proxy), Python 3.12, cpu mode only

OPTIONS:
    -m, --mode MODE    cpu (default) or image
    -h, --help         Show this help message

EXAMPLES:
    $(basename "$0") rl --mode cpu
    $(basename "$0") il --mode image
EOF
}

# Defaults
domain=""
mode="cpu"

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h | --help) show_help; exit 0 ;;
        -m | --mode) mode="$2"; shift 2 ;;
        -*) fatal "Unknown option: $1" ;;
        *)
            [[ -z "$domain" ]] || fatal "Unexpected argument: $1"
            domain="$1"
            shift
            ;;
    esac
done

[[ -n "$domain" ]] || { show_help; fatal "DOMAIN is required"; }
[[ "$mode" == "cpu" || "$mode" == "image" ]] || fatal "Invalid mode: $mode (expected cpu or image)"

#------------------------------------------------------------------------------
# Per-domain configuration
#------------------------------------------------------------------------------
# project    Directory holding the domain's pyproject.toml + uv.lock.
# py_version Interpreter the domain targets (matches its requires-python).
# probe      Import probe run AFTER install; non-zero exit fails the smoke.
# has_image  Whether the domain has a production runtime image for --mode image.

declare project py_version
declare -a export_args probe
has_image=true

case "$domain" in
    rl)
        project="training/rl"
        py_version="3.12"
        # Import the heavy framework stack (the #809 ABI surface) plus the
        # first-party entrypoint. launch.py defers Isaac/skrl imports, so a bare
        # module import would not exercise the ABI the gate exists to catch.
        # tensordict and the RSL-RL runners are imported the way train.py and
        # SIL replay import them ("import rsl_rl" alone is not enough: the
        # package __init__ is empty). The Isaac image install uses --no-deps with
        # torch excluded, so pip never checks tensordict's declared torch floor
        # against the image's torch; the smoke therefore checks it explicitly,
        # which is the only class of failure an import cannot reveal (#2199).
        probe=(-c "import numpy, torch, skrl; from tensordict import TensorDict; from rsl_rl.runners import OnPolicyRunner; import training.rl.scripts.launch
import importlib.metadata as md, sys
from packaging.requirements import Requirement
for raw in md.requires('tensordict') or ():
    req = Requirement(raw)
    if req.name.lower() == 'torch' and not req.specifier.contains(torch.__version__, prereleases=True):
        sys.exit(f'tensordict {md.version(\"tensordict\")} requires {req}, but torch {torch.__version__} is installed (see #2199)')")
        ;;
    il)
        project="training/il/lerobot"
        py_version="3.12"
        # Import the policy-specific dependency surface plus the first-party
        # module. train.py.main() has side effects, so do not execute it.
        probe=(-c "import torch, lerobot; from diffusers.schedulers.scheduling_ddpm import DDPMScheduler; from lerobot.policies.diffusion.modeling_diffusion import DiffusionPolicy; import training.il.scripts.lerobot.train")
        ;;
    vla)
        project="training/vla/lerobot"
        py_version="3.12"
        if [[ "$mode" == "image" ]]; then
            probe=(-c "import torch, torchcodec, transformers; from torchcodec.decoders import VideoDecoder; import lerobot.policies.pi0.configuration_pi0")
        else
            probe=(-c "import torch, transformers; import lerobot.policies.pi0.configuration_pi0")
        fi
        ;;
    evaluation)
        project="evaluation"
        py_version="3.12"
        if [[ "$mode" == "image" ]]; then
            probe=(-c "import av, numpy, torch, torchvision; from diffusers.schedulers.scheduling_ddpm import DDPMScheduler; from lerobot.policies.diffusion.modeling_diffusion import DiffusionPolicy; import evaluation.sil.policy_evaluation")
        else
            probe=(-c "import numpy, torch, torchvision; from diffusers.schedulers.scheduling_ddpm import DDPMScheduler; from lerobot.policies.diffusion.modeling_diffusion import DiffusionPolicy; import evaluation.sil.policy_evaluation")
        fi
        ;;
    osmo-replay)
        project="workflows/osmo"
        py_version="3.11"
        probe=(-c "import azure.ai.ml, azure.identity, azureml.mlflow, mlflow, tbparse; import training.utils.aml_mirror")
        ;;
    vlm-judge)
        project="."
        py_version="3.12"
        has_image=false
        probe=(-c "import torch, torchvision, transformers; from transformers import AutoProcessor; import evaluation.vlm_judge.agent, physical_ai_dataset_io")
        ;;
    gpu-smoke)
        project="training/smoke"
        py_version="3.11"
        has_image=false
        # torch comes from the job's container image, so the probe imports the
        # Azure/MLflow stack and the first-party module, whose imports are lazy.
        probe=(-c "import azure.ai.ml, azure.identity, azure.storage.blob, azureml.mlflow, mlflow, jwt; import training.smoke.scripts.azureml_gpu_smoke")
        ;;
    azureml-register)
        project="workflows/azureml/scripts"
        py_version="3.12"
        has_image=false
        # register_model.py reads job environment variables at import, so probe
        # only its dependency surface.
        probe=(-c "import azure.ai.ml, azure.identity")
        ;;
    osmo-proxy)
        project="workflows/azureml/osmo-proxy"
        py_version="3.12"
        has_image=false
        # GitPython refuses to import without a git binary, which the CPU image lacks.
        probe=(-c "import importlib.util, os; os.environ.setdefault('GIT_PYTHON_REFRESH', 'quiet'); import requests, yaml, git, mlflow, azureml.mlflow, azure.ai.ml, azure.identity; spec = importlib.util.spec_from_file_location('osmo_proxy', 'workflows/azureml/osmo-proxy/osmo_proxy.py'); spec.loader.exec_module(importlib.util.module_from_spec(spec))")
        ;;
    *) fatal "Unknown domain: $domain (expected rl, il, vla, evaluation, vlm-judge, osmo-replay, gpu-smoke, azureml-register, or osmo-proxy)" ;;
esac

[[ "$mode" == "cpu" || "$has_image" == "true" ]] || fatal "${domain} has no runtime-image smoke; use --mode cpu"

export_args=(--frozen --no-hashes --no-emit-project --project "$project")
[[ "$domain" == "vlm-judge" ]] && export_args+=(--package physical-ai-vlm-judge --extra qwen3-vl --no-default-groups --no-emit-workspace)

ensure_uv() {
    # Bootstrap a pinned uv inside a container that lacks it (image mode).
    command -v uv &> /dev/null && return 0
    info "Installing uv ${UV_VERSION}"
    local temp_dir archive http_code curl_exit attempt retryable
    temp_dir="$(mktemp -d)"
    archive="${temp_dir}/uv.tar.gz"
    for attempt in 1 2 3; do
        # pinning-ignore: UV_SHA256 is verified after retries and before extraction
        if http_code="$(curl -LsSf --proto '=https' --proto-redir '=https' \
            --connect-timeout 10 --max-time 35 -w '%{http_code}' \
            "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-x86_64-unknown-linux-gnu.tar.gz" \
            -o "$archive")"; then
            curl_exit=0
        else
            curl_exit=$?
        fi
        if (( curl_exit == 0 )) && [[ "$http_code" == "200" ]]; then
            break
        fi
        retryable=false
        if (( curl_exit == 22 )) && { [[ "$http_code" == "408" || "$http_code" == "429" ]] ||
            [[ "$http_code" =~ ^5[0-9][0-9]$ ]]; }; then
            retryable=true
        elif [[ "$http_code" == "000" ]] && [[ "$curl_exit" =~ ^(5|6|7|28|52|55|56)$ ]]; then
            retryable=true
        fi
        rm -f -- "$archive"
        if [[ "$retryable" != true || "$attempt" -eq 3 ]]; then
            rmdir -- "$temp_dir"
            fatal "uv download failed (curl exit ${curl_exit}, HTTP ${http_code}, attempt ${attempt}/3)"
        fi
        sleep 2
    done
    if ! echo "${UV_SHA256}  ${archive}" | sha256sum -c --quiet -; then
        rm -f -- "$archive"
        rmdir -- "$temp_dir"
        fatal "uv archive checksum mismatch"
    fi
    if ! tar -tzf "$archive" > /dev/null || ! tar -xzf "$archive" -C "$temp_dir" ||
        [[ ! -f "${temp_dir}/uv-x86_64-unknown-linux-gnu/uv" ]]; then
        rm -rf -- "$temp_dir"
        fatal "uv archive is invalid: ${archive}"
    fi
    if ! mkdir -p "${HOME}/.local/bin" ||
        ! install -m 0755 "${temp_dir}/uv-x86_64-unknown-linux-gnu/uv" "${HOME}/.local/bin/uv"; then
        rm -rf -- "$temp_dir"
        fatal "uv installation failed"
    fi
    rm -rf -- "$temp_dir"
    export PATH="${HOME}/.local/bin:${PATH}"
}

#------------------------------------------------------------------------------
# CPU mode: fresh CPU-wheel resolve on a standard runner
#------------------------------------------------------------------------------
smoke_cpu() {
    if [[ "$(uname -s)/$(uname -m)" != "Linux/x86_64" ]]; then
        fatal "CPU smoke installs the linux/x86_64 lock; on this host run it in Docker: shared/ci/smoke-image.sh ${domain} --mode cpu"
    fi
    local venv="/tmp/smoke-venv-${domain}"
    section "CPU import smoke: ${domain}"
    uv venv --clear --python "$py_version" "$venv"
    export VIRTUAL_ENV="$venv"
    export PATH="${venv}/bin:${PATH}"

    # Install the committed dependency versions without CUDA runtime packages.
    # Remove the CUDA local-version suffix so --torch-backend selects CPU wheels.
    local requirements="/tmp/smoke-requirements-${domain}.txt"
    uv export "${export_args[@]}" > "$requirements"
    grep -vE '^(nvidia-|cuda-|torchcodec==)' "$requirements" \
        | sed -E '/^(torch|torchvision)==/ s/\+cu[0-9]+//' \
        | uv --directory "$project" pip install --torch-backend cpu --no-cache-dir --no-deps --requirement -

    if [[ "$domain" == "vlm-judge" ]]; then
        uv pip install --python "${venv}/bin/python" --no-deps \
            "$REPO_ROOT/data-management/dataset-io" "$REPO_ROOT/evaluation/vlm_judge"
    fi

    run_probe "${venv}/bin/python"
}

#------------------------------------------------------------------------------
# Image mode: production lock install on the real interpreter, in-container
#------------------------------------------------------------------------------
smoke_image() {
    section "Runtime-image import smoke: ${domain}"

    local python_exec runtime_project="$project"
    local isaac_provided_re='^(torch|torchvision|triton|cuda-bindings|cuda-pathfinder|cuda-toolkit|nvidia-(cu|nccl|nvjitlink|nvshmem|nvtx)[a-z0-9.-]*)=='
    local -a install_args
    local runtime_site_packages
    if [[ "$domain" == "il" || "$domain" == "vla" || "$domain" == "evaluation" ]]; then
        # Published PyTorch images ship Python 3.11; LeRobot needs >= 3.12.
        # Provision 3.12 in a venv, exactly as the production entry scripts do.
        local venv="/tmp/smoke-venv-${domain}"
        if [[ "$domain" == "evaluation" ]]; then
            runtime_project="training/il/lerobot"
        fi
        uv python install "$py_version"
        uv venv --clear --python "$py_version" "$venv"
        export VIRTUAL_ENV="$venv"
        export PATH="${venv}/bin:${PATH}"
        python_exec="${venv}/bin/python"
        # LeRobot runtime entrypoints install directly from the source-aware lock.
        uv sync --active --frozen --no-config --no-install-project --project "$runtime_project"
    elif [[ "$domain" == "osmo-replay" ]]; then
        python_exec="python3"
        local requirements="/tmp/smoke-requirements-${domain}.txt"
        uv export --frozen --no-hashes --no-emit-project --project "$project" > "$requirements"
        "$python_exec" -m pip install --no-cache-dir --no-deps --requirement "$requirements"
    else
        # RL: the Isaac Lab kit interpreter is the production runtime.
        python_exec="/isaac-sim/kit/python/bin/python3"
        [[ -x "$python_exec" ]] || python_exec="python3"
        export UV_PYTHON="$python_exec"
        if [[ -w "$($python_exec -c 'import site; print(site.getsitepackages()[0])')" ]]; then
            install_args=(--no-cache-dir --no-deps --reinstall --system --requirement -)
        else
            runtime_site_packages="/tmp/smoke-runtime-site-packages-${domain}"
            rm -rf "$runtime_site_packages"
            mkdir -p "$runtime_site_packages"
            export PYTHONPATH="${runtime_site_packages}:${PYTHONPATH:-}"
            install_args=(--no-cache-dir --no-deps --reinstall --target "$runtime_site_packages" --requirement -)
        fi

        # Preserve the container's matched Torch/CUDA stack, as in production.
        uv export --frozen --no-hashes --no-emit-project --project "$project" \
            | grep -Ev "$isaac_provided_re" \
            | uv pip install --no-config "${install_args[@]}"
    fi

    run_probe "$python_exec"
}

run_probe() {
    local python_exec="$1"
    info "Probe: ${python_exec} ${probe[*]}"
    if [[ "$domain" == "vlm-judge" ]]; then
        "$python_exec" -I "${probe[@]}"
        return
    fi
    PYTHONPATH="${REPO_ROOT}:${PYTHONPATH:-}" "$python_exec" "${probe[@]}"
    if [[ "$domain" == "il" ]]; then
        local runtime_check="$REPO_ROOT/training/il/lerobot/tests/validate_dataset_runtime.py"
        info "Dataset runtime check: ${python_exec} ${runtime_check}"
        PYTHONPATH="${REPO_ROOT}:${PYTHONPATH:-}" "$python_exec" "$runtime_check"
    fi
}

#------------------------------------------------------------------------------
# Main
#------------------------------------------------------------------------------
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    cd "$REPO_ROOT"

    # Bootstrap uv when absent (in-container image mode); no-op when setup-uv
    # already provided it (CPU mode on the runner).
    ensure_uv

    if [[ "$mode" == "cpu" ]]; then
        smoke_cpu
    else
        smoke_image
    fi

    section "Smoke Summary"
    print_kv "Domain" "$domain"
    print_kv "Mode" "$mode"
    print_kv "Project" "$project"
    print_kv "Python" "$py_version"
    info "Import smoke passed"
fi
