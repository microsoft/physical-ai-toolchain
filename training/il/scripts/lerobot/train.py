"""LeRobot training orchestrator with MLflow tracking.

Runs lerobot-train as a subprocess while capturing stdout to parse training
metrics and log them to MLflow. Collects system metrics (CPU, GPU, memory, disk)
and uploads checkpoints periodically. ``TRACKING_BACKEND`` selects the tracking
server and model registry; ``none`` trains without tracking or registration.

Default tracking flags follow the installed LeRobot version: ``--wandb.enable=false``
before 0.7.0 and ``--trackio.enable=false`` from 0.7.0 onward.

Usage:
    python -m training.il.scripts.lerobot.train [lerobot-train args...]

Environment variables:
    DATASET_REPO_ID: HuggingFace dataset repository.
    DATASET_DIR: Local dataset directory that replaces the Hub download.
    POLICY_TYPE: Policy architecture (act, diffusion, smolvla).
    POLICY_PATH: Pretrained policy to fine-tune (HuggingFace repo or local directory).
    POLICY_PATH_REVISION: Commit SHA pinning a HuggingFace POLICY_PATH.
    RENAME_MAP: JSON object mapping dataset feature keys to the pretrained policy's.
    OUTPUT_DIR: Container output directory.
    JOB_NAME: Job identifier.
    SYSTEM_METRICS: Enable system metrics collection (default: true).
    REGISTER_CHECKPOINT: Model name for checkpoint registration (needs a tracking backend).
    EXPERIMENT_NAME: MLflow experiment name.
    TRACKING_BACKEND: ``azureml`` (default), ``mlflow``, or ``none``.
    MLFLOW_TRACKING_URI: MLflow server for the ``mlflow`` backend.
    AZURE_SUBSCRIPTION_ID, AZURE_RESOURCE_GROUP, AZUREML_WORKSPACE_NAME: Azure context for ``azureml``.
    MIXED_PRECISION: Accelerate mixed-precision mode (``no``/``fp16``/``bf16``).
        Explicit mixed precision uses Accelerate on both single-GPU and
        multi-GPU runs. Under Accelerate the lerobot ``--policy.use_amp`` flag
        is ignored.

The number of GPUs is detected at runtime via ``torch.cuda.device_count()`` --
i.e., from the GPU devices the job container can see. On AzureML-on-Kubernetes
that is driven by the ``InstanceType``'s ``nvidia.com/gpu`` request; on managed
``AmlCompute`` it is the cluster VM SKU's GPU count. Multi-GPU runs use
``accelerate launch --multi_gpu --num_processes=N``. Single-GPU runs also use
Accelerate when explicit mixed precision is requested, without ``--multi_gpu``.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from importlib.metadata import version
from pathlib import Path
from typing import Any

from packaging.version import Version

from training.il.scripts.lerobot._env import dataset_source
from training.utils.tracking import mlflow_module_for, resolve_tracking_backend_name

EXIT_SUCCESS = 0
EXIT_FAILURE = 1

_DIRECT_LEROBOT_FLAG = "--run-lerobot-direct"

# LeRobot log line pattern:
# step:200 smpl:2K ep:4 epch:0.31 loss:6.938 grdn:155.563 lr:1.0e-05 updt_s:0.324 data_s:0.011
_LOG_PATTERN = re.compile(
    r"step:(\d+\.?\d*K?)\s+"
    r"smpl:(\d+\.?\d*K?)\s+"
    r"ep:(\d+\.?\d*K?)\s+"
    r"epch:([\d.]+)\s+"
    r"loss:([\d.]+)\s+"
    r"grdn:([\d.]+)\s+"
    r"lr:([\d.e+-]+)\s+"
    r"updt_s:([\d.]+)\s+"
    r"data_s:([\d.]+)"
)

_VAL_PATTERN = re.compile(r"val[_/]loss[:\s]+([\d.]+)")
_CUDA_PEAK_PATTERN = re.compile(
    r"\[CUDA-PEAK\]\s+allocated_bytes=(\d+)\s+reserved_bytes=(\d+)\s+duration_seconds=([\d.]+)"
)
# LeRobot PI loaders print one of these and return a randomly initialized policy instead of raising.
_PRETRAINED_LOAD_FAILURES = (
    "Returning model without loading pretrained weights",
    "Warning: Could not load state dict:",
)

CHECKPOINT_CHECK_INTERVAL = 60
SYSTEM_METRICS_INTERVAL = 30

# Grace window after SIGTERM/SIGINT before escalating to SIGKILL on the whole
# subprocess group. Accelerate spawns one worker per rank; without a process
# group kill the wrapper can return while ranks linger and hold GPU memory.
_PROCESS_GROUP_KILL_GRACE_S = 15

_VALID_MIXED_PRECISION = {"no", "fp16", "bf16"}


def _sync_checkpoint_output(output_dir: Path) -> None:
    """Mirror ``output_dir/checkpoints/`` into ``$AZURE_ML_OUTPUT_CHECKPOINTS`` if set.

    Azure ML exports ``AZURE_ML_OUTPUT_<NAME>`` for each ``uri_folder`` output
    declared on the job; whatever lands in that directory is uploaded to the
    named output's blob path at job end. No-op when the env var is unset
    (e.g., local runs) or when there is nothing to copy.
    """

    target = os.environ.get("AZURE_ML_OUTPUT_CHECKPOINTS")
    if not target:
        return

    source = output_dir / "checkpoints"
    if not source.exists():
        return

    destination = Path(target)
    try:
        if destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(source, destination, dirs_exist_ok=True)
        print(f"[AzureML] Copied checkpoints to {destination}")
    except Exception as exc:
        print(f"[AzureML] Failed to copy checkpoints to {destination}: {exc}")


def _detect_num_gpus() -> int:
    """Detect the number of CUDA devices visible to the job container.

    ``torch.cuda.device_count()`` reports exactly what the container can see,
    which on AzureML-on-Kubernetes is the pod's ``nvidia.com/gpu`` request
    (set by the chosen ``InstanceType``) and on managed ``AmlCompute`` is the
    cluster VM SKU's GPU count. For MIG-sliced SKUs (e.g., RTX PRO 6000 with
    ``mig.strategy=single``) this counts slices, which is what Accelerate
    wants for ``--num_processes``.

    Returns 1 when ``torch`` is not importable (unit-test environments) so the
    rest of the wrapper still functions deterministically.
    """
    try:
        import torch
    except ImportError:
        print("[GPU-DETECT] torch not importable; assuming 1 GPU (single-process launch)")
        return 1

    count = torch.cuda.device_count()
    cuda_visible = os.environ.get("CUDA_VISIBLE_DEVICES", "<unset>")
    print(f"[GPU-DETECT] torch.cuda.device_count()={count}, CUDA_VISIBLE_DEVICES={cuda_visible}")
    return max(count, 1)


def _read_mixed_precision() -> str:
    """Parse MIXED_PRECISION env var; default 'no'; raise on invalid input."""
    raw = os.environ.get("MIXED_PRECISION", "no").strip().lower() or "no"
    if raw not in _VALID_MIXED_PRECISION:
        raise RuntimeError(f"MIXED_PRECISION must be one of {sorted(_VALID_MIXED_PRECISION)} (got {raw!r})")
    return raw


def _resolve_lerobot_train() -> str:
    """Resolve the lerobot-train console script path.

    `accelerate launch` requires an absolute script path as its target. The
    venv is activated by azureml-train-entry.sh before this module runs, so
    `shutil.which` is the canonical lookup. Fall back to the documented venv
    location if PATH is unexpectedly clean.
    """
    resolved = shutil.which("lerobot-train")
    if resolved:
        return resolved
    fallback = Path("/opt/lerobot-venv/bin/lerobot-train")
    if fallback.exists():
        return str(fallback)
    raise RuntimeError(
        "lerobot-train console script not found on PATH or at /opt/lerobot-venv/bin. "
        "Verify the entrypoint activated the uv-managed venv."
    )


def _instrumented_vla_command(cmd: list[str], num_gpus: int, mixed_precision: str) -> list[str]:
    """Launch LeRobot through an instrumented Accelerate worker."""
    if not cmd or cmd[0] != "lerobot-train":
        raise RuntimeError(f"Expected cmd to start with 'lerobot-train' (got {cmd[:1]})")
    accelerate_args = ["accelerate", "launch"]
    if num_gpus > 1:
        accelerate_args.append("--multi_gpu")
    accelerate_args.extend((f"--num_processes={num_gpus}", f"--mixed_precision={mixed_precision}"))
    return [
        *accelerate_args,
        "--module",
        "training.il.scripts.lerobot.train",
        _DIRECT_LEROBOT_FLAG,
        *cmd[1:],
    ]


def _run_lerobot_direct(args: list[str]) -> int:
    """Run LeRobot in-process and emit CUDA peaks owned by this process."""
    import torch

    from lerobot.scripts import lerobot_train
    from training.vla.scripts.pretrained_load import require_complete_pretrained_load

    has_cuda = torch.cuda.is_available()
    if has_cuda:
        torch.cuda.reset_peak_memory_stats()
    started_at = time.perf_counter()
    try:
        sys.argv = ["lerobot-train", *args]
        with require_complete_pretrained_load(lerobot_train):
            result = lerobot_train.main()
        return result if isinstance(result, int) else EXIT_SUCCESS
    finally:
        if has_cuda:
            torch.cuda.synchronize()
            duration = time.perf_counter() - started_at
            print(
                "[CUDA-PEAK] "
                f"allocated_bytes={torch.cuda.max_memory_allocated()} "
                f"reserved_bytes={torch.cuda.max_memory_reserved()} "
                f"duration_seconds={duration:.6f}",
                flush=True,
            )


def _wrap_with_accelerate(cmd: list[str], num_gpus: int, mixed_precision: str) -> list[str]:
    """Prepend Accelerate launch flags for single-node training.

    Assumes ``cmd[0] == 'lerobot-train'``. Replaces it with the resolved
    absolute path so accelerate launches the right entrypoint.
    """
    if not cmd or cmd[0] != "lerobot-train":
        raise RuntimeError(f"Expected cmd to start with 'lerobot-train' (got {cmd[:1]})")

    accelerate_args = [
        "accelerate",
        "launch",
    ]
    if num_gpus > 1:
        accelerate_args.append("--multi_gpu")
    accelerate_args.append(f"--num_processes={num_gpus}")
    # Default mixed_precision is 'no' (script-level default); pass through
    # explicitly so accelerate's environment config never overrides it.
    accelerate_args.append(f"--mixed_precision={mixed_precision}")

    return [*accelerate_args, _resolve_lerobot_train(), *cmd[1:]]


def _strip_use_amp(args: list[str]) -> list[str]:
    """Drop --policy.use_amp[=...] when training under Accelerate.

    Per HF guide: ``--policy.use_amp`` is only honored when NOT using
    Accelerate; under Accelerate, mixed precision is controlled by
    ``--mixed_precision``. Stripping prevents lerobot-train from silently
    diverging between launch modes.
    """
    cleaned: list[str] = []
    skipped = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--policy.use_amp" or arg.startswith("--policy.use_amp="):
            skipped = True
            # Bare form is followed by a value; consume it.
            if arg == "--policy.use_amp" and i + 1 < len(args):
                i += 2
                continue
            i += 1
            continue
        cleaned.append(arg)
        i += 1
    if skipped:
        print("[ACCELERATE] WARNING: stripped --policy.use_amp; mixed precision is set via --mixed_precision")
    return cleaned


def _parse_k_value(val: str) -> float:
    """Parse values like '2K' to 2000."""
    if val.endswith("K"):
        return float(val[:-1]) * 1000
    return float(val)


def _resolve_log_step(step_token: str, last_logged_step: int | None, log_frequency: int) -> int:
    """Resolve the exact optimizer step from LeRobot's formatted log token."""
    if log_frequency <= 0:
        raise ValueError(f"log_frequency must be positive, got {log_frequency}")
    if step_token.endswith("K") and last_logged_step is not None:
        return last_logged_step + log_frequency
    return int(_parse_k_value(step_token))


