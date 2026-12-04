# cspell:ignore ensembler coeff REMOTERHOST

from __future__ import annotations

import gc
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, ClassVar

import pytest
import torch

from remoter.adapters import lerobot as adapter
from remoter.adapters.lerobot import BatchedPolicy
from remoter.batching import cascade, scheduler, sessions
from remoter.batching.sessions import BatchScheduler, SharedPolicy
from tests.batching.fake_policy import STATE_KEY, FakeChunkPolicy, FakePolicyConfig, expected_action, expected_chunk


def _observation(value: float, dims: int = 2) -> dict[str, torch.Tensor | str]:
    return {STATE_KEY: torch.full((1, dims), value), "task": "stack"}


def _shared(config: FakePolicyConfig, *, max_batch: int = 8, max_wait_s: float = 0.05) -> SharedPolicy:
    return SharedPolicy(FakeChunkPolicy(config), max_batch=max_batch, max_wait_s=max_wait_s)


def test_sessions_keep_independent_action_queues() -> None:
    config = FakePolicyConfig(n_action_steps=3, chunk_size=4)
    shared = _shared(config)
    first = BatchedPolicy(shared)
    second = BatchedPolicy(shared)

    first_actions = [first.select_action(_observation(1.0)) for _ in range(4)]
    second_actions = [second.select_action(_observation(2.0)) for _ in range(2)]

    for index, action in enumerate(first_actions):
        assert torch.equal(action, expected_action(torch.full((1, 2), 1.0), index, 3))
    for index, action in enumerate(second_actions):
        assert torch.equal(action, expected_action(torch.full((1, 2), 2.0), index, 3))
    # 4 calls at n_action_steps=3 -> two refills; 2 calls -> one refill
    assert shared.policy.batch_sizes == [1, 1, 1]
    assert first.session_id != second.session_id


def test_reset_only_clears_the_calling_session() -> None:
    config = FakePolicyConfig(n_action_steps=3, chunk_size=4)
    shared = _shared(config)
    first = BatchedPolicy(shared)
    second = BatchedPolicy(shared)

    first.select_action(_observation(1.0))
    second.select_action(_observation(2.0))
    second.reset()

    first_action = first.select_action(_observation(1.0))
    second_action = second.select_action(_observation(2.0))

    assert torch.equal(first_action, expected_action(torch.full((1, 2), 1.0), 1, 3))
    assert torch.equal(second_action, expected_action(torch.full((1, 2), 2.0), 0, 3))
    assert len(shared.policy.batch_sizes) == 3


def test_concurrent_sessions_are_batched_and_correct() -> None:
    config = FakePolicyConfig(n_action_steps=1, chunk_size=2, predict_delay_s=0.005)
    shared = _shared(config, max_batch=8, max_wait_s=0.05)
    sessions = [BatchedPolicy(shared) for _ in range(4)]
    calls_per_session = 25
    barrier = threading.Barrier(len(sessions))

    def drive(index: int) -> bool:
        session = sessions[index]
        state = torch.full((1, 2), float(index + 1))
        barrier.wait()
        for call in range(calls_per_session):
            action = session.select_action({STATE_KEY: state.clone(), "task": "stack"})
            if not torch.equal(action, expected_action(state, call, 1)):
                return False
        return True

    with ThreadPoolExecutor(max_workers=len(sessions)) as executor:
        results = list(executor.map(drive, range(len(sessions))))

    stats = shared.scheduler.stats()
    assert all(results)
    assert stats["requests"] == len(sessions) * calls_per_session
    assert sum(shared.policy.batch_sizes) == stats["requests"]
    assert max(shared.policy.batch_sizes) > 1, stats


def test_incompatible_observations_run_in_separate_groups() -> None:
    config = FakePolicyConfig(n_action_steps=1, chunk_size=2, predict_delay_s=0.005)
    shared = _shared(config, max_wait_s=0.05)
    narrow = BatchedPolicy(shared)
    wide = BatchedPolicy(shared)
    barrier = threading.Barrier(2)

    def run(session: BatchedPolicy, value: float, dims: int) -> torch.Tensor:
        barrier.wait()
        return session.select_action(_observation(value, dims))

    with ThreadPoolExecutor(max_workers=2) as executor:
        narrow_future = executor.submit(run, narrow, 1.0, 2)
        wide_future = executor.submit(run, wide, 2.0, 3)
        narrow_action = narrow_future.result(timeout=5)
        wide_action = wide_future.result(timeout=5)

    assert torch.equal(narrow_action, torch.full((1, 2), 1.0))
    assert torch.equal(wide_action, torch.full((1, 3), 2.0))
    assert sorted(shared.policy.batch_sizes) == [1, 1]


