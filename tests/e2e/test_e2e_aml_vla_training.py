"""
End-to-end test for the Azure ML VLA calibration sweep and training pipeline.

Registers a synthetic LeRobot dataset as an immutable Azure ML asset, runs the
standalone calibration sweep with SmolVLA, binds the selected trial's outputs to
the training pipeline, and verifies that training used the recommended
micro-batch and produced a SmolVLA candidate.

Calibration and training upload the local ``training/`` directory and bind the
calibration workload to a fingerprint of that uploaded code. The test records
the current ``HEAD`` as ``code_revision`` and requires a clean ``training/``
tree so the declared revision describes the uploaded code.

```shell
uv run pytest -o addopts='' -vv -s -m e2e tests/e2e/test_e2e_aml_vla_training.py
```
"""

from __future__ import annotations

import base64
import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

from tests.e2e._aml import (
    AzureMLCompute,
    AzureMLJob,
    AzureMLWorkspace,
    cancel_aml_job,
    download_aml_job_output,
    require_gpu_instance_type,
    resolve_aml_pipeline_step,
    resolve_aml_sweep_best_child,
    submit_aml_vla_calibration_sweep,
    submit_aml_vla_pipeline,
    wait_until_aml_completed,
    wait_until_aml_started,
)
from tests.e2e._common import log_e2e, run_command
from tests.e2e._lerobot_dataset import register_synthetic_lerobot_data_asset

_SMOLVLA_REPO_ID = "lerobot/smolvla_base"
_SMOLVLA_REVISION = "d9f33c94a60fb382c90dea2164c96845bd955e28"
_CODE_REPOSITORY = "https://github.com/microsoft/physical-ai-toolchain.git"
_RENAME_MAP = {"observation.image": "observation.images.camera1"}


def _repository_revision(repo_root: Path) -> str:
    result = run_command(["git", "rev-parse", "HEAD"], cwd=repo_root)
    revision = result.stdout.strip()
    if result.returncode != 0 or len(revision) != 40:
        raise AssertionError("Unable to resolve the repository commit for VLA training")
    status = run_command(["git", "status", "--porcelain", "--", "training"], cwd=repo_root)
    if status.returncode != 0 or status.stdout.strip():
        raise AssertionError("Commit or stash training/ changes so code_revision describes the uploaded code")
    return revision


def _load_output_json(job: AzureMLJob, repo_root: Path, output_name: str, filename: str, root: Path) -> Any:
    download_root = root / output_name
    download_aml_job_output(job, repo_root, output_name, download_root)
    matches = list(download_root.rglob(filename))
    if len(matches) != 1:
        raise AssertionError(f"Expected one {filename!r} in output {output_name!r}, found {len(matches)}")
    return json.loads(matches[0].read_text(encoding="utf-8"))