def _init_system_collector() -> Any | None:
    """Initialize system metrics collector if enabled and dependencies available."""
    if os.environ.get("SYSTEM_METRICS", "true").lower() != "true":
        return None

    try:
        from training.utils.metrics import SystemMetricsCollector

        collector = SystemMetricsCollector(collect_gpu=True, collect_disk=True)
        print("[System] System metrics collection initialized")
        return collector
    except ImportError:
        pass

    # Fallback: try direct psutil/pynvml import (container without training.utils)
    try:
        import psutil

        class _FallbackCollector:
            def __init__(self) -> None:
                self._gpu_available = False
                self._gpu_handles: list = []
                try:
                    import pynvml

                    pynvml.nvmlInit()
                    count = pynvml.nvmlDeviceGetCount()
                    self._gpu_handles = [pynvml.nvmlDeviceGetHandleByIndex(i) for i in range(count)]
                    self._gpu_available = True
                    print(f"[System] GPU metrics enabled for {count} device(s)")
                except Exception as exc:
                    print(f"[System] GPU metrics unavailable: {exc}")

            def collect_metrics(self) -> dict[str, float]:
                metrics: dict[str, float] = {}
                try:
                    metrics["system/cpu_utilization_percentage"] = psutil.cpu_percent(interval=None)
                    mem = psutil.virtual_memory()
                    metrics["system/memory_used_megabytes"] = mem.used / (1024 * 1024)
                    metrics["system/memory_percent"] = mem.percent
                    disk = psutil.disk_usage("/")
                    metrics["system/disk_used_gigabytes"] = disk.used / (1024**3)
                    metrics["system/disk_percent"] = disk.percent
                except Exception:
                    pass  # Non-critical: skip CPU/memory metrics if collection fails

                if self._gpu_available:
                    import pynvml

                    for i, handle in enumerate(self._gpu_handles):
                        try:
                            util = pynvml.nvmlDeviceGetUtilizationRates(handle)
                            metrics[f"system/gpu_{i}_utilization_percentage"] = float(util.gpu)
                            mem_info = pynvml.nvmlDeviceGetMemoryInfo(handle)
                            metrics[f"system/gpu_{i}_memory_used_megabytes"] = mem_info.used / (1024 * 1024)
                            metrics[f"system/gpu_{i}_memory_percent"] = (mem_info.used / mem_info.total) * 100
                            power = pynvml.nvmlDeviceGetPowerUsage(handle)
                            metrics[f"system/gpu_{i}_power_watts"] = power / 1000
                        except Exception:
                            pass  # Non-critical: skip individual GPU metrics on transient NVML errors
                return metrics

        collector = _FallbackCollector()
        print("[System] System metrics collection initialized (fallback)")
        return collector

    except ImportError:
        print("[System] psutil not available, skipping system metrics")
        return None


