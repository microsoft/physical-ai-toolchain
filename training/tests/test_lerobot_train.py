"""Tests for training/il/scripts/lerobot/train.py."""

from __future__ import annotations

import contextlib
import json
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from conftest import load_training_module
from pytest_mock import MockerFixture

_MOD = load_training_module(
    "training_il_scripts_lerobot_train",
    "training/il/scripts/lerobot/train.py",
)
_ENV = sys.modules[_MOD.append_default_tracking_flag.__module__]


@pytest.fixture
def fake_mlflow(monkeypatch):
    mlflow = ModuleType("mlflow")
    run_ctx = SimpleNamespace(info=SimpleNamespace(run_id="run-abc"))

    class _RunCM:
        def __enter__(self):
            return run_ctx

        def __exit__(self, *a):
            return False

    mlflow.start_run = MagicMock(return_value=_RunCM())
    mlflow.log_params = MagicMock()
    mlflow.log_metrics = MagicMock()
    mlflow.log_metric = MagicMock()
    mlflow.log_param = MagicMock()
    mlflow.set_tag = MagicMock()
    mlflow.set_tags = MagicMock()
    monkeypatch.setitem(sys.modules, "mlflow", mlflow)
    return mlflow


@pytest.fixture
def fake_checkpoints(monkeypatch):
    mod = ModuleType("training.il.scripts.lerobot.checkpoints")
    mod.upload_new_checkpoints = MagicMock()
    mod.register_final_checkpoint = MagicMock(return_value=0)
    monkeypatch.setitem(sys.modules, "training.il.scripts.lerobot.checkpoints", mod)
    return mod


@pytest.fixture
def fake_bootstrap(monkeypatch):
    mod = ModuleType("training.il.scripts.lerobot.bootstrap")
    mod.authenticate_huggingface = MagicMock(return_value="hf-user")
    mod.bootstrap_mlflow = MagicMock(
        return_value=SimpleNamespace(tracking_uri="azureml://tracking", experiment_name="exp", backend="azureml")
    )
    monkeypatch.setitem(sys.modules, "training.il.scripts.lerobot.bootstrap", mod)
    return mod


class TestParseKValue:
    def test_with_k_suffix(self):
        assert _MOD._parse_k_value("2K") == 2000.0

    def test_without_suffix(self):
        assert _MOD._parse_k_value("100") == 100.0

    def test_decimal_with_k(self):
        assert _MOD._parse_k_value("1.5K") == 1500.0


class TestSyncCheckpointOutput:
    """``_sync_checkpoint_output`` mirrors ``OUTPUT_DIR/checkpoints/`` into the
    AzureML ``checkpoints`` named output (env var ``AZURE_ML_OUTPUT_CHECKPOINTS``)."""

    def test_no_target_does_nothing(self, tmp_path, monkeypatch):
        monkeypatch.delenv("AZURE_ML_OUTPUT_CHECKPOINTS", raising=False)
        (tmp_path / "checkpoints").mkdir()
        _MOD._sync_checkpoint_output(tmp_path)

    def test_missing_source_does_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AZURE_ML_OUTPUT_CHECKPOINTS", str(tmp_path / "out"))
        _MOD._sync_checkpoint_output(tmp_path)
        assert not (tmp_path / "out").exists()

    def test_copies_to_destination(self, tmp_path, monkeypatch):
        src = tmp_path / "checkpoints"
        src.mkdir()
        (src / "ckpt.safetensors").write_text("data")
        dest = tmp_path / "out"
        monkeypatch.setenv("AZURE_ML_OUTPUT_CHECKPOINTS", str(dest))

        _MOD._sync_checkpoint_output(tmp_path)

        assert (dest / "ckpt.safetensors").read_text() == "data"

    def test_replaces_existing_destination(self, tmp_path, monkeypatch):
        src = tmp_path / "checkpoints"
        src.mkdir()
        (src / "new.safetensors").write_text("new")
        dest = tmp_path / "out"
        dest.mkdir()
        (dest / "stale.safetensors").write_text("stale")
        monkeypatch.setenv("AZURE_ML_OUTPUT_CHECKPOINTS", str(dest))

        _MOD._sync_checkpoint_output(tmp_path)

        assert (dest / "new.safetensors").exists()
        assert not (dest / "stale.safetensors").exists()

    def test_swallows_copy_errors(self, tmp_path, monkeypatch):
        (tmp_path / "checkpoints").mkdir()
        monkeypatch.setenv("AZURE_ML_OUTPUT_CHECKPOINTS", str(tmp_path / "out"))
        monkeypatch.setattr(_MOD.shutil, "copytree", MagicMock(side_effect=OSError("denied")))
        # Should not raise.
        _MOD._sync_checkpoint_output(tmp_path)