@pytest.mark.e2e
def test_aml_vla_calibrated_training_e2e(
    request: pytest.FixtureRequest,
    aml_workspace: AzureMLWorkspace,
    aml_compute_target: AzureMLCompute,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    revision = _repository_revision(repo_root)
    instance_type = require_gpu_instance_type(aml_compute_target, repo_root, category="vla", scripts=())
    if not instance_type:
        pytest.fail("VLA verification requires a named GPU instance type; set E2E_AML_INSTANCE_TYPE_VLA", pytrace=False)
    dataset_asset = register_synthetic_lerobot_data_asset(request, repo_root, aml_workspace)
    pipeline_path = repo_root / "training/vla/workflows/azureml/vla-training-pipeline.yaml"
    vla_inputs = {
        "dataset.path": dataset_asset,
        "dataset_asset_id": dataset_asset,
        "dataset_repo_id": "e2e/synthetic-pusht",
        "video_backend": "torchcodec",
        "policy_type": "smolvla",
        "init_from_policy_hf_repo_id": _SMOLVLA_REPO_ID,
        "init_from_policy_hf_revision": _SMOLVLA_REVISION,
        "adapter_name": "lerobot-smolvla",
        "code_repository": _CODE_REPOSITORY,
        "code_revision": revision,
        "train_expert_only": "true",
        "gradient_checkpointing": "false",
        "use_imagenet_stats": "false",
        "mixed_precision": "bf16",
        "policy_dtype": "none",
        "rename_map_b64": base64.b64encode(json.dumps(_RENAME_MAP).encode("utf-8")).decode("ascii"),
    }
    jobs: list[AzureMLJob] = []

    def cleanup() -> None:
        for job in reversed(jobs):
            cancel_aml_job(job, repo_root)

    request.addfinalizer(cleanup)

    sweep_job = submit_aml_vla_calibration_sweep(
        repo_root,
        aml_workspace,
        compute_target=aml_compute_target.name,
        instance_type=instance_type,
        vla_inputs=vla_inputs,
        headroom_fraction=0.1,
    )
    jobs.append(sweep_job)
    wait_until_aml_started(sweep_job, repo_root, timeout_minutes=15, poll_interval_seconds=30)
    wait_until_aml_completed(sweep_job, repo_root, timeout_minutes=180, poll_interval_seconds=60)
    calibration_trial = resolve_aml_sweep_best_child(sweep_job, repo_root)

    training_job = submit_aml_vla_pipeline(
        repo_root,
        aml_workspace,
        compute_target=aml_compute_target.name,
        instance_type=instance_type,
        vla_inputs=vla_inputs,
        calibration_trial=calibration_trial,
        pipeline_contract_fingerprint=hashlib.sha256(pipeline_path.read_bytes()).hexdigest(),
        training_steps=2,
    )
    jobs.append(training_job)
    wait_until_aml_started(training_job, repo_root, timeout_minutes=15, poll_interval_seconds=30)
    wait_until_aml_completed(training_job, repo_root, timeout_minutes=90, poll_interval_seconds=30)

    _verify_training_outputs(repo_root, calibration_trial, training_job, tmp_path)


def _verify_training_outputs(
    repo_root: Path, calibration_trial: AzureMLJob, training_job: AzureMLJob, tmp_path: Path
) -> None:
    training_step = resolve_aml_pipeline_step(training_job, repo_root, "training_step")
    calibration_report = _load_output_json(
        calibration_trial, repo_root, "calibration_report", "calibration-report.json", tmp_path
    )
    training_record = _load_output_json(training_step, repo_root, "training_record", "training-record.json", tmp_path)
    candidate_manifest = _load_output_json(
        training_step, repo_root, "candidate_manifest", "candidate-manifest.json", tmp_path
    )

    lock = (repo_root / "training/vla/lerobot/uv.lock").read_bytes()
    runtime = calibration_report["workload"]["runtime"]
    assert runtime["lock_sha256"] == hashlib.sha256(lock).hexdigest()
    (pandas_version,) = (p["version"] for p in tomllib.loads(lock.decode())["package"] if p["name"] == "pandas")
    assert runtime["pandas"] == pandas_version
    assert runtime["video_backend"] == "torchcodec"
    recommended_batch = calibration_report["recommendation"]["micro_batch_size"]
    assert any(
        trial["outcome"] == "success"
        and trial["micro_batch_size"] == recommended_batch
        and trial["optimizer_steps"] == 1
        and trial["peak_allocated_bytes"] > 0
        for trial in calibration_report["candidate_results"]
    )
    assert training_record["kind"] == "run"
    assert training_record["effective_batch"]["micro_batch_per_rank"] == recommended_batch
    assert candidate_manifest["kind"] == "candidate"
    assert candidate_manifest["policy_type"] == "smolvla"
    assert training_record["identities"]["checkpoints"]
    files = {entry["path"]: entry["sha256"] for entry in candidate_manifest["files"]}
    for name in ("config.json", "model.safetensors"):
        assert files[name] and files[name] != hashlib.sha256(b"").hexdigest(), f"Empty checkpoint file: {name}"
    log_e2e(f"AzureML VLA training passed: pandas={pandas_version}, torchcodec, micro_batch_size={recommended_batch}")