def _resolve_policy_path() -> str:
    """Return a local directory for ``POLICY_PATH``, downloading a Hub policy at its pinned revision.

    LeRobot's ``--policy.path`` takes no revision, so a Hub policy is fetched into the Hugging Face cache at
    ``POLICY_PATH_REVISION`` first and passed as that local snapshot.
    """
    source = os.environ.get("POLICY_PATH", "").strip()
    if not source or Path(source).is_dir():
        return source
    from huggingface_hub import snapshot_download

    revision = os.environ.get("POLICY_PATH_REVISION", "").strip() or None
    local_path = snapshot_download(repo_id=source, revision=revision)
    print(f"[Policy] Downloaded {source}@{revision or 'main'} to {local_path}")
    return local_path


def _build_train_params(num_gpus: int) -> dict[str, str]:
    """Build parameter dict from environment for MLflow logging.

    ``num_gpus`` is the runtime-detected device count (caller's responsibility);
    passed in so all callers in this module agree on the same value.
    """
    batch_size_raw = os.environ.get("BATCH_SIZE", "32")
    try:
        effective_bs = int(batch_size_raw) * num_gpus
    except ValueError:
        effective_bs = -1  # Non-numeric BATCH_SIZE (e.g., unset placeholder); skip computation.

    params = {
        "dataset_repo_id": os.environ.get("DATASET_REPO_ID", ""),
        "policy_type": os.environ.get("POLICY_TYPE", "act"),
        "job_name": os.environ.get("JOB_NAME", ""),
        "policy_repo_id": os.environ.get("POLICY_REPO_ID", ""),
        "training_steps": os.environ.get("TRAINING_STEPS", "100000"),
        "batch_size": batch_size_raw,
        "learning_rate": os.environ.get("LEARNING_RATE", "1e-4"),
        "lr_warmup_steps": os.environ.get("LR_WARMUP_STEPS", "1000"),
        "save_freq": os.environ.get("SAVE_FREQ", "5000"),
        "val_split": os.environ.get("VAL_SPLIT", "0.1"),
        "system_metrics": os.environ.get("SYSTEM_METRICS", "true"),
        "num_gpus": str(num_gpus),
        "mixed_precision": _read_mixed_precision(),
        "distributed": str(num_gpus > 1).lower(),
    }
    if effective_bs > 0:
        params["effective_batch_size"] = str(effective_bs)
    return params


