"""Server-side policy conventions and chunk decoding in the raw observation adapter."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import torch
from remoter.adapters import lerobot_raw_observation as adapter


def test_bundled_base_model_directory_replaces_hub_id(tmp_path: Path) -> None:
    (tmp_path / "base").mkdir()
    (tmp_path / "base" / "config.json").write_text("{}")
    config = SimpleNamespace(pretrained_path=tmp_path, base_model_path="nvidia/GR00T-N1.7-3B")
    adapter.apply_server_policy_settings(config)
    assert config.base_model_path == str(tmp_path / "base")


def test_base_model_untouched_without_bundle_or_field(tmp_path: Path) -> None:
    config = SimpleNamespace(pretrained_path=tmp_path, base_model_path="nvidia/GR00T-N1.7-3B")
    adapter.apply_server_policy_settings(config)
    assert config.base_model_path == "nvidia/GR00T-N1.7-3B"
    plain = SimpleNamespace(pretrained_path=tmp_path)
    adapter.apply_server_policy_settings(plain)
    assert not hasattr(plain, "base_model_path")


def test_env_overrides_set_existing_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(adapter.CONFIG_OVERRIDES_ENV, json.dumps({"model_params_fp32": False, "n_action_steps": 16}))
    config = SimpleNamespace(pretrained_path=None, model_params_fp32=True, n_action_steps=32)
    adapter.apply_server_policy_settings(config)
    assert config.model_params_fp32 is False
    assert config.n_action_steps == 16


def test_env_overrides_reject_unknown_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(adapter.CONFIG_OVERRIDES_ENV, json.dumps({"n_action_stpes": 16}))
    with pytest.raises(ValueError, match="n_action_stpes"):
        adapter.apply_server_policy_settings(SimpleNamespace(pretrained_path=None, n_action_steps=32))
    monkeypatch.setenv(adapter.CONFIG_OVERRIDES_ENV, "[1]")
    with pytest.raises(ValueError, match="JSON object"):
        adapter.apply_server_policy_settings(SimpleNamespace(pretrained_path=None))


def test_policy_dtype_env_stages_the_load_on_the_host_and_casts(monkeypatch: pytest.MonkeyPatch) -> None:
    from lerobot.rollout import context as rollout_context

    load_devices: list[str] = []

    def fake_load(config: SimpleNamespace) -> torch.nn.Module:
        load_devices.append(config.device)
        return torch.nn.Linear(2, 2)

    monkeypatch.setattr(rollout_context, "_load_pretrained_policy", fake_load)
    monkeypatch.delenv(adapter.POLICY_DTYPE_ENV, raising=False)
    config = SimpleNamespace(device="cpu")
    assert adapter.load_policy_for_server(config).weight.dtype is torch.float32
    assert load_devices == ["cpu"]

    monkeypatch.setenv(adapter.POLICY_DTYPE_ENV, "bfloat16")
    config = SimpleNamespace(device="meta")  # any target; the load itself must happen on the host
    policy = adapter.load_policy_for_server(config)
    assert policy.weight.dtype is torch.bfloat16
    assert load_devices[-1] == "cpu"
    assert config.device == "meta", "the target device is restored for the session that keeps the config"

    monkeypatch.setenv(adapter.POLICY_DTYPE_ENV, "int8")
    with pytest.raises(ValueError, match="floating point"):
        adapter.load_policy_for_server(SimpleNamespace(device="cpu"))


def test_preprocessor_overrides_merge_over_adapter_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(adapter.PREPROCESSOR_OVERRIDES_ENV, raising=False)
    assert adapter.server_preprocessor_overrides("cuda") == {
        "device_processor": {"device": "cuda"},
        "rename_observations_processor": {"rename_map": {}},
    }
    monkeypatch.setenv(
        adapter.PREPROCESSOR_OVERRIDES_ENV,
        json.dumps(
            {"groot_n1_7_vlm_encode_v1": {"model_name": "/policy/base/processor"}, "device_processor": {"x": 1}}
        ),
    )
    overrides = adapter.server_preprocessor_overrides("cpu")
    assert overrides["groot_n1_7_vlm_encode_v1"] == {"model_name": "/policy/base/processor"}
    assert overrides["device_processor"] == {"device": "cpu", "x": 1}
    monkeypatch.setenv(adapter.PREPROCESSOR_OVERRIDES_ENV, json.dumps({"step": "not-an-object"}))
    with pytest.raises(ValueError, match="step"):
        adapter.server_preprocessor_overrides(None)


class _ChunkPolicy:
    """Chunk policy stand-in; with ``relative`` its ``select_action`` refuses to run, as GR00T's does."""

    def __init__(self, relative: bool, n_action_steps: int = 3, ensemble: float | None = None) -> None:
        self.config = SimpleNamespace(
            use_relative_actions=relative,
            n_action_steps=n_action_steps,
            use_amp=False,
            temporal_ensemble_coeff=ensemble,
        )
        self.chunks = 0
        self.selects = 0

    def predict_action_chunk(self, batch: dict) -> torch.Tensor:
        self.chunks += 1
        return torch.arange(5 * 2, dtype=torch.float32).reshape(1, 5, 2) + 100 * self.chunks

    def select_action(self, batch: dict) -> torch.Tensor:
        if self.config.use_relative_actions:
            raise NotImplementedError("relative")
        self.selects += 1
        return torch.tensor([[float(self.selects), 0.0]])