def test_prediction_errors_reach_every_waiter_and_do_not_poison_the_scheduler() -> None:
    config = FakePolicyConfig(n_action_steps=1, chunk_size=2)
    shared = _shared(config, max_wait_s=0.0)
    session = BatchedPolicy(shared)
    shared.policy.fail_next = True

    with pytest.raises(RuntimeError, match="fake policy failure"):
        session.select_action(_observation(1.0))

    action = session.select_action(_observation(1.0))
    assert torch.equal(action, torch.full((1, 2), 1.0))


def test_predict_action_chunk_returns_full_chunks() -> None:
    config = FakePolicyConfig(n_action_steps=2, chunk_size=5)
    session = BatchedPolicy(_shared(config))
    state = torch.full((1, 2), 3.0)

    chunk = session.predict_action_chunk({STATE_KEY: state})

    assert torch.equal(chunk, expected_chunk(state, 5))
    with pytest.raises(TypeError):
        session.predict_action_chunk({STATE_KEY: state}, inference_delay=0)


def test_temporal_ensembler_is_per_session(monkeypatch: pytest.MonkeyPatch) -> None:
    class RecordingEnsembler:
        def __init__(self, coefficient: float, chunk_size: int) -> None:
            self.coefficient = coefficient
            self.chunk_size = chunk_size
            self.updates = 0
            self.resets = 0

        def reset(self) -> None:
            self.resets += 1

        def update(self, actions: torch.Tensor) -> torch.Tensor:
            self.updates += 1
            return actions[:, 0]

    monkeypatch.setattr(adapter, "_make_temporal_ensembler", RecordingEnsembler)
    config = FakePolicyConfig(n_action_steps=1, chunk_size=4, temporal_ensemble_coeff=0.01)
    shared = _shared(config)
    first = BatchedPolicy(shared)
    second = BatchedPolicy(shared)

    action = first.select_action(_observation(1.0))
    first.select_action(_observation(1.0))
    second.reset()

    assert torch.equal(action, torch.full((1, 2), 1.0))
    assert first._temporal_ensembler.updates == 2
    assert first._temporal_ensembler.resets == 0
    assert second._temporal_ensembler.updates == 0
    assert second._temporal_ensembler.resets == 1
    assert first._temporal_ensembler.chunk_size == 4


def test_device_placement_is_shared_and_conflicts_are_rejected() -> None:
    shared = _shared(FakePolicyConfig())
    session = BatchedPolicy(shared)

    assert session.to("cpu") is session
    assert session.to(torch.device("cpu")) is session
    assert session.eval() is session
    assert session.train(False) is session
    with pytest.raises(RuntimeError):
        session.train()
    assert session.supports_rtc() is False
    assert session.config is shared.policy.config

    session.select_action(_observation(1.0))
    with pytest.raises(RuntimeError, match="already serving"):
        session.to("meta")


def test_shared_policy_cache_loads_once_per_key(monkeypatch: pytest.MonkeyPatch) -> None:
    SharedPolicy.reset_cache()
    monkeypatch.setenv(scheduler.MAX_BATCH_ENV, "3")
    monkeypatch.setenv(scheduler.MAX_WAIT_MS_ENV, "7.5")
    loads = 0

    def loader() -> FakeChunkPolicy:
        nonlocal loads
        loads += 1
        return FakeChunkPolicy(FakePolicyConfig())

    first = SharedPolicy.get("policy-a", loader)
    second = SharedPolicy.get("policy-a", loader)
    other = SharedPolicy.get("policy-b", loader)

    assert first is second
    assert other is not first
    assert loads == 2
    assert first.scheduler.max_batch == 3
    assert first.scheduler.max_wait_s == pytest.approx(0.0075)
    SharedPolicy.reset_cache()