class TestInitSystemCollector:
    def test_disabled_via_env(self, monkeypatch):
        monkeypatch.setenv("SYSTEM_METRICS", "false")
        assert _MOD._init_system_collector() is None

    def test_uses_training_utils_when_available(self, monkeypatch):
        monkeypatch.setenv("SYSTEM_METRICS", "true")
        utils_pkg = ModuleType("training.utils")
        metrics_mod = ModuleType("training.utils.metrics")
        sentinel = MagicMock(name="collector-instance")
        metrics_mod.SystemMetricsCollector = MagicMock(return_value=sentinel)
        monkeypatch.setitem(sys.modules, "training.utils", utils_pkg)
        monkeypatch.setitem(sys.modules, "training.utils.metrics", metrics_mod)
        result = _MOD._init_system_collector()
        assert result is sentinel

    def test_falls_back_to_psutil(self, monkeypatch):
        monkeypatch.setenv("SYSTEM_METRICS", "true")
        # Force training.utils.metrics import to fail
        monkeypatch.setitem(sys.modules, "training.utils.metrics", None)
        psutil_mod = ModuleType("psutil")
        psutil_mod.cpu_percent = MagicMock(return_value=10.0)
        psutil_mod.virtual_memory = MagicMock(return_value=SimpleNamespace(used=1024 * 1024, percent=25.0))
        psutil_mod.disk_usage = MagicMock(return_value=SimpleNamespace(used=1024**3, percent=50.0))
        monkeypatch.setitem(sys.modules, "psutil", psutil_mod)
        # Pynvml import will fail naturally
        monkeypatch.setitem(sys.modules, "pynvml", None)
        collector = _MOD._init_system_collector()
        assert collector is not None
        m = collector.collect_metrics()
        assert "system/cpu_utilization_percentage" in m
        assert "system/memory_used_megabytes" in m
        assert "system/disk_used_gigabytes" in m

    def test_fallback_with_pynvml(self, monkeypatch):
        monkeypatch.setenv("SYSTEM_METRICS", "true")
        monkeypatch.setitem(sys.modules, "training.utils.metrics", None)
        psutil_mod = ModuleType("psutil")
        psutil_mod.cpu_percent = MagicMock(return_value=10.0)
        psutil_mod.virtual_memory = MagicMock(return_value=SimpleNamespace(used=1024 * 1024, percent=25.0))
        psutil_mod.disk_usage = MagicMock(return_value=SimpleNamespace(used=1024**3, percent=50.0))
        monkeypatch.setitem(sys.modules, "psutil", psutil_mod)
        pynvml_mod = ModuleType("pynvml")
        pynvml_mod.nvmlInit = MagicMock()
        pynvml_mod.nvmlDeviceGetCount = MagicMock(return_value=1)
        handle = object()
        pynvml_mod.nvmlDeviceGetHandleByIndex = MagicMock(return_value=handle)
        pynvml_mod.nvmlDeviceGetUtilizationRates = MagicMock(return_value=SimpleNamespace(gpu=42))
        pynvml_mod.nvmlDeviceGetMemoryInfo = MagicMock(
            return_value=SimpleNamespace(used=2 * 1024 * 1024, total=4 * 1024 * 1024)
        )
        pynvml_mod.nvmlDeviceGetPowerUsage = MagicMock(return_value=125000)
        monkeypatch.setitem(sys.modules, "pynvml", pynvml_mod)
        collector = _MOD._init_system_collector()
        m = collector.collect_metrics()
        assert m["system/gpu_0_utilization_percentage"] == 42.0
        assert m["system/gpu_0_power_watts"] == 125.0

    def test_returns_none_when_psutil_missing(self, monkeypatch):
        monkeypatch.setenv("SYSTEM_METRICS", "true")
        monkeypatch.setitem(sys.modules, "training.utils.metrics", None)
        monkeypatch.setitem(sys.modules, "psutil", None)
        assert _MOD._init_system_collector() is None


class TestBuildTrainParams:
    def test_defaults(self, monkeypatch):
        for var in (
            "DATASET_REPO_ID",
            "POLICY_TYPE",
            "JOB_NAME",
            "POLICY_REPO_ID",
            "TRAINING_STEPS",
            "BATCH_SIZE",
            "LEARNING_RATE",
            "LR_WARMUP_STEPS",
            "SAVE_FREQ",
            "VAL_SPLIT",
            "SYSTEM_METRICS",
            "MIXED_PRECISION",
        ):
            monkeypatch.delenv(var, raising=False)
        params = _MOD._build_train_params(num_gpus=1)
        assert params["policy_type"] == "act"
        assert params["training_steps"] == "100000"
        assert params["batch_size"] == "32"
        assert params["num_gpus"] == "1"
        assert params["mixed_precision"] == "no"
        assert params["distributed"] == "false"
        assert params["effective_batch_size"] == "32"

    def test_multi_gpu_scales_effective_batch_size(self, monkeypatch):
        monkeypatch.setenv("POLICY_TYPE", "diffusion")
        monkeypatch.setenv("TRAINING_STEPS", "50000")
        monkeypatch.setenv("BATCH_SIZE", "64")
        monkeypatch.setenv("MIXED_PRECISION", "bf16")
        params = _MOD._build_train_params(num_gpus=4)
        assert params["policy_type"] == "diffusion"
        assert params["training_steps"] == "50000"
        assert params["batch_size"] == "64"
        assert params["num_gpus"] == "4"
        assert params["mixed_precision"] == "bf16"
        assert params["distributed"] == "true"
        assert params["effective_batch_size"] == "256"