def run_training(
    cmd: list[str],
    source: str = "osmo-lerobot-training",
    num_gpus: int = 1,
    tracking_backend: str | None = None,
) -> int:
    """Execute lerobot-train and log metrics to MLflow.

    Args:
        cmd: Full command to execute (e.g., ["lerobot-train", "--dataset.repo_id=..."]).
        source: Source tag for checkpoint registration.
        num_gpus: Detected GPU count, logged with the run parameters.
        tracking_backend: Tracking backend name; ``None`` reads ``TRACKING_BACKEND``. With ``none`` the run
            logs nothing and checkpoints stay in ``OUTPUT_DIR``.

    Returns:
        Process exit code.
    """
    from training.il.scripts.lerobot.checkpoints import upload_new_checkpoints

    tracking_enabled = resolve_tracking_backend_name(tracking_backend) != "none"
    mlflow = mlflow_module_for(tracking_backend)

    system_collector = _init_system_collector()
    output_dir = Path(os.environ.get("OUTPUT_DIR", "/workspace/outputs/train"))
    uploaded_checkpoints: set[str] = set()
    last_checkpoint_check = 0.0
    last_system_check = 0.0
    last_logged_step: int | None = None
    log_frequency = int(os.environ.get("LOG_FREQ", "200"))
    pretrained_load_failed = False
    peak_allocated_bytes = 0
    peak_reserved_bytes = 0
    training_duration_seconds = 0.0

    def upload_checkpoints(run: Any) -> None:
        if tracking_enabled:
            upload_new_checkpoints(run, output_dir, uploaded_checkpoints, source=source)

    # AzureML jobs auto-create an MLflow run and expose its ID in MLFLOW_RUN_ID.
    # mlflow.start_run() picks it up automatically when no args are passed; passing
    # a run_name in that case fails because the existing run is already named.
    start_run_kwargs: dict = {}
    if not os.environ.get("MLFLOW_RUN_ID"):
        start_run_kwargs["run_name"] = os.environ.get("JOB_NAME", "lerobot-training")

    with mlflow.start_run(**start_run_kwargs) as run:
        if tracking_enabled:
            print(f"[MLflow] Run ID: {run.info.run_id}")

        params = _build_train_params(num_gpus)
        mlflow.log_params(params)

        # Lineage tags: dataset -> run -> registered model. These are visible
        # in the MLflow Run UI under "Tags" and are queryable via the SDK.
        mixed_precision_tag = _read_mixed_precision()
        lineage_tags: dict[str, str] = {
            "lerobot.framework": "lerobot",
            "lerobot.policy_type": os.environ.get("POLICY_TYPE", "act"),
            "lerobot.job_name": os.environ.get("JOB_NAME", ""),
            "lerobot.num_gpus": str(num_gpus),
            "lerobot.mixed_precision": mixed_precision_tag,
            "lerobot.distributed": str(num_gpus > 1).lower(),
        }
        if os.environ.get("DATASET_REPO_ID"):
            lineage_tags["dataset.repo_id"] = os.environ["DATASET_REPO_ID"]
        source_kind = dataset_source()
        if source_kind == "local":
            lineage_tags["dataset.source"] = "local"
            lineage_tags["dataset.dir"] = os.environ["DATASET_DIR"].strip()
        elif source_kind == "blob":
            lineage_tags["dataset.source"] = "azure-blob"
        elif os.environ.get("DATASET_REPO_ID"):
            lineage_tags["dataset.source"] = "huggingface"
        if os.environ.get("REGISTER_CHECKPOINT"):
            lineage_tags["model.register_name"] = os.environ["REGISTER_CHECKPOINT"]
        if pretrained := os.environ.get("POLICY_PATH", "").strip():
            lineage_tags["policy.pretrained_path"] = pretrained
            if revision := os.environ.get("POLICY_PATH_REVISION", "").strip():
                lineage_tags["policy.pretrained_revision"] = revision
        warm_start_source = os.environ.get("INIT_FROM_POLICY_MODEL_SOURCE", "")
        if warm_start_source:
            lineage_tags["warm_start.source"] = warm_start_source
            # Submission script enforces that azureml: URIs use NAME:VERSION
            # with a numeric version. Anything else is a fully-qualified URL
            # (azureml://... or https://...) and is left unparsed.
            match = re.match(r"^azureml:([^/:][^:]*):(\d+)$", warm_start_source)
            if match:
                lineage_tags["warm_start.model_name"] = match.group(1)
                lineage_tags["warm_start.model_version"] = match.group(2)
        mlflow.set_tags(lineage_tags)

        print(f"[MLflow] Starting training: {' '.join(cmd)}")
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            # Detach into a new session so the whole accelerate launch tree
            # (launcher + N worker ranks) can be reaped via os.killpg from the
            # signal handler. Without this, accelerate child ranks survive
            # process.terminate() and keep GPU memory pinned on preemption.
            start_new_session=True,
        )

        def signal_handler(signum: int, frame: object) -> None:
            print(f"[MLflow] Received signal {signum}, terminating subprocess group then mirroring checkpoints...")
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=_PROCESS_GROUP_KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                print(
                    f"[MLflow] Subprocess group did not exit after "
                    f"{_PROCESS_GROUP_KILL_GRACE_S}s; escalating to SIGKILL"
                )
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
            # Workers are now quiescent; safe to read the on-disk checkpoint tree
            # without risking partial-file mirrors. Doing the copy before kill
            # would race accelerate workers still writing to checkpoint shards
            # and could mirror a half-written destination.
            with contextlib.suppress(Exception):
                upload_checkpoints(run)
            with contextlib.suppress(Exception):
                _sync_checkpoint_output(output_dir)

        signal.signal(signal.SIGTERM, signal_handler)
        signal.signal(signal.SIGINT, signal_handler)

        assert process.stdout is not None
        for line in process.stdout:
            print(line, end="", flush=True)
            current_time = time.time()

            if not pretrained_load_failed and any(marker in line for marker in _PRETRAINED_LOAD_FAILURES):
                pretrained_load_failed = True
                print("[MLflow] Pretrained policy load failed; terminating training subprocess group", flush=True)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)

            match = _LOG_PATTERN.search(line)
            if match:
                step = _resolve_log_step(match.group(1), last_logged_step, log_frequency)
                last_logged_step = step
                metrics = {
                    "train/samples": _parse_k_value(match.group(2)),
                    "train/episodes": _parse_k_value(match.group(3)),
                    "train/epoch": float(match.group(4)),
                    "train/loss": float(match.group(5)),
                    "train/grad_norm": float(match.group(6)),
                    "train/learning_rate": float(match.group(7)),
                    "train/update_time_s": float(match.group(8)),
                    "train/data_time_s": float(match.group(9)),
                }

                if system_collector and current_time - last_system_check > SYSTEM_METRICS_INTERVAL:
                    last_system_check = current_time
                    with contextlib.suppress(Exception):
                        metrics.update(system_collector.collect_metrics())

                mlflow.log_metrics(metrics, step=step)

                if current_time - last_checkpoint_check > CHECKPOINT_CHECK_INTERVAL:
                    last_checkpoint_check = current_time
                    upload_checkpoints(run)

            val_match = _VAL_PATTERN.search(line)
            if val_match:
                with contextlib.suppress(Exception):
                    mlflow.log_metric("val/loss", float(val_match.group(1)))

            cuda_peak_match = _CUDA_PEAK_PATTERN.search(line)
            if cuda_peak_match:
                peak_allocated_bytes = max(peak_allocated_bytes, int(cuda_peak_match.group(1)))
                peak_reserved_bytes = max(peak_reserved_bytes, int(cuda_peak_match.group(2)))
                training_duration_seconds = max(training_duration_seconds, float(cuda_peak_match.group(3)))

        process.wait()

        if training_duration_seconds > 0:
            peak_metrics = {
                "system/cuda_peak_allocated_bytes": float(peak_allocated_bytes),
                "system/cuda_peak_reserved_bytes": float(peak_reserved_bytes),
                "train/duration_seconds": training_duration_seconds,
            }
            with contextlib.suppress(ValueError):
                steps = int(os.environ["TRAINING_STEPS"])
                batch_size = int(os.environ["BATCH_SIZE"])
                peak_metrics["train/throughput_samples_per_second"] = (
                    steps * batch_size * num_gpus / training_duration_seconds
                )
            mlflow.log_metrics(peak_metrics)

        if tracking_enabled:
            print("[MLflow] Uploading final checkpoints...")
        upload_checkpoints(run)
        _sync_checkpoint_output(output_dir)

        mlflow.log_param("output_dir", str(output_dir))

        if process.returncode != 0 or pretrained_load_failed:
            mlflow.set_tag("training_status", "failed")
            failure_reason = (
                "pretrained policy weights were not loaded"
                if pretrained_load_failed
                else f"subprocess returned {process.returncode}"
            )
            print(f"[MLflow] Training failed: {failure_reason}")
        else:
            mlflow.set_tag("training_status", "completed")

    print("[MLflow] Run completed" if tracking_enabled else f"[Tracking] Training finished; outputs in {output_dir}")
    if pretrained_load_failed:
        return EXIT_FAILURE
    return process.returncode or EXIT_SUCCESS