def test_invalid_env_values_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    SharedPolicy.reset_cache()
    monkeypatch.setenv(scheduler.MAX_BATCH_ENV, "0")
    with pytest.raises(ValueError, match=scheduler.MAX_BATCH_ENV):
        SharedPolicy.get("bad-batch", lambda: FakeChunkPolicy(FakePolicyConfig()))
    monkeypatch.delenv(scheduler.MAX_BATCH_ENV)
    monkeypatch.setenv(scheduler.MAX_WAIT_MS_ENV, "-1")
    with pytest.raises(ValueError, match=scheduler.MAX_WAIT_MS_ENV):
        SharedPolicy.get("bad-wait", lambda: FakeChunkPolicy(FakePolicyConfig()))
    SharedPolicy.reset_cache()


def test_scheduler_rejects_observations_without_a_batch_dimension() -> None:
    scheduler = BatchScheduler(lambda batch: batch[STATE_KEY], max_batch=2, max_wait_s=0.0)
    with pytest.raises(ValueError, match="batch dimension"):
        scheduler.predict({STATE_KEY: torch.tensor(1.0)})
    with pytest.raises(ValueError, match="no tensors"):
        scheduler.predict({"task": "stack"})


def test_observations_with_non_row_tensors_run_alone() -> None:
    """GR00T's preprocessed batch carries flattened image patches whose leading axis is not the row."""
    seen: list[int] = []

    def predict(batch: dict[str, Any]) -> torch.Tensor:
        seen.append(int(batch[STATE_KEY].shape[0]))
        time.sleep(0.005)
        return batch[STATE_KEY] + batch["pixel_values"].sum()

    scheduler = BatchScheduler(predict, max_batch=4, max_wait_s=0.05)
    barrier = threading.Barrier(2)

    def run(value: float) -> torch.Tensor:
        barrier.wait()
        return scheduler.predict({STATE_KEY: torch.full((1, 2), value), "pixel_values": torch.ones(704, 8)})

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.submit(run, 1.0), executor.submit(run, 2.0)
        assert torch.equal(first.result(timeout=5), torch.full((1, 2), 1.0 + 704 * 8))
        assert torch.equal(second.result(timeout=5), torch.full((1, 2), 2.0 + 704 * 8))
    assert seen == [1, 1]


def test_scheduler_reports_wrong_row_counts() -> None:
    scheduler = BatchScheduler(lambda batch: batch[STATE_KEY][:1], max_batch=2, max_wait_s=0.0)
    with pytest.raises(RuntimeError, match="rows"):
        scheduler.predict({STATE_KEY: torch.zeros(2, 2)})