class TestMultiGpuHelpers:
    def test_detect_num_gpus_no_torch(self, monkeypatch):
        # Force ImportError when train.py imports torch
        monkeypatch.setitem(sys.modules, "torch", None)
        assert _MOD._detect_num_gpus() == 1

    def test_detect_num_gpus_single(self, monkeypatch):
        torch_stub = ModuleType("torch")
        torch_stub.cuda = SimpleNamespace(device_count=lambda: 1)
        monkeypatch.setitem(sys.modules, "torch", torch_stub)
        assert _MOD._detect_num_gpus() == 1

    def test_detect_num_gpus_multi(self, monkeypatch):
        torch_stub = ModuleType("torch")
        torch_stub.cuda = SimpleNamespace(device_count=lambda: 4)
        monkeypatch.setitem(sys.modules, "torch", torch_stub)
        assert _MOD._detect_num_gpus() == 4

    def test_detect_num_gpus_floors_at_one(self, monkeypatch):
        # Defensive: never return 0; downstream callers branch on > 1.
        torch_stub = ModuleType("torch")
        torch_stub.cuda = SimpleNamespace(device_count=lambda: 0)
        monkeypatch.setitem(sys.modules, "torch", torch_stub)
        assert _MOD._detect_num_gpus() == 1

    def test_read_mixed_precision_default(self, monkeypatch):
        monkeypatch.delenv("MIXED_PRECISION", raising=False)
        assert _MOD._read_mixed_precision() == "no"

    def test_read_mixed_precision_invalid(self, monkeypatch):
        monkeypatch.setenv("MIXED_PRECISION", "int8")
        with pytest.raises(RuntimeError, match="MIXED_PRECISION must be one of"):
            _MOD._read_mixed_precision()

    def test_strip_use_amp_space_separated_value(self):
        # draccus accepts "--flag value" (argparse action='store', no nargs);
        # both tokens must be dropped or 'value' becomes an orphan positional.
        cleaned = _MOD._strip_use_amp(["--policy.use_amp", "true", "--keep=me"])
        assert cleaned == ["--keep=me"]

    def test_strip_use_amp_equals_form(self):
        cleaned = _MOD._strip_use_amp(["--policy.use_amp=true", "--keep=me"])
        assert cleaned == ["--keep=me"]

    def test_strip_use_amp_noop(self):
        cleaned = _MOD._strip_use_amp(["--keep=me", "--steps=10"])
        assert cleaned == ["--keep=me", "--steps=10"]

    def test_wrap_with_accelerate_rejects_wrong_head(self, monkeypatch):
        monkeypatch.setattr(_MOD, "_resolve_lerobot_train", lambda: "/v/bin/lerobot-train")
        with pytest.raises(RuntimeError, match="Expected cmd to start with 'lerobot-train'"):
            _MOD._wrap_with_accelerate(["python", "-m", "x"], num_gpus=2, mixed_precision="bf16")

    def test_wrap_with_accelerate_prepends_flags(self, monkeypatch):
        monkeypatch.setattr(_MOD, "_resolve_lerobot_train", lambda: "/v/bin/lerobot-train")
        wrapped = _MOD._wrap_with_accelerate(["lerobot-train", "--steps=10"], num_gpus=4, mixed_precision="bf16")
        assert wrapped[:5] == [
            "accelerate",
            "launch",
            "--multi_gpu",
            "--num_processes=4",
            "--mixed_precision=bf16",
        ]
        assert wrapped[5] == "/v/bin/lerobot-train"
        assert wrapped[6] == "--steps=10"


class _FakePopen:
    def __init__(self, cmd, **kwargs):
        self.cmd = cmd
        self.stdout = iter(_FakePopen.lines)
        self.returncode = 0
        self.terminated = False
        self.pid = 12345

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.terminated = True