def main() -> int:
    """Main entry point for LeRobot MLflow training wrapper.

    Bootstraps the selected tracking backend, builds the lerobot-train command
    from environment variables and CLI arguments, runs training, and registers
    checkpoints.
    """
    from training.il.scripts.lerobot.bootstrap import authenticate_huggingface, bootstrap_mlflow
    from training.il.scripts.lerobot.checkpoints import register_final_checkpoint

    # Bootstrap
    hf_user = authenticate_huggingface()

    policy_type = os.environ.get("POLICY_TYPE", "act")
    job_name = os.environ.get("JOB_NAME") or f"lerobot-{policy_type}-training"

    tracking = bootstrap_mlflow(
        experiment_name=os.environ.get("EXPERIMENT_NAME", ""),
        policy_type=policy_type,
        job_name=job_name,
    )
    if tracking.backend == "none" and os.environ.get("REGISTER_CHECKPOINT"):
        print(
            "[ERROR] REGISTER_CHECKPOINT needs a model registry; unset it or set TRACKING_BACKEND to azureml or mlflow",
            file=sys.stderr,
        )
        return EXIT_FAILURE

    # Load MLflow config into environment
    config_path = Path("/tmp/mlflow_config.env")
    if tracking.backend != "none" and config_path.exists():
        for line in config_path.read_text().strip().splitlines():
            key, _, value = line.partition("=")
            if key and value:
                os.environ[key] = value

    # Build training command
    cmd = ["lerobot-train"]

    # Forward CLI args (anything passed after script name)
    cmd.extend(sys.argv[1:])

    # Add env-based arguments if not already in CLI args
    cli_text = " ".join(sys.argv[1:])

    if "--dataset.repo_id" not in cli_text:
        dataset_repo_id = os.environ.get("DATASET_REPO_ID", "")
        if dataset_repo_id:
            cmd.append(f"--dataset.repo_id={dataset_repo_id}")

    # lerobot rejects --policy.path together with --policy.type; when fine-tuning or
    # warm-starting (--policy.path is present) the type is read from the loaded config.json.
    policy_path = "" if "--policy.path" in cli_text else _resolve_policy_path()
    if policy_path:
        cmd.append(f"--policy.path={policy_path}")
    elif "--policy.type" not in cli_text and "--policy.path" not in cli_text:
        cmd.append(f"--policy.type={policy_type}")

    rename_map = os.environ.get("RENAME_MAP", "").strip()
    if rename_map and "--rename_map" not in cli_text:
        cmd.append(f"--rename_map={rename_map}")

    if "--output_dir" not in cli_text:
        output_dir = os.environ.get("OUTPUT_DIR", "/workspace/outputs/train")
        cmd.append(f"--output_dir={output_dir}")

    if "--job_name" not in cli_text:
        cmd.append(f"--job_name={job_name}")

    if "--policy.device" not in cli_text:
        cmd.append("--policy.device=cuda")

    if "--wandb" not in cli_text:
        if Version(version("lerobot")) < Version("0.7.0"):
            cmd.append("--wandb.enable=false")
        elif "--trackio" not in cli_text:
            cmd.append("--trackio.enable=false")

    # Policy repo ID
    if "--policy.repo_id" not in cli_text:
        policy_repo_id = os.environ.get("POLICY_REPO_ID", "")
        if policy_repo_id:
            cmd.append(f"--policy.repo_id={policy_repo_id}")
        elif hf_user:
            default_repo = f"{hf_user}/{job_name}"
            print(f"Auto-derived policy.repo_id: {default_repo}")
            cmd.append(f"--policy.repo_id={default_repo}")

    # Training hyperparameters from environment
    env_arg_map = {
        "DATASET_REVISION": "--dataset.revision",
        "TRAINING_STEPS": "--steps",
        "BATCH_SIZE": "--batch_size",
        "LEARNING_RATE": "--policy.optimizer_lr",
        "EVAL_FREQ": "--env_eval_freq",
        "SAVE_FREQ": "--save_freq",
        "LOG_FREQ": "--log_freq",
        "POLICY_DTYPE": "--policy.dtype",
    }
    for env_var, arg_name in env_arg_map.items():
        if arg_name not in cli_text:
            value = os.environ.get(env_var, "")
            if value:
                cmd.append(f"{arg_name}={value}")

    if "--policy.gradient_checkpointing" not in cli_text:
        gradient_checkpointing = os.environ.get("GRADIENT_CHECKPOINTING", "").lower()
        if gradient_checkpointing == "true":
            cmd.append("--policy.gradient_checkpointing=true")

    if "--policy.train_expert_only" not in cli_text:
        train_expert_only = os.environ.get("TRAIN_EXPERT_ONLY", "")
        if train_expert_only:
            cmd.append(f"--policy.train_expert_only={train_expert_only}")

    # Source tag for MLflow lineage: {platform}-lerobot-{datasource}.
    # AZUREML_RUN_ID is set automatically by Azure ML on job pods; absent on OSMO.
    # The datasource is local, blob, or hf on either platform.
    platform = "azureml" if os.environ.get("AZUREML_RUN_ID") else "osmo"
    source = f"{platform}-lerobot-{dataset_source()}"

    # Detect the GPU count visible to the job container
    # (AzureML-on-Kubernetes: pod's `nvidia.com/gpu` request via InstanceType;
    # AmlCompute: cluster VM SKU's GPU count). Use Accelerate for multi-GPU
    # execution and whenever explicit mixed precision is requested.
    num_gpus = _detect_num_gpus()
    mixed_precision = _read_mixed_precision()
    if os.environ.get("VLA_MODEL_ADAPTER"):
        cmd = _strip_use_amp(cmd)
        cmd = _instrumented_vla_command(cmd, num_gpus=num_gpus, mixed_precision=mixed_precision)
        print(f"[CUDA-PEAK] Instrumented VLA run: num_gpus={num_gpus}, mixed_precision={mixed_precision}")
    elif num_gpus > 1 or mixed_precision != "no":
        cmd = _strip_use_amp(cmd)
        cmd = _wrap_with_accelerate(cmd, num_gpus=num_gpus, mixed_precision=mixed_precision)
        print(f"[ACCELERATE] Run: num_gpus={num_gpus}, mixed_precision={mixed_precision}")
    else:
        print("[ACCELERATE] Single-GPU run: launching lerobot-train directly")

    # Run training
    exit_code = run_training(cmd, source=source, num_gpus=num_gpus, tracking_backend=tracking.backend)

    # Post-training checkpoint registration
    if exit_code == EXIT_SUCCESS and os.environ.get("REGISTER_CHECKPOINT"):
        exit_code = register_final_checkpoint()

    return exit_code


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == _DIRECT_LEROBOT_FLAG:
        sys.exit(_run_lerobot_direct(sys.argv[2:]))
    sys.exit(main())
