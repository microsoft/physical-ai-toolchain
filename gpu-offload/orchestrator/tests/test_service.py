"""Orchestrator placement with fake targets: concurrency, starts, joins, refusals."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import kube
import pytest
import service
from policy import IDLE_GRACE_S, ServerState, Trigger

CONFIG = {
    "tierOrder": ["edge", "overflow"],
    "defaults": {"maxSessions": 1},
    "readyTimeoutS": 10,
    "targets": [
        {"name": "edge", "tier": "edge", "kind": "kubernetes", "maxServers": 2},
        {"name": "azure", "tier": "overflow", "kind": "docker", "agent": "a",
         "profiles": {"img": "p"}, "maxSessions": 1},
    ],
}  # fmt: skip


class FakeTarget:
    """Starts servers that become ready after ``delay`` and report what the test sets."""

    def __init__(self, name: str, delay: float = 0.2, fail: str = "", room: int | None = None) -> None:
        self.name = name
        self.delay = delay
        self.fail = fail
        self.room = room  # servers the scheduler can place; later ones stay unschedulable
        self.servers: dict[str, ServerState] = {}
        self.started = 0
        self.stopped: list[str] = []
        self.marks: list[tuple[str, str, str]] = []
        self.requests: list = []
        self.lock = threading.Lock()

    def start(self, request) -> ServerState:
        if self.fail:
            raise RuntimeError(self.fail)
        with self.lock:
            self.started += 1
            self.requests.append(request)
            name = f"{self.name}-{self.started}"
        state = ServerState(name, self.name, request.key, namespace="ns")
        self.servers[name] = state
        if self.room is not None and len(self.servers) > self.room:
            state.unschedulable = "0/2 nodes are available: 2 Insufficient nvidia.com/gpu."
            return ServerState(name, self.name, request.key, namespace="ns")
        threading.Timer(self.delay, self._ready, args=(name,)).start()
        return ServerState(name, self.name, request.key, namespace="ns")

    def _ready(self, name: str) -> None:
        state = self.servers[name]
        state.ready, state.location = True, f"tcp://{name}:30001"

    def refresh(self) -> list[ServerState]:
        return [ServerState(**{**vars(s)}) for s in self.servers.values()]

    def stop(self, server: ServerState) -> None:
        self.stopped.append(server.name)
        self.servers.pop(server.name, None)

    def mark_move(self, server: ServerState, connection: str, location: str) -> None:
        if self.fail:
            raise RuntimeError(self.fail)
        self.marks.append((server.name, connection, location))


@pytest.fixture(autouse=True)
def _fast_ready_poll(monkeypatch):
    monkeypatch.setattr(service, "READY_POLL_S", 0.05)


def make(edge=None, azure=None):
    config = service.OrchestratorConfig.from_dict(CONFIG)
    targets = {"edge": edge or FakeTarget("edge"), "azure": azure or FakeTarget("azure")}
    request = SimpleNamespace(key="k", image="img", namespace="ns")
    return service.Orchestrator(config, targets, lambda workload, stage: request), targets


def test_concurrent_robots_each_get_a_slot_and_spill_to_the_next_tier():
    orchestrator, targets = make()
    with ThreadPoolExecutor(3) as pool:
        locations = list(pool.map(lambda i: orchestrator.place(f"ns/Job/robot-{i}", "gpu", f"c{i}", True), range(3)))
    assert sorted(locations) == ["tcp://azure-1:30001", "tcp://edge-1:30001", "tcp://edge-2:30001"]
    assert targets["edge"].started == 2 and targets["azure"].started == 1
    with pytest.raises(service.PlacementRefused, match="no room"):
        orchestrator.place("ns/Job/robot-3", "gpu", "c3", True)


def test_a_robot_joins_a_server_that_is_still_starting():
    config = dict(CONFIG, defaults={"maxSessions": 2})
    orchestrator = service.Orchestrator(
        service.OrchestratorConfig.from_dict(config),
        {"edge": FakeTarget("edge", delay=0.5), "azure": FakeTarget("azure")},
        lambda workload, stage: SimpleNamespace(key="k", image="img", namespace="ns"),
    )
    with ThreadPoolExecutor(2) as pool:
        locations = list(pool.map(lambda i: orchestrator.place(f"ns/Job/r{i}", "gpu", f"c{i}", True), range(2)))
    assert locations == ["tcp://edge-1:30001"] * 2
    assert orchestrator.targets["edge"].started == 1


def test_calls_without_a_session_reuse_a_ready_server_and_take_no_slot():
    orchestrator, _ = make()
    first = orchestrator.place("ns/Job/r0", "gpu", "c0", True)
    orchestrator.refresh()
    assert orchestrator.place("ns/Job/r0", "gpu", "c0", False) == first
    assert len(orchestrator.reservations) == 1


def test_refresh_replaces_the_view_and_keeps_reservations_for_live_servers():
    orchestrator, targets = make()
    orchestrator.place("ns/Job/r0", "gpu", "c0", True)
    targets["edge"].servers["edge-1"].sessions = 1
    orchestrator.refresh()
    assert orchestrator.servers["edge-1"].sessions == 1
    del targets["edge"].servers["edge-1"]  # the server went away
    orchestrator.refresh()
    assert "edge-1" not in orchestrator.servers and orchestrator.reservations == []


def test_a_failed_start_is_reported_and_leaves_no_placeholder():
    orchestrator, _ = make(edge=FakeTarget("edge", fail="image missing"))
    with pytest.raises(service.PlacementRefused, match="image missing"):
        orchestrator.place("ns/Job/r0", "gpu", "c0", True)
    assert orchestrator.servers == {} and orchestrator.reservations == []
    assert "xavier_placements_total{" not in orchestrator.metrics_text()  # nobody was placed


def test_an_unreachable_target_is_skipped():
    class Down(FakeTarget):
        def refresh(self):
            raise RuntimeError("agent did not answer")

    orchestrator, targets = make(edge=FakeTarget("edge"), azure=Down("azure"))
    orchestrator.refresh()
    targets["edge"].servers.update({f"x{i}": ServerState(f"x{i}", "edge", "k", "tcp://x", True, sessions=1)
                                    for i in range(2)})  # fmt: skip
    orchestrator.refresh()
    with pytest.raises(service.PlacementRefused, match="2/2 servers"):
        orchestrator.place("ns/Job/r0", "gpu", "c0", True)
    assert orchestrator.status()["targets"][1]["reachable"] is False


def test_http_api():
    orchestrator, _ = make()
    server = ThreadingHTTPServer(("127.0.0.1", 0), service.make_handler(orchestrator))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        body = json.dumps({"workload": "ns/Job/r0", "stage": "gpu", "client": "c", "session": True}).encode()
        with urllib.request.urlopen(urllib.request.Request(f"{base}/place", data=body, method="POST")) as response:
            assert json.loads(response.read()) == {"location": "tcp://edge-1:30001"}
        with urllib.request.urlopen(f"{base}/status") as response:
            status = json.loads(response.read())
        assert [s["name"] for s in status["servers"]] == ["edge-1"]
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(urllib.request.Request(f"{base}/place", data=b"{}", method="POST"))
        assert error.value.code == 400
    finally:
        server.shutdown()
        server.server_close()


def _refusal(orchestrator) -> tuple[int, dict]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), service.make_handler(orchestrator))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    body = json.dumps({"workload": "ns/Job/r9", "stage": "gpu", "client": "c9", "session": True}).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/place", data=body, method="POST")
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        return error.value.code, json.loads(error.value.read())
    finally:
        server.shutdown()
        server.server_close()


def test_the_front_may_retry_a_refusal_for_room_but_not_a_failed_start():
    orchestrator, _ = make()
    for i in range(3):
        orchestrator.place(f"ns/Job/r{i}", "gpu", f"c{i}", True)
    code, answer = _refusal(orchestrator)  # every target full
    assert code == 503 and answer["retry"] is True and "no room" in answer["error"]

    failing, _ = make(edge=FakeTarget("edge", fail="image missing"))
    code, answer = _refusal(failing)
    assert code == 503 and answer["retry"] is False and "image missing" in answer["error"]


def test_config_validation():
    with pytest.raises(ValueError, match="needs agent"):
        service.OrchestratorConfig.from_dict({"targets": [{"name": "d", "kind": "docker"}]})
    with pytest.raises(ValueError, match="unique"):
        service.OrchestratorConfig.from_dict({"targets": [{"name": "a"}, {"name": "a"}]})
    config = service.OrchestratorConfig.from_dict(CONFIG)
    assert [t.max_sessions for t in config.targets] == [1, 1] and config.tier_order == ["edge", "overflow"]


def _sampled(target: FakeTarget, name: str, sessions: int) -> None:
    """The server reports ``sessions`` in a fresh metrics sample."""
    state = target.servers[name]
    state.sessions, state.metrics_at = sessions, time.time()


def test_a_server_idle_for_its_grace_is_retired_and_never_placed_on_again():
    orchestrator, targets = make()
    orchestrator.place("ns/Job/r0", "gpu", "c0", True)
    _sampled(targets["edge"], "edge-1", 1)
    orchestrator.refresh()
    orchestrator.reservations.clear()  # the session is counted by the server now
    # status measures idle time on the monotonic clock: the test's times are in its past
    idle_at = time.monotonic() - 1000
    assert orchestrator.retire_idle(now=idle_at - 1000) == []

    _sampled(targets["edge"], "edge-1", 0)  # the robot left
    orchestrator.refresh()
    assert orchestrator.retire_idle(now=idle_at) == []  # idle from now on
    assert orchestrator.status()["servers"][0]["idleS"] >= 0
    assert orchestrator.retire_idle(now=idle_at + IDLE_GRACE_S - 1) == []
    assert orchestrator.retire_idle(now=idle_at + IDLE_GRACE_S) == ["edge-1"]
    assert targets["edge"].stopped == ["edge-1"] and "edge-1" not in orchestrator.servers


def test_a_session_or_reservation_resets_the_idle_clock():
    orchestrator, targets = make()
    orchestrator.place("ns/Job/r0", "gpu", "c0", True)
    _sampled(targets["edge"], "edge-1", 0)
    orchestrator.refresh()
    # sent there but not loaded yet: the reservation keeps it
    assert orchestrator.retire_idle(now=0) == [] and orchestrator.retire_idle(now=10_000) == []
    orchestrator.reservations.clear()
    orchestrator.retire_idle(now=10_000)
    _sampled(targets["edge"], "edge-1", 1)
    orchestrator.refresh()
    orchestrator.retire_idle(now=10_001)
    _sampled(targets["edge"], "edge-1", 0)
    orchestrator.refresh()
    assert orchestrator.retire_idle(now=10_002) == []
    assert orchestrator.retire_idle(now=10_002 + IDLE_GRACE_S) == ["edge-1"]


def test_missing_metrics_never_count_as_idle():
    orchestrator, _ = make()
    orchestrator.place("ns/Job/r0", "gpu", "c0", True)
    orchestrator.reservations.clear()
    orchestrator.refresh()  # ready, but no sample yet
    assert orchestrator.retire_idle(now=0) == [] and orchestrator.retire_idle(now=10_000) == []


def test_an_unschedulable_server_is_deleted_and_the_robot_goes_to_the_next_tier():
    orchestrator, targets = make(edge=FakeTarget("edge", room=1))
    assert orchestrator.place("ns/Job/r0", "gpu", "c0", True) == "tcp://edge-1:30001"
    # no GPU free for a second edge server: it is deleted, not waited on, and r1 overflows
    assert orchestrator.place("ns/Job/r1", "gpu", "c1", True) == "tcp://azure-1:30001"
    assert targets["edge"].stopped == ["edge-2"]
    orchestrator.refresh()
    assert set(orchestrator.servers) == {"edge-1", "azure-1"}
    assert [r.server for r in orchestrator.reservations] == ["edge-1", "azure-1"]
    text = orchestrator.metrics_text()
    assert 'xavier_server_starts_total{result="unschedulable",target="edge"} 1' in text
    # the edge attempt placed nobody: only where each robot went counts
    assert 'xavier_placements_total{decision="new",target="edge",tier="edge"} 1' in text
    assert 'xavier_placements_total{decision="new",target="azure",tier="overflow"} 1' in text
    # a GPU frees up: the next new server tries the edge first again
    targets["edge"].room = 2
    assert orchestrator.place("ns/Job/r2", "gpu", "c2", True) == "tcp://edge-3:30001"


def test_robots_waiting_on_an_unschedulable_server_all_move_on():
    config = dict(CONFIG, targets=[{**target, "maxSessions": 2} for target in CONFIG["targets"]])
    orchestrator = service.Orchestrator(
        service.OrchestratorConfig.from_dict(config),
        {"edge": FakeTarget("edge", room=0), "azure": FakeTarget("azure")},
        lambda workload, stage: SimpleNamespace(key="k", image="img", namespace="ns"),
    )
    with ThreadPoolExecutor(2) as pool:
        locations = list(pool.map(lambda i: orchestrator.place(f"ns/Job/r{i}", "gpu", f"c{i}", True), range(2)))
    assert locations == ["tcp://azure-1:30001"] * 2


def test_each_robot_tries_a_new_edge_server_before_joining_the_cloud():
    config = dict(CONFIG, targets=[{**target, "maxSessions": 2} for target in CONFIG["targets"]])
    edge = FakeTarget("edge", room=0)  # another workload holds the edge GPU
    orchestrator = service.Orchestrator(
        service.OrchestratorConfig.from_dict(config),
        {"edge": edge, "azure": FakeTarget("azure")},
        lambda workload, stage: SimpleNamespace(key="k", image="img", namespace="ns"),
    )
    assert orchestrator.place("ns/Job/r0", "gpu", "c0", True) == "tcp://azure-1:30001"
    assert orchestrator.place("ns/Job/r1", "gpu", "c1", True) == "tcp://azure-1:30001"
    assert edge.stopped == ["edge-1", "edge-2"]  # r1 tried the edge too
    edge.room = 1  # the GPU is free again
    edge.servers.clear()
    assert orchestrator.place("ns/Job/r2", "gpu", "c2", True) == "tcp://edge-3:30001"


def test_an_unschedulable_server_no_start_waits_on_is_retired():
    orchestrator, targets = make()
    # left by an orchestrator that restarted while the server was pending
    targets["edge"].servers["xo-1"] = ServerState("xo-1", "edge", "k", unschedulable="Insufficient nvidia.com/gpu")
    orchestrator.refresh()
    assert orchestrator.retire_idle(now=0) == ["xo-1"]
    assert targets["edge"].stopped == ["xo-1"]


def test_an_exited_server_is_removed_at_once():
    orchestrator, targets = make()
    targets["azure"].servers["xo-1"] = ServerState("xo-1", "azure", "k", exited=True)
    orchestrator.refresh()
    assert orchestrator.retire_idle(now=0) == ["xo-1"]
    assert targets["azure"].stopped == ["xo-1"]


def test_a_retired_server_still_listed_is_not_placed_on():
    class SlowStop(FakeTarget):
        def stop(self, server):  # the server takes a while to go
            self.stopped.append(server.name)

    orchestrator, targets = make(edge=SlowStop("edge"))
    orchestrator.place("ns/Job/r0", "gpu", "c0", True)
    orchestrator.reservations.clear()
    _sampled(targets["edge"], "edge-1", 0)
    orchestrator.refresh()
    orchestrator.retire_idle(now=0)
    assert orchestrator.retire_idle(now=IDLE_GRACE_S) == ["edge-1"]
    orchestrator.refresh()
    assert "edge-1" not in orchestrator.servers
    assert orchestrator.place("ns/Job/r1", "gpu", "c1", True) == "tcp://edge-2:30001"


def test_a_call_without_a_session_goes_to_the_preferred_server_while_it_lives():
    orchestrator, targets = make()
    first = orchestrator.place("ns/Job/r0", "gpu", "c0", True)
    second = orchestrator.place("ns/Job/r1", "gpu", "c1", True)
    orchestrator.refresh()
    assert (first, second) == ("tcp://edge-1:30001", "tcp://edge-2:30001")
    assert orchestrator.place("ns/Job/r1", "gpu", "c1", False, prefer=second) == second
    del targets["edge"].servers["edge-2"]  # retired
    orchestrator.refresh()
    assert orchestrator.place("ns/Job/r1", "gpu", "c1", False, prefer=second) == first


def test_idle_settings_are_validated():
    raw = {"defaults": {"idleGraceS": 30}, "targets": [
        {"name": "edge"}, {"name": "d", "kind": "docker", "agent": "a", "idleExitS": 0}]}  # fmt: skip
    config = service.OrchestratorConfig.from_dict(raw)
    assert [t.idle_grace_s for t in config.targets] == [30, 30] and config.targets[1].idle_exit_s == 0
    with pytest.raises(ValueError, match="longer than idleGraceS"):
        service.OrchestratorConfig.from_dict(
            {"targets": [{"name": "d", "kind": "docker", "agent": "a", "idleGraceS": 300, "idleExitS": 200}]}
        )


MOVE_CONFIG = {
    "tierOrder": ["edge", "overflow"],
    "defaults": {"maxSessions": 2, "cooldownS": 300},
    "targets": [
        {"name": "edge", "tier": "edge", "kind": "kubernetes", "maxServers": 1,
         "triggers": {"pressure": {"high": 0.85, "low": 0.5, "windowS": 60}}},
        {"name": "azure", "tier": "overflow", "kind": "docker", "agent": "a", "profiles": {"img": "p"}},
    ],
}  # fmt: skip


def _moving_setup(edge=None):
    edge, azure = edge or FakeTarget("edge"), FakeTarget("azure")
    orchestrator = service.Orchestrator(
        service.OrchestratorConfig.from_dict(MOVE_CONFIG),
        {"edge": edge, "azure": azure},
        lambda workload, stage: SimpleNamespace(key="k", image="img", namespace="ns"),
    )
    connections = [{"connection": c, "sessions": 1, "age_s": 600.0, "moving": False} for c in ("a", "b")]
    edge.servers["edge-1"] = ServerState("edge-1", "edge", "k", "tcp://edge-1:1", True, sessions=2,
                                         metrics_at=time.time(), pressure=0.95, connections=connections)  # fmt: skip
    azure.servers["xo-1"] = ServerState("xo-1", "azure", "k", "zenoh://xavier/xo-1", True, metrics_at=time.time())
    orchestrator.refresh()
    return orchestrator, edge, azure


def _wait_until(predicate, timeout_s=5.0):
    deadline = time.monotonic() + timeout_s
    while not predicate():
        assert time.monotonic() < deadline, "condition not met"
        time.sleep(0.01)


def test_a_hot_server_has_one_robot_marked_to_move_and_the_next_move_waits_a_window():
    orchestrator, edge, _ = _moving_setup()
    # a mark is timed on the monotonic clock: the test's times end near it, not far off
    start = time.monotonic() - 60
    assert orchestrator.rebalance(now=start) is None  # hot, but not for the window yet
    plan = orchestrator.rebalance(now=start + 60)
    assert plan is not None and plan.destination.name == "xo-1"
    _wait_until(lambda: edge.marks)
    assert edge.marks == [("edge-1", plan.connection, "zenoh://xavier/xo-1")]
    assert orchestrator.status()["move"]["to"] == "zenoh://xavier/xo-1"
    assert orchestrator.rebalance(now=start + 70) is None  # one move at a time
    # the robot's next call carried the move: it is gone from the edge server
    state = edge.servers["edge-1"]
    state.connections = [c for c in state.connections if c["connection"] != plan.connection]
    state.metrics_at = time.time()
    orchestrator.refresh()
    moved_at = start + 75
    orchestrator.rebalance(now=moved_at)
    assert orchestrator.move is None and orchestrator.next_move_at == moved_at + 60
    assert orchestrator.rebalance(now=start + 100) is None  # still hot, but the last move's effect is not measured yet


def test_a_failed_mark_ends_the_move_and_backs_off():
    orchestrator, _, _ = _moving_setup(edge=FakeTarget("edge", fail="admin port closed"))
    orchestrator.rebalance(now=1000)
    assert orchestrator.rebalance(now=1060) is not None
    _wait_until(lambda: orchestrator.move is None)
    assert orchestrator.next_move_at > time.monotonic()


def test_a_server_above_high_takes_no_new_robot():
    orchestrator, _, _ = _moving_setup()
    orchestrator.rebalance(now=1000)
    edge_state = orchestrator.servers["edge-1"]
    edge_state.sessions, edge_state.connections = 1, edge_state.connections[:1]
    assert orchestrator.place("ns/Job/r9", "gpu", "c9", True) == "zenoh://xavier/xo-1"


def test_trigger_settings_come_from_defaults_or_the_target():
    config = service.OrchestratorConfig.from_dict(
        {"defaults": {"triggers": {"gpuUtilization": {"high": 0.9, "low": 0.4}}, "cooldownS": 60},
         "targets": [{"name": "a"}, {"name": "b", "triggers": {}}, {"name": "c", "serverEnv": {"X": 1}}]}
    )  # fmt: skip
    assert [len(t.triggers) for t in config.targets] == [1, 0, 1]
    assert config.cooldown_s == 60 and config.targets[2].server_env == {"X": "1"}


QUERY_CONFIG = {
    **MOVE_CONFIG,
    "prometheus": {"url": "http://prometheus:9090"},
    "targets": [
        {**MOVE_CONFIG["targets"][0],
         "triggers": {"busy": {"query": "max by (server) (x)", "high": 0.85, "low": 0.5, "windowS": 60}}},
        MOVE_CONFIG["targets"][1],
    ],
}  # fmt: skip


class FakeSource:
    def __init__(self, values=None, error: str = "") -> None:
        self.values = values or {}
        self.error = error
        self.queries: list[str] = []

    def query(self, expression: str) -> dict[str, float]:
        self.queries.append(expression)
        if self.error:
            import promsource

            raise promsource.QueryError(self.error)
        return dict(self.values)


def test_a_query_trigger_moves_a_robot_on_what_prometheus_answers():
    orchestrator, edge, _ = _moving_setup()
    orchestrator.config = service.OrchestratorConfig.from_dict(QUERY_CONFIG)
    edge.servers["edge-1"].pressure = None  # the built-in metric is not what is judged now
    orchestrator.source = FakeSource({"edge-1": 0.95, "elsewhere": 1.0})
    orchestrator.refresh()
    orchestrator.query_triggers()
    assert orchestrator.servers["edge-1"].queried == {"busy": 0.95}
    assert orchestrator.rebalance(now=1000) is None
    orchestrator.refresh()  # a fresh view keeps the last query's values
    assert orchestrator.servers["edge-1"].queried == {"busy": 0.95}
    plan = orchestrator.rebalance(now=1060)
    assert plan is not None and "busy 0.95" in plan.reason
    assert orchestrator.source.queries == ["max by (server) (x)"]


def test_a_failed_query_leaves_its_trigger_without_values():
    orchestrator, _, _ = _moving_setup()
    orchestrator.config = service.OrchestratorConfig.from_dict(QUERY_CONFIG)
    orchestrator.source = FakeSource(error="connection refused")
    orchestrator.query_triggers()
    orchestrator.rebalance(now=1000)
    assert orchestrator.servers["edge-1"].queried == {} and orchestrator.rebalance(now=1060) is None


def test_query_triggers_are_validated():
    no_url = {k: v for k, v in QUERY_CONFIG.items() if k != "prometheus"}
    with pytest.raises(ValueError, match="no prometheus\\.url"):
        service.OrchestratorConfig.from_dict(no_url)
    other = {**QUERY_CONFIG["targets"][0], "name": "e2", "triggers": {"busy": {"query": "y", "high": 1, "low": 0}}}
    clash = {**QUERY_CONFIG, "targets": [QUERY_CONFIG["targets"][0], other]}
    with pytest.raises(ValueError, match="one name, one query"):
        service.OrchestratorConfig.from_dict(clash)
    with pytest.raises(ValueError, match="other than a built-in"):
        Trigger.from_dict("pressure", {"query": "x", "high": 1, "low": 0})
    config = service.OrchestratorConfig.from_dict(
        {**QUERY_CONFIG, "defaults": {"chunkBudgetMs": 400}, "prometheus": {"url": "http://p:9090", "serverLabel": "s"}}
    )
    assert config.prometheus_server_label == "s" and config.targets[0].chunk_budget_ms == 400


def test_metrics_cover_every_server_and_count_what_happened():
    orchestrator, edge, _ = _moving_setup()
    edge.servers["edge-1"].chunks = {"count": 3, "sum_s": 0.6, "buckets": [[0.1, 1], [0.5, 2]], "p95_ms": 310.0}
    edge.servers["edge-1"].gpus = [{"index": 0, "memory_used_mib": 1, "memory_total_mib": 2, "utilization_percent": 50}]
    edge.servers["edge-1"].node = "gpu-node-1"
    orchestrator.refresh()
    orchestrator.place("ns/Job/r9", "gpu", "c9", True)  # edge is full: joins xo-1
    lines = set(orchestrator.metrics_text().splitlines())
    edge_labels = 'server="edge-1",target="edge",tier="edge"'
    assert f'xavier_server_info{{{edge_labels},key="k",namespace="",node="gpu-node-1"}} 1' in lines
    assert f"xavier_server_sessions{{{edge_labels}}} 2" in lines
    assert f"xavier_server_connections{{{edge_labels}}} 2" in lines
    assert f'xavier_server_trigger_value{{{edge_labels},trigger="pressure"}} 0.95' in lines
    assert f'xavier_server_chunk_seconds_bucket{{{edge_labels},le="0.5"}} 2' in lines
    assert f'xavier_server_chunk_seconds_bucket{{{edge_labels},le="+Inf"}} 3' in lines
    assert f"xavier_server_chunk_p95_seconds{{{edge_labels}}} 0.31" in lines
    assert f'xavier_server_gpu_utilization_ratio{{{edge_labels},gpu="0"}} 0.5' in lines
    assert f"xavier_server_blocked{{{edge_labels}}} 1" in lines
    assert 'xavier_trigger_threshold{target="edge",tier="edge",trigger="pressure",bound="high"} 0.85' in lines
    assert 'xavier_placements_total{decision="join",target="azure",tier="overflow"} 1' in lines
    assert 'xavier_target_servers{target="azure",tier="overflow"} 1' in lines


def test_metrics_over_http():
    orchestrator, _ = make()
    server = ThreadingHTTPServer(("127.0.0.1", 0), service.make_handler(orchestrator))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/metrics") as response:
            assert response.headers["Content-Type"].startswith("text/plain")
            assert "xavier_move_in_flight 0" in response.read().decode()
    finally:
        server.shutdown()
        server.server_close()


class FakeAuthenticator:
    """Tokens are '<namespace>:<pod>'; anything else is refused."""

    def caller(self, token):
        import auth

        namespace, _, pod = token.partition(":")
        if not pod:
            raise auth.Unauthorized("token not accepted")
        return auth.Caller(namespace, "default", pod)


def _post(base, token=None, workload="ns/Job/r0"):
    body = json.dumps({"workload": workload, "stage": "gpu", "client": "c", "session": True}).encode()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    request = urllib.request.Request(f"{base}/place", data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_only_a_workloads_own_front_is_placed():
    orchestrator, targets = make()
    server = ThreadingHTTPServer(("127.0.0.1", 0), service.make_handler(orchestrator, FakeAuthenticator()))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert _post(base)[0] == 401
        assert _post(base, "bad")[0] == 401
        assert _post(base, "other-ns:r0-remote-server-gpu-1")[0] == 403
        assert _post(base, "ns:debug-shell")[0] == 403
        assert targets["edge"].started == 0, "nothing starts for a refused caller"
        assert _post(base, "ns:r0-remote-server-gpu-5d9c7-x2x") == (200, {"location": "tcp://edge-1:30001"})
        with urllib.request.urlopen(f"{base}/status") as response:  # from inside the pod
            assert response.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_a_server_that_never_becomes_ready_is_deleted():
    config = dict(CONFIG, readyTimeoutS=0.3)
    edge = FakeTarget("edge", delay=1000)  # its pod never gets ready: an image that does not pull, say
    orchestrator = service.Orchestrator(
        service.OrchestratorConfig.from_dict(config),
        {"edge": edge, "azure": FakeTarget("azure")},
        lambda workload, stage: SimpleNamespace(key="k", image="img", namespace="ns"),
    )
    with pytest.raises(service.PlacementRefused, match="not ready"):
        orchestrator.place("ns/Job/r0", "gpu", "c0", True)
    _wait_until(lambda: edge.stopped == ["edge-1"])
    orchestrator.refresh()
    assert "edge-1" not in orchestrator.servers, "it holds no slot of maxServers"


def test_the_poll_loop_keeps_going_after_a_step_fails(monkeypatch):
    monkeypatch.setattr(service, "POLL_INTERVAL_S", 0.01)
    orchestrator, _ = make()
    retired = []
    monkeypatch.setattr(orchestrator, "refresh", lambda: (_ for _ in ()).throw(RuntimeError("API server hiccup")))
    monkeypatch.setattr(orchestrator, "retire_idle", lambda: retired.append(1))
    stop = threading.Event()
    thread = threading.Thread(target=orchestrator.poll_forever, args=(stop,), daemon=True)
    thread.start()
    _wait_until(lambda: len(retired) >= 3)
    stop.set()
    thread.join(5)


def test_a_move_starts_no_server_past_max_servers():
    orchestrator, targets = make()
    request = SimpleNamespace(key="k", image="img", namespace="ns")
    orchestrator.key_requests["k"] = request
    # the plan saw only servers with fresh metrics; a starting one has none yet
    orchestrator.servers["edge-1"] = ServerState("edge-1", "edge", "k", "tcp://edge-1:1", True)
    orchestrator.servers["starting-edge"] = ServerState("starting-edge", "edge", "k", starting=True)
    edge_config = next(t for t in orchestrator.config.targets if t.name == "edge")
    plan = SimpleNamespace(destination=None, target=edge_config, connection="c0", sessions=1,
                           source=ServerState("xo-1", "azure", "k", "zenoh://xavier/xo-1", True))  # fmt: skip
    flight = service._MoveInFlight(plan, time.monotonic())
    orchestrator.move = flight
    orchestrator._run_move(flight)
    assert targets["edge"].started == 0 and orchestrator.move is None
    assert 'xavier_moves_total{result="failed"} 1' in orchestrator.metrics_text()


def test_a_server_started_for_a_move_logs_the_move_and_keeps_the_template_workload():
    orchestrator, targets = make()
    # the model's last placement came from another robot than the one that moves
    request = SimpleNamespace(key="k", image="img", namespace="ns", workload_id="ns/Job/r1")
    orchestrator.key_requests["k"] = request
    edge_config = next(t for t in orchestrator.config.targets if t.name == "edge")
    plan = SimpleNamespace(destination=None, target=edge_config, connection="tcp://r0:1", sessions=1,
                           source=ServerState("xo-1", "azure", "k", "zenoh://xavier/xo-1", True))  # fmt: skip
    flight = service._MoveInFlight(plan, time.monotonic())
    orchestrator.move = flight
    orchestrator._run_move(flight)
    started = targets["edge"].requests
    # the server still records a workload it can be rebuilt from; the log names the move
    assert [r.workload_id for r in started] == ["ns/Job/r1"]
    assert kube.start_purpose(started[0]) == "for a move of tcp://r0:1 (built from ns/Job/r1)"
    assert kube.start_purpose(request) == "for ns/Job/r1", "the template is not changed"


def test_a_restarted_orchestrator_recovers_start_templates_from_running_servers():
    resolved = []

    def resolve(workload, stage):
        resolved.append((workload, stage))
        return SimpleNamespace(key="k", image="img", namespace="ns", workload_id=workload)

    edge = FakeTarget("edge")
    # placed by the orchestrator before the restart: this one has no template for "k"
    edge.servers["edge-1"] = ServerState("edge-1", "edge", "k", "tcp://edge-1:1", True,
                                         workload="ns/Job/r0", stage="gpu")  # fmt: skip
    edge.servers["old-1"] = ServerState("old-1", "edge", "k2", "tcp://old-1:1", True)  # built before the annotations
    orchestrator = service.Orchestrator(
        service.OrchestratorConfig.from_dict(CONFIG), {"edge": edge, "azure": FakeTarget("azure")}, resolve
    )

    orchestrator.refresh()
    orchestrator.refresh()

    assert resolved == [("ns/Job/r0", "gpu")], "each workload is read once"
    assert orchestrator.key_requests["k"].workload_id == "ns/Job/r0" and orchestrator.images["k"] == "img"
    assert "k2" not in orchestrator.key_requests


def test_a_template_that_cannot_be_recovered_is_not_retried_every_poll():
    resolved = []

    def resolve(workload, stage):
        resolved.append(workload)
        raise ValueError(f"{workload} is not an offload workload")

    edge = FakeTarget("edge")
    edge.servers["edge-1"] = ServerState("edge-1", "edge", "k", "tcp://edge-1:1", True,
                                         workload="ns/Job/gone", stage="gpu")  # fmt: skip
    orchestrator = service.Orchestrator(
        service.OrchestratorConfig.from_dict(CONFIG), {"edge": edge, "azure": FakeTarget("azure")}, resolve
    )

    orchestrator.refresh()
    orchestrator.refresh()

    assert resolved == ["ns/Job/gone"] and "k" not in orchestrator.key_requests


def test_placements_outside_the_served_namespaces_are_refused():
    resolved = []

    def resolve(workload, stage):
        resolved.append(workload)
        return SimpleNamespace(key="k", image="img", namespace=workload.split("/")[0])

    config = service.OrchestratorConfig.from_dict(dict(CONFIG, namespaces=["robots", "robots"]))
    assert config.namespaces == ("robots",)
    orchestrator = service.Orchestrator(config, {"edge": FakeTarget("edge"), "azure": FakeTarget("azure")}, resolve)
    assert orchestrator.place("robots/Job/r0", "gpu", "c0", True) == "tcp://edge-1:30001"
    code, answer = _refusal(orchestrator)  # ns/Job/r9
    assert code == 403 and "not served" in answer["error"]
    assert resolved == ["robots/Job/r0"], "an unserved workload is not read from the API server"
    for bad in ("robots", [""], [3]):
        with pytest.raises(ValueError, match="namespaces"):
            service.OrchestratorConfig.from_dict(dict(CONFIG, namespaces=bad))
    assert service.OrchestratorConfig.from_dict(CONFIG).namespaces == ()