def test_session_cap_is_reserved_before_the_model_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two loads racing on a full-slot server must not both create sessions."""
    SharedPolicy.reset_cache()
    # an earlier test's session held only by a reference cycle would take the one slot
    gc.collect()
    monkeypatch.setenv(sessions.MAX_SESSIONS_ENV, "1")
    monkeypatch.setenv(cascade.CASCADE_LOCATIONS_ENV, "")  # no siblings: cascade fails fast
    config = FakePolicyConfig(n_action_steps=1, chunk_size=2)
    release = threading.Event()
    started = threading.Event()

    def slow_loader() -> FakeChunkPolicy:
        started.set()
        release.wait(timeout=5)
        return FakeChunkPolicy(config)

    def load() -> BatchedPolicy:
        return sessions.create_session(config, "cap-test", slow_loader, session_factory=BatchedPolicy)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(load)
        assert started.wait(timeout=5)
        # the first load holds the only slot while its model is still loading
        with pytest.raises(sessions.SessionCapacityError):
            load()
        release.set()
        session = first.result(timeout=5)
    assert sessions.session_count() >= 1
    assert session.get_batching_stats()["sessions_on_server"] >= 1
    del session
    SharedPolicy.reset_cache()


def test_self_host_never_advertises_a_wildcard_or_loopback_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POD_IP", "10.244.1.7")
    assert cascade.self_host() == "10.244.1.7"
    monkeypatch.delenv("POD_IP")
    monkeypatch.setenv("REMOTERHOST", "0.0.0.0")
    host = cascade.self_host()
    assert host not in ("", "0.0.0.0", "localhost")


def test_overflow_servers_come_after_discovered_siblings(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeRuntime:
        loclock = threading.Lock()
        runloc: ClassVar[dict[str, dict[str, Any]]] = {
            "k": {"choices": ["10.0.0.9:30001", "10.0.0.3:30001"], "weights": [1.0, 1.0]}
        }

        @staticmethod
        def islocself(location: str) -> bool:
            return location == "tcp://10.0.0.9:30001"

    from remoter import remoter as runtime

    monkeypatch.setattr(runtime, "remoter", FakeRuntime())
    monkeypatch.setattr(runtime, "remoterparams", {"port": 30001})
    monkeypatch.setenv("POD_IP", "10.0.0.9")
    monkeypatch.delenv(cascade.CASCADE_LOCATIONS_ENV, raising=False)
    monkeypatch.setenv(cascade.OVERFLOW_SERVERS_ENV, "cloud.example:30002, 10.0.0.3:30001")

    assert cascade.sibling_locations() == ["10.0.0.3:30001", "cloud.example:30002"]
    # a visited overflow server is skipped like any other sibling
    assert cascade.sibling_locations(visited=("cloud.example:30002",)) == ["10.0.0.3:30001"]


def test_pressure_reason_reports_the_first_trigger_over_its_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        cascade.GPU_MEMORY_MAX_PERCENT_ENV,
        cascade.GPU_UTILIZATION_MAX_PERCENT_ENV,
        cascade.PRESSURE_URL_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cascade, "gpu_memory_percent", lambda: 91.0)
    monkeypatch.setattr(cascade, "gpu_utilization_percent", lambda: 40.0)
    monkeypatch.setattr(cascade, "remote_pressure", lambda: 0.9)

    # nothing configured: never a reason to cascade, whatever the readings say
    assert cascade.pressure_reason() is None
    assert cascade.pressure_snapshot() == {}

    monkeypatch.setenv(cascade.GPU_MEMORY_MAX_PERCENT_ENV, "90")
    assert cascade.pressure_reason() == "GPU memory 91.0% above 90.0%"
    monkeypatch.setenv(cascade.GPU_MEMORY_MAX_PERCENT_ENV, "95")
    assert cascade.pressure_reason() is None

    monkeypatch.setenv(cascade.GPU_UTILIZATION_MAX_PERCENT_ENV, "30")
    assert cascade.pressure_reason() == "GPU utilization 40.0% above 30.0%"
    monkeypatch.setenv(cascade.GPU_UTILIZATION_MAX_PERCENT_ENV, "0")

    monkeypatch.setenv(cascade.PRESSURE_URL_ENV, "http://metrics.example/")
    monkeypatch.setenv(cascade.PRESSURE_MAX_ENV, "0.8")
    assert cascade.pressure_reason() == "pressure metric 0.9 above 0.8"
    assert cascade.pressure_snapshot() == {"gpu_memory_percent": 91.0, "remote_pressure": 0.9}
    # an unreadable metric never blocks a load
    monkeypatch.setattr(cascade, "remote_pressure", lambda: None)
    assert cascade.pressure_reason() is None


def test_remote_pressure_reads_nested_keys_from_the_metrics_server(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    import urllib.request

    from remoter.batching.metrics_server import PressureMetrics, serve

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    metrics = PressureMetrics({"gpu": {"pressure": 0.25}, "pressure": 0.5})
    server = serve("127.0.0.1", port, metrics)
    try:
        url = f"http://127.0.0.1:{port}/"
        monkeypatch.setenv(cascade.PRESSURE_URL_ENV, url)
        monkeypatch.setenv(cascade.PRESSURE_TIMEOUT_S_ENV, "5")
        monkeypatch.delenv(cascade.PRESSURE_KEY_ENV, raising=False)
        assert cascade.remote_pressure() == 0.5
        monkeypatch.setenv(cascade.PRESSURE_KEY_ENV, "gpu.pressure")
        assert cascade.remote_pressure() == 0.25

        request = urllib.request.Request(url, data=b'{"gpu": {"pressure": 0.9}}', method="PUT")
        with urllib.request.urlopen(request, timeout=5) as response:
            assert json.loads(response.read())["gpu"] == {"pressure": 0.9}
        assert cascade.remote_pressure() == 0.9

        monkeypatch.setenv(cascade.PRESSURE_KEY_ENV, "missing")
        assert cascade.remote_pressure() is None
    finally:
        server.shutdown()