class TestRunTraining:
    def test_parses_log_lines_and_uploads(self, monkeypatch, fake_mlflow, fake_checkpoints, tmp_path):
        monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("SYSTEM_METRICS", "false")

        _FakePopen.lines = [
            "step:200 smpl:2K ep:4 epch:0.31 loss:6.938 grdn:155.563 lr:1.0e-05 updt_s:0.324 data_s:0.011\n",
            "val_loss: 0.45\n",
            "noise line\n",
        ]
        monkeypatch.setattr(_MOD.subprocess, "Popen", _FakePopen)

        # Avoid actually installing real signal handlers
        monkeypatch.setattr(_MOD.signal, "signal", lambda *a, **k: None)

        rc = _MOD.run_training(["lerobot-train"], source="src")
        assert rc == 0
        fake_mlflow.log_metrics.assert_called()
        # Final upload always called
        assert fake_checkpoints.upload_new_checkpoints.called
        fake_mlflow.set_tag.assert_called_with("training_status", "completed")

    def test_failure_returns_nonzero(self, monkeypatch, fake_mlflow, fake_checkpoints, tmp_path):
        monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("SYSTEM_METRICS", "false")

        class _FailPopen(_FakePopen):
            def __init__(self, cmd, **kwargs):
                super().__init__(cmd, **kwargs)
                self.returncode = 2

        _FakePopen.lines = []
        monkeypatch.setattr(_MOD.subprocess, "Popen", _FailPopen)
        monkeypatch.setattr(_MOD.signal, "signal", lambda *a, **k: None)

        rc = _MOD.run_training(["lerobot-train"])
        assert rc == 2
        fake_mlflow.set_tag.assert_called_with("training_status", "failed")

    def test_signal_handler_terminates(self, monkeypatch, fake_mlflow, fake_checkpoints, tmp_path):
        monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("SYSTEM_METRICS", "false")
        captured = {}

        _FakePopen.lines = []
        proc_holder: list = []

        class _CapturePopen(_FakePopen):
            def __init__(self, cmd, **kwargs):
                super().__init__(cmd, **kwargs)
                proc_holder.append(self)

        def fake_signal(signum, handler):
            captured[signum] = handler

        # Capture os.killpg calls (handler now reaps the whole subprocess group
        # to clean up accelerate-spawned worker ranks; see train.py).
        killpg_calls: list[tuple[int, int]] = []

        def fake_killpg(pid, sig):
            killpg_calls.append((pid, sig))

        monkeypatch.setattr(_MOD.subprocess, "Popen", _CapturePopen)
        monkeypatch.setattr(_MOD.signal, "signal", fake_signal)
        monkeypatch.setattr(_MOD.os, "killpg", fake_killpg)

        _MOD.run_training(["lerobot-train"])
        # Invoke the captured SIGTERM handler
        captured[_MOD.signal.SIGTERM](15, None)
        assert killpg_calls and killpg_calls[0] == (proc_holder[0].pid, _MOD.signal.SIGTERM)

    @pytest.mark.parametrize(
        "diagnostic",
        [
            "Returning model without loading pretrained weights\n",
            "Warning: Could not load state dict: Error(s) in loading state_dict for PI05Policy\n",
        ],
        ids=["load-skipped", "state-dict-error"],
    )
    def test_pretrained_load_diagnostic_stops_training(
        self, diagnostic, monkeypatch, fake_mlflow, fake_checkpoints, tmp_path
    ):
        monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("SYSTEM_METRICS", "false")
        killpg_calls: list[tuple[int, int]] = []

        _FakePopen.lines = [
            diagnostic,
            "step:1 smpl:1 ep:1 epch:0.01 loss:1.0 grdn:1.0 lr:1.0e-05 updt_s:0.1 data_s:0.1\n",
        ]
        monkeypatch.setattr(_MOD.subprocess, "Popen", _FakePopen)
        monkeypatch.setattr(_MOD.signal, "signal", lambda *a, **k: None)
        monkeypatch.setattr(_MOD.os, "killpg", lambda pid, sig: killpg_calls.append((pid, sig)))

        assert _MOD.run_training(["lerobot-train"]) == _MOD.EXIT_FAILURE
        assert killpg_calls == [(12345, _MOD.signal.SIGTERM)]
        fake_mlflow.set_tag.assert_called_with("training_status", "failed")

    def test_blob_urls_set_lineage_tags(self, monkeypatch, fake_mlflow, fake_checkpoints, tmp_path):
        monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("SYSTEM_METRICS", "false")
        monkeypatch.setenv("DATASET_REPO_ID", "dataset")
        monkeypatch.setenv(
            "BLOB_URLS",
            json.dumps(
                [
                    "https://acct.blob.core.windows.net/datasets/pusht",
                    "https://acct.blob.core.windows.net/datasets/pusht-val",
                ]
            ),
        )

        _FakePopen.lines = []
        monkeypatch.setattr(_MOD.subprocess, "Popen", _FakePopen)
        monkeypatch.setattr(_MOD.signal, "signal", lambda *a, **k: None)

        assert _MOD.run_training(["lerobot-train"], source="osmo-azure-blob-training") == 0
        tags = fake_mlflow.set_tags.call_args.args[0]
        assert tags["dataset.source"] == "azure-blob"

    def test_pretrained_policy_sets_lineage_tags(
        self, monkeypatch: pytest.MonkeyPatch, fake_mlflow: ModuleType, fake_checkpoints: ModuleType, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("SYSTEM_METRICS", "false")
        monkeypatch.setenv("POLICY_PATH", "lerobot/smolvla_base")
        monkeypatch.setenv("POLICY_PATH_REVISION", "c" * 40)

        _FakePopen.lines = []
        monkeypatch.setattr(_MOD.subprocess, "Popen", _FakePopen)
        monkeypatch.setattr(_MOD.signal, "signal", lambda *a, **k: None)

        assert _MOD.run_training(["lerobot-train"]) == 0
        tags = fake_mlflow.set_tags.call_args.args[0]
        assert tags["policy.pretrained_path"] == "lerobot/smolvla_base"
        assert tags["policy.pretrained_revision"] == "c" * 40

    def test_local_dataset_sets_lineage_tags(
        self, monkeypatch: pytest.MonkeyPatch, fake_mlflow: ModuleType, fake_checkpoints: ModuleType, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("SYSTEM_METRICS", "false")
        monkeypatch.setenv("DATASET_REPO_ID", "local/so101-pick")
        monkeypatch.setenv("DATASET_DIR", "/mnt/datasets/so101/pick")
        monkeypatch.delenv("BLOB_URLS", raising=False)

        _FakePopen.lines = []
        monkeypatch.setattr(_MOD.subprocess, "Popen", _FakePopen)
        monkeypatch.setattr(_MOD.signal, "signal", lambda *a, **k: None)

        assert _MOD.run_training(["lerobot-train"], source="osmo-lerobot-local") == 0
        tags = fake_mlflow.set_tags.call_args.args[0]
        assert tags["dataset.source"] == "local"
        assert tags["dataset.dir"] == "/mnt/datasets/so101/pick"


class TestRunTrainingUntracked:
    def test_none_backend_skips_mlflow_and_uploads(
        self, monkeypatch: pytest.MonkeyPatch, fake_checkpoints: ModuleType, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("SYSTEM_METRICS", "false")
        # A missing mlflow package proves the untracked run never imports it.
        monkeypatch.setitem(sys.modules, "mlflow", None)
        _FakePopen.lines = [
            "step:200 smpl:2K ep:4 epch:0.31 loss:6.938 grdn:155.563 lr:1.0e-05 updt_s:0.324 data_s:0.011\n",
        ]
        monkeypatch.setattr(_MOD.subprocess, "Popen", _FakePopen)
        monkeypatch.setattr(_MOD.signal, "signal", lambda *a, **k: None)

        assert _MOD.run_training(["lerobot-train"], tracking_backend="none") == 0
        fake_checkpoints.upload_new_checkpoints.assert_not_called()

    def test_environment_selects_none(
        self, monkeypatch: pytest.MonkeyPatch, fake_checkpoints: ModuleType, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("SYSTEM_METRICS", "false")
        monkeypatch.setenv("TRACKING_BACKEND", "none")
        monkeypatch.setitem(sys.modules, "mlflow", None)
        _FakePopen.lines = []
        monkeypatch.setattr(_MOD.subprocess, "Popen", _FakePopen)
        monkeypatch.setattr(_MOD.signal, "signal", lambda *a, **k: None)

        assert _MOD.run_training(["lerobot-train"]) == 0
        fake_checkpoints.upload_new_checkpoints.assert_not_called()


class TestResolvePolicyPath:
    def test_empty_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("POLICY_PATH", raising=False)
        assert _MOD._resolve_policy_path() == ""

    def test_local_directory_used_as_is(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("POLICY_PATH", str(tmp_path))
        monkeypatch.setitem(sys.modules, "huggingface_hub", None)
        assert _MOD._resolve_policy_path() == str(tmp_path)

    def test_hub_policy_downloads_pinned_revision(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = MagicMock(return_value=str(tmp_path / "snapshot"))
        monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
        monkeypatch.setenv("POLICY_PATH", "lerobot/smolvla_base")
        monkeypatch.setenv("POLICY_PATH_REVISION", "a" * 40)

        assert _MOD._resolve_policy_path() == str(tmp_path / "snapshot")
        hub.snapshot_download.assert_called_once_with(repo_id="lerobot/smolvla_base", revision="a" * 40)


@pytest.fixture
def fake_lerobot_train(monkeypatch):
    lerobot_train = ModuleType("lerobot.scripts.lerobot_train")
    scripts = ModuleType("lerobot.scripts")
    scripts.lerobot_train = lerobot_train
    lerobot = ModuleType("lerobot")
    lerobot.scripts = scripts
    monkeypatch.setitem(sys.modules, "lerobot", lerobot)
    monkeypatch.setitem(sys.modules, "lerobot.scripts", scripts)
    monkeypatch.setitem(sys.modules, "lerobot.scripts.lerobot_train", lerobot_train)
    monkeypatch.setattr(sys, "argv", ["train.py"])
    return lerobot_train


class TestRunLerobotDirect:
    def test_runs_lerobot_inside_pretrained_load_guard(self, monkeypatch, fake_lerobot_train):
        from training.vla.scripts import pretrained_load

        events: list[tuple[str, object]] = []

        @contextlib.contextmanager
        def recording_guard(module):
            events.append(("enter", module))
            yield
            events.append(("exit", module))

        fake_lerobot_train.main = lambda: events.append(("main", list(sys.argv)))
        monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False)))
        monkeypatch.setattr(pretrained_load, "require_complete_pretrained_load", recording_guard)

        assert _MOD._run_lerobot_direct(["--policy.path=/models/pi05"]) == _MOD.EXIT_SUCCESS
        assert events == [
            ("enter", fake_lerobot_train),
            ("main", ["lerobot-train", "--policy.path=/models/pi05"]),
            ("exit", fake_lerobot_train),
        ]

    def test_rejects_policy_returned_without_pretrained_weights(self, fake_lerobot_train):
        torch = pytest.importorskip("torch")
        from training.vla.scripts.pretrained_load import PretrainedLoadError

        def make_policy(cfg, **kwargs):
            return torch.nn.Linear(2, 2)

        fake_lerobot_train.make_policy = make_policy
        fake_lerobot_train.main = lambda: fake_lerobot_train.make_policy(
            cfg=SimpleNamespace(pretrained_path="/models/pi05"), ds_meta=None
        )

        with pytest.raises(PretrainedLoadError, match="without loading pretrained weights"):
            _MOD._run_lerobot_direct(["--policy.path=/models/pi05"])
        assert fake_lerobot_train.make_policy is make_policy


class TestMain:
    def _setup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        fake_mlflow: ModuleType,
        fake_checkpoints: ModuleType,
        fake_bootstrap: ModuleType,
    ) -> None:
        monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("SYSTEM_METRICS", "false")
        monkeypatch.delenv("REGISTER_CHECKPOINT", raising=False)
        monkeypatch.setattr(_MOD, "_detect_num_gpus", lambda: 1)
        monkeypatch.setattr(_ENV, "version", lambda _name: "0.6.1")
        _FakePopen.lines = []
        monkeypatch.setattr(_MOD.subprocess, "Popen", _FakePopen)
        monkeypatch.setattr(_MOD.signal, "signal", lambda *a, **k: None)

    @pytest.mark.parametrize(
        ("lerobot_version", "expected_flag"),
        [
            ("0.6.1", "--wandb.enable=false"),
            ("0.6.10", "--wandb.enable=false"),
            ("0.7.0rc1", "--wandb.enable=false"),
            ("0.7.0", "--trackio.enable=false"),
            ("0.7.0.post1", "--trackio.enable=false"),
            ("0.7.1", "--trackio.enable=false"),
            ("0.10.0", "--trackio.enable=false"),
            ("1.0.0", "--trackio.enable=false"),
        ],
    )
    def test_given_lerobot_version_when_building_command_then_selects_tracking_default(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        fake_mlflow: ModuleType,
        fake_checkpoints: ModuleType,
        fake_bootstrap: ModuleType,
        mocker: MockerFixture,
        lerobot_version: str,
        expected_flag: str,
    ) -> None:
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py", "--job_name=test--wandb--trackio"])
        package_version = mocker.patch.object(_ENV, "version", return_value=lerobot_version)
        run = mocker.patch.object(_MOD, "run_training", return_value=0)

        assert _MOD.main() == 0

        cmd = run.call_args.args[0]
        assert [arg for arg in cmd if arg.startswith(("--wandb", "--trackio"))] == [expected_flag]
        package_version.assert_called_once_with("lerobot")

    @pytest.mark.parametrize(
        "tracking_args",
        [
            ("--wandb.enable=true",),
            ("--wandb.enable", "false"),
            ("--wandb.project=explicit-project",),
            ("--trackio.enable=true",),
            ("--trackio.enable=false",),
            ("--trackio.enable", "true"),
            ("--trackio.project=explicit-project",),
        ],
    )
    def test_given_tracking_override_when_building_command_then_preserves_explicit_flags(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        fake_mlflow: ModuleType,
        fake_checkpoints: ModuleType,
        fake_bootstrap: ModuleType,
        mocker: MockerFixture,
        tracking_args: tuple[str, ...],
    ) -> None:
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py", *tracking_args])
        default_flag = mocker.patch.object(_ENV, "default_tracking_flag", side_effect=PackageNotFoundError("lerobot"))
        run = mocker.patch.object(_MOD, "run_training", return_value=0)

        assert _MOD.main() == 0

        default_flag.assert_not_called()
        cmd = run.call_args.args[0]
        assert cmd[1 : 1 + len(tracking_args)] == list(tracking_args)
        assert [arg for arg in cmd if arg.startswith(("--wandb", "--trackio"))] == [
            arg for arg in tracking_args if arg.startswith(("--wandb", "--trackio"))
        ]

    def test_given_missing_lerobot_metadata_when_building_command_then_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        fake_mlflow: ModuleType,
        fake_checkpoints: ModuleType,
        fake_bootstrap: ModuleType,
        mocker: MockerFixture,
    ) -> None:
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py"])
        mocker.patch.object(_ENV, "version", side_effect=PackageNotFoundError("lerobot"))
        run = mocker.patch.object(_MOD, "run_training", return_value=0)

        with pytest.raises(PackageNotFoundError, match="lerobot"):
            _MOD.main()

        run.assert_not_called()

    def test_basic_invocation(self, monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap):
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py"])
        monkeypatch.setenv("DATASET_REPO_ID", "user/ds")
        monkeypatch.setenv("POLICY_TYPE", "act")
        monkeypatch.setenv("JOB_NAME", "job1")
        monkeypatch.setenv("TRAINING_STEPS", "1000")
        monkeypatch.setenv("BATCH_SIZE", "8")

        rc = _MOD.main()
        assert rc == 0
        fake_bootstrap.bootstrap_mlflow.assert_called_once()
        fake_checkpoints.register_final_checkpoint.assert_not_called()

    def test_register_checkpoint_branch(self, monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap):
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py"])
        monkeypatch.setenv("REGISTER_CHECKPOINT", "model-x")
        rc = _MOD.main()
        assert rc == 0
        fake_checkpoints.register_final_checkpoint.assert_called_once()

    def test_fine_tunes_from_policy_path_with_rename_map(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        fake_mlflow: ModuleType,
        fake_checkpoints: ModuleType,
        fake_bootstrap: ModuleType,
    ) -> None:
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py"])
        monkeypatch.setenv("POLICY_TYPE", "smolvla")
        monkeypatch.setenv("POLICY_PATH", "lerobot/smolvla_base")
        monkeypatch.setenv("POLICY_PATH_REVISION", "b" * 40)
        rename_map = '{"observation.images.external": "observation.images.camera1"}'
        monkeypatch.setenv("RENAME_MAP", rename_map)
        monkeypatch.setattr(_MOD, "_resolve_policy_path", lambda: "/cache/smolvla_base")
        captured: dict[str, list[str]] = {}

        def fake_run(cmd: list[str], source: str = "x", num_gpus: int = 1, tracking_backend: str | None = None) -> int:
            captured["cmd"] = cmd
            return 0

        monkeypatch.setattr(_MOD, "run_training", fake_run)
        assert _MOD.main() == 0
        cmd = captured["cmd"]
        assert "--policy.path=/cache/smolvla_base" in cmd
        assert f"--rename_map={rename_map}" in cmd
        assert not any(arg.startswith("--policy.type") for arg in cmd)

    def test_registration_without_tracking_fails_fast(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        fake_mlflow: ModuleType,
        fake_checkpoints: ModuleType,
        fake_bootstrap: ModuleType,
    ) -> None:
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py"])
        monkeypatch.setenv("REGISTER_CHECKPOINT", "model-x")
        fake_bootstrap.bootstrap_mlflow.return_value = SimpleNamespace(
            tracking_uri="", experiment_name="", backend="none"
        )
        run = MagicMock()
        monkeypatch.setattr(_MOD, "run_training", run)

        assert _MOD.main() == _MOD.EXIT_FAILURE
        run.assert_not_called()
        fake_checkpoints.register_final_checkpoint.assert_not_called()

    def test_passes_backend_to_training(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        fake_mlflow: ModuleType,
        fake_checkpoints: ModuleType,
        fake_bootstrap: ModuleType,
    ) -> None:
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py"])
        fake_bootstrap.bootstrap_mlflow.return_value = SimpleNamespace(
            tracking_uri="http://mlflow:5000", experiment_name="exp", backend="mlflow"
        )
        captured: dict[str, str | None] = {}

        def fake_run(cmd: list[str], source: str = "x", num_gpus: int = 1, tracking_backend: str | None = None) -> int:
            captured["backend"] = tracking_backend
            return 0

        monkeypatch.setattr(_MOD, "run_training", fake_run)
        assert _MOD.main() == 0
        assert captured["backend"] == "mlflow"

    def test_loads_mlflow_config_from_tmp(self, monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap):
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.delenv("AZUREML_RUN_ID", raising=False)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py"])

        cfg_path = tmp_path / "mlflow_config.env"
        cfg_path.write_text("FOO_KEY=bar\nINVALID_LINE\n")
        # Patch Path("/tmp/mlflow_config.env") usage by monkeypatching module's Path
        real_path_cls = _MOD.Path

        def fake_path(arg):
            if str(arg) == "/tmp/mlflow_config.env":
                return cfg_path
            return real_path_cls(arg)

        monkeypatch.setattr(_MOD, "Path", fake_path)
        captured: dict[str, str] = {}

        def fake_run(cmd, source="x", num_gpus=1, tracking_backend=None):
            captured["source"] = source
            return 0

        monkeypatch.setattr(_MOD, "run_training", fake_run)
        rc = _MOD.main()
        assert rc == 0
        assert _MOD.os.environ.get("FOO_KEY") == "bar"
        assert captured["source"] == "osmo-lerobot-hf"

    def test_local_dataset_uses_local_source_tag(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        fake_mlflow: ModuleType,
        fake_checkpoints: ModuleType,
        fake_bootstrap: ModuleType,
    ) -> None:
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.delenv("AZUREML_RUN_ID", raising=False)
        monkeypatch.delenv("BLOB_URLS", raising=False)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py", "--dataset.root=/mnt/datasets/so101/pick"])
        monkeypatch.setenv("DATASET_DIR", "/mnt/datasets/so101/pick")

        captured: dict[str, str] = {}

        def fake_run(cmd: list[str], source: str = "x", num_gpus: int = 1, tracking_backend: str | None = None) -> int:
            captured["source"] = source
            return 0

        monkeypatch.setattr(_MOD, "run_training", fake_run)
        assert _MOD.main() == 0
        assert captured["source"] == "osmo-lerobot-local"

    def test_blob_urls_use_blob_source_tag(self, monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap):
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.delenv("AZUREML_RUN_ID", raising=False)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py"])
        monkeypatch.setenv("BLOB_URLS", json.dumps(["https://acct.blob.core.windows.net/datasets/pusht"]))

        captured: dict[str, str] = {}

        def fake_run(cmd, source="x", num_gpus=1, tracking_backend=None):
            captured["source"] = source
            return 0

        monkeypatch.setattr(_MOD, "run_training", fake_run)
        rc = _MOD.main()
        assert rc == 0
        assert captured["source"] == "osmo-lerobot-blob"

    def test_azureml_run_id_uses_azureml_source_tag(
        self, monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap
    ):
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py"])
        monkeypatch.setenv("AZUREML_RUN_ID", "OfflineRun_12345")

        captured: dict[str, str] = {}

        def fake_run(cmd, source="x", num_gpus=1, tracking_backend=None):
            captured["source"] = source
            return 0

        monkeypatch.setattr(_MOD, "run_training", fake_run)
        rc = _MOD.main()
        assert rc == 0
        assert captured["source"] == "azureml-lerobot-hf"

    def test_azureml_run_id_with_blob_urls_uses_azureml_blob_source_tag(
        self, monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap
    ):
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py"])
        monkeypatch.setenv("AZUREML_RUN_ID", "OfflineRun_12345")
        monkeypatch.setenv("BLOB_URLS", json.dumps(["https://acct.blob.core.windows.net/datasets/pusht"]))

        captured: dict[str, str] = {}

        def fake_run(cmd, source="x", num_gpus=1, tracking_backend=None):
            captured["source"] = source
            return 0

        monkeypatch.setattr(_MOD, "run_training", fake_run)
        rc = _MOD.main()
        assert rc == 0
        assert captured["source"] == "azureml-lerobot-blob"

    def test_cli_args_skip_env_overrides(self, monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap):
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.setattr(
            _MOD.sys,
            "argv",
            [
                "train.py",
                "--dataset.repo_id=cli/ds",
                "--policy.type=diffusion",
                "--output_dir=/x",
                "--job_name=cli-job",
                "--policy.device=cpu",
                "--wandb.enable=true",
                "--policy.repo_id=cli/repo",
                "--steps=10",
                "--batch_size=2",
                "--policy.optimizer_lr=1e-3",
                "--env_eval_freq=5",
                "--save_freq=5",
            ],
        )
        monkeypatch.setenv("DATASET_REPO_ID", "env/ds")
        monkeypatch.setenv("EVAL_FREQ", "99")
        captured = {}

        def fake_run(cmd, source="x", num_gpus=1, tracking_backend=None):
            captured["cmd"] = cmd
            return 0

        monkeypatch.setattr(_MOD, "run_training", fake_run)
        _MOD.main()
        # Should NOT contain env-derived dataset
        assert not any("env/ds" in c for c in captured["cmd"])
        # CLI-supplied --env_eval_freq should win over EVAL_FREQ env override
        assert "--env_eval_freq=5" in captured["cmd"]
        assert not any(c == "--env_eval_freq=99" for c in captured["cmd"])

    def test_auto_derives_policy_repo_id(self, monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap):
        self._setup(monkeypatch, tmp_path, fake_mlflow, fake_checkpoints, fake_bootstrap)
        monkeypatch.setattr(_MOD.sys, "argv", ["train.py"])
        monkeypatch.delenv("POLICY_REPO_ID", raising=False)
        monkeypatch.setenv("JOB_NAME", "myjob")
        captured = {}

        def fake_run(cmd, source="x", num_gpus=1, tracking_backend=None):
            captured["cmd"] = cmd
            return 0

        monkeypatch.setattr(_MOD, "run_training", fake_run)
        _MOD.main()
        assert any(c == "--policy.repo_id=hf-user/myjob" for c in captured["cmd"])