def _engine(policy: _ChunkPolicy) -> adapter.RawObservationSyncInferenceEngine:
    engine = object.__new__(adapter.RawObservationSyncInferenceEngine)
    engine._policy = policy
    engine._dataset_features = {"action": {"names": ["a.pos", "b.pos"]}}
    engine._ordered_action_keys = ["a.pos", "b.pos"]
    engine._task = "t"
    engine._device = torch.device("cpu")
    engine._robot_type = "so101_follower"
    engine._n_action_steps = policy.config.n_action_steps
    engine._chunk_mode = policy.config.use_relative_actions or (
        engine._n_action_steps > 1 and policy.config.temporal_ensemble_coeff is None
    )
    engine._action_queue = adapter.collections.deque()
    engine._preprocessor = lambda observation: observation
    engine._postprocessor = lambda action: action - 100  # stands in for relative-to-absolute decoding
    engine._server_timings = adapter.defaultdict(list)
    return engine


def _frame() -> dict[str, torch.Tensor]:
    return {"observation.state": torch.zeros(2), "observation.images.top": torch.zeros(4, 4, 3, dtype=torch.uint8)}


def test_relative_policy_decodes_one_chunk_and_serves_n_action_steps_from_it() -> None:
    policy = _ChunkPolicy(relative=True)
    engine = _engine(policy)
    actions = [engine.get_action(_frame()) for _ in range(4)]
    assert policy.chunks == 2, "the fourth step must start a new chunk after n_action_steps rows"
    assert policy.selects == 0
    assert [a.tolist() for a in actions[:3]] == [[0.0, 1.0], [2.0, 3.0], [4.0, 5.0]]
    assert actions[3].tolist() == [100.0, 101.0]
    assert "policy_predict_action_chunk" in engine._server_timings
    assert len(engine._server_timings["preprocessor"]) == 2


def test_reset_drops_queued_chunk_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = _ChunkPolicy(relative=True)
    engine = _engine(policy)
    engine.get_action(_frame())
    monkeypatch.setattr(
        adapter.SyncInferenceEngine, "reset", lambda self: None
    )  # the upstream base needs a started engine
    engine.reset()
    engine.get_action(_frame())
    assert policy.chunks == 2


def test_ensembling_policy_keeps_per_step_select_action() -> None:
    policy = _ChunkPolicy(relative=False, n_action_steps=1, ensemble=0.01)
    engine = _engine(policy)
    for _ in range(3):
        engine.get_action(_frame())
    assert policy.selects == 3
    assert policy.chunks == 0
    chunk = engine.get_action_chunk(_frame())
    assert chunk.shape == (1, 2), "a per-step policy hands the client one row per call"


def test_absolute_chunk_policy_predicts_once_per_n_action_steps() -> None:
    policy = _ChunkPolicy(relative=False)
    engine = _engine(policy)
    actions = [engine.get_action(_frame()) for _ in range(3)]
    assert policy.chunks == 1 and policy.selects == 0
    assert [a.tolist() for a in actions] == [[0.0, 1.0], [2.0, 3.0], [4.0, 5.0]]


def test_get_action_chunk_returns_every_executable_row_and_drops_server_leftovers() -> None:
    policy = _ChunkPolicy(relative=True)
    engine = _engine(policy)
    engine.get_action(_frame())  # leaves two rows queued on the server
    chunk = engine.get_action_chunk(_frame())
    assert chunk.shape == (3, 2)
    assert chunk[0].tolist() == [100.0, 101.0], "a fresh prediction, not the leftover rows"
    assert not engine._action_queue, "the client owns the queue after a chunk call"


def test_queued_engine_calls_the_server_once_per_chunk() -> None:
    from remoter.adapters.lerobot_stubs import QueuedActionEngine

    class FakeRemote:
        def __init__(self) -> None:
            self.calls = 0
            self.resets = 0

        def get_action_chunk(self, obs_frame: dict) -> torch.Tensor:
            self.calls += 1
            return torch.arange(6.0).reshape(3, 2) + 10 * self.calls

        def reset(self) -> None:
            self.resets += 1

        def stop(self) -> str:
            return "stopped"

    remote = FakeRemote()
    queued = QueuedActionEngine(remote)
    got = [queued.get_action(_frame()) for _ in range(4)]
    assert remote.calls == 2 and queued.chunks == 2
    assert [a.tolist() for a in got] == [[10.0, 11.0], [12.0, 13.0], [14.0, 15.0], [20.0, 21.0]]
    assert queued.pending == 2
    queued.reset()
    assert queued.pending == 0 and remote.resets == 1
    assert queued.stop() == "stopped", "other methods pass through to the engine"
    assert queued.get_action(None) is None
