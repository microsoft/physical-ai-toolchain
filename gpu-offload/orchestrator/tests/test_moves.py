"""When a running robot moves: hysteresis, cooldown, projection, and missing data."""

from __future__ import annotations

import moves
import pytest
from policy import ServerState, TargetConfig, Trigger

IMAGE = "img"
PRESSURE = Trigger("pressure", high=0.85, low=0.5, window_s=60)
EDGE = TargetConfig("edge", "edge", "kubernetes", max_servers=1, max_sessions=2, triggers=[PRESSURE])
CLOUD = TargetConfig("azure", "overflow", "docker", max_servers=1, max_sessions=2, agent="a", profiles={IMAGE: "p"})
TIERS = ["edge", "overflow"]
COOLDOWN = 300.0


def conn(name, age=600.0, sessions=1, moving=False):
    return {"connection": name, "sessions": sessions, "age_s": age, "moving": moving}


def server(name, target="edge", sessions=0, pressure=None, connections=(), ready=True):
    return ServerState(name, target, "k", f"tcp://{name}:1", ready=ready, sessions=sessions, metrics_at=1.0,
                       pressure=pressure, connections=list(connections))  # fmt: skip


def plan(servers, tracker, now, targets=(EDGE, CLOUD), images=None):
    images = {"k": IMAGE} if images is None else images
    return moves.plan_move(list(servers), list(targets), TIERS, [], tracker, now, 1000.0, COOLDOWN, images)


def track(tracker, servers, now, targets=(EDGE, CLOUD)):
    tracker.update(list(servers), {t.name: t for t in targets}, now)


def edge_with(pressure, *connections):
    return server("edge-1", sessions=len(connections), pressure=pressure, connections=connections)


def test_a_server_hot_for_its_whole_window_sheds_one_robot_to_the_next_tier():
    tracker = moves.TriggerTracker()
    cloud = server("xo-cloud", "azure")
    edge = edge_with(0.95, conn("a", age=900), conn("b", age=400))
    track(tracker, [edge, cloud], now=0)
    assert plan([edge, cloud], tracker, now=59) is None  # not for the whole window yet
    track(tracker, [edge, cloud], now=60)
    move = plan([edge, cloud], tracker, now=60)
    assert move.source is edge and move.connection == "b" and move.destination is cloud
    assert "pressure 0.95 >= 0.85" in move.reason


def test_a_value_oscillating_around_high_never_moves_anyone():
    tracker = moves.TriggerTracker()
    cloud = server("xo-cloud", "azure")
    for step in range(40):
        edge = edge_with(0.9 if step % 2 else 0.8, conn("a"), conn("b"))
        track(tracker, [edge, cloud], now=step * 5.0)
        assert plan([edge, cloud], tracker, now=step * 5.0) is None


def test_robots_inside_their_cooldown_or_already_moving_stay():
    tracker = moves.TriggerTracker()
    edge = edge_with(0.95, conn("young", age=COOLDOWN - 1), conn("moving", moving=True))
    cloud = server("xo-cloud", "azure")
    track(tracker, [edge, cloud], now=0)
    track(tracker, [edge, cloud], now=100)
    assert plan([edge, cloud], tracker, now=100) is None


def test_with_no_server_there_the_move_starts_one_only_if_the_image_is_known():
    tracker = moves.TriggerTracker()
    edge = edge_with(0.95, conn("a"))
    track(tracker, [edge], now=0)
    track(tracker, [edge], now=60)
    assert plan([edge], tracker, now=60).target is CLOUD
    assert plan([edge], tracker, now=60, images={}) is None


def test_a_robot_moves_back_once_the_edge_stays_low_and_has_room_after_it():
    tracker = moves.TriggerTracker()
    cloud = server("xo-cloud", "azure", sessions=1, connections=[conn("b")])
    edge = edge_with(0.3, conn("a"))
    track(tracker, [edge, cloud], now=0)
    assert plan([edge, cloud], tracker, now=59) is None
    track(tracker, [edge, cloud], now=60)
    move = plan([edge, cloud], tracker, now=60)
    assert move.source is cloud and move.connection == "b" and move.destination is edge
    # 0.45 with one session projects to 0.9 with one more: it would bounce straight out
    edge = edge_with(0.45, conn("a"))
    tracker = moves.TriggerTracker()
    track(tracker, [edge, cloud], now=0)
    track(tracker, [edge, cloud], now=60)
    assert plan([edge, cloud], tracker, now=60) is None


@pytest.mark.parametrize("pressure", [None, 0.6])
def test_no_data_or_a_value_between_the_thresholds_neither_moves_out_nor_back(pressure):
    tracker = moves.TriggerTracker()
    cloud = server("xo-cloud", "azure", sessions=1, connections=[conn("b")])
    edge = edge_with(pressure, conn("a"))
    for now in (0, 60, 120):
        track(tracker, [edge, cloud], now=now)
    assert plan([edge, cloud], tracker, now=120) is None


def test_without_triggers_a_robot_moves_back_to_room_on_an_earlier_tier():
    edge_target = TargetConfig("edge", "edge", "kubernetes", max_servers=1, max_sessions=2)
    tracker = moves.TriggerTracker()
    edge = server("edge-1", sessions=1, connections=[conn("a")])
    cloud = server("xo-cloud", "azure", sessions=1, connections=[conn("b")])
    move = plan([edge, cloud], tracker, now=0, targets=(edge_target, CLOUD))
    assert move.source is cloud and move.destination is edge
    full = server("edge-1", sessions=2, connections=[conn("a"), conn("c")])
    assert plan([full, cloud], tracker, now=0, targets=(edge_target, CLOUD)) is None


def test_a_server_above_high_takes_no_new_robot_even_briefly():
    tracker = moves.TriggerTracker()
    edge = edge_with(0.9, conn("a"))
    assert tracker.blocked([edge], {"edge": EDGE}) == {"edge-1"}
    assert tracker.blocked([edge_with(0.84, conn("a"))], {"edge": EDGE}) == set()


def test_trigger_config_is_validated():
    with pytest.raises(ValueError, match="unknown trigger"):
        Trigger.from_dict("latency", {"high": 1, "low": 0})
    with pytest.raises(ValueError, match="low must be below high"):
        Trigger.from_dict("pressure", {"high": 0.5, "low": 0.5})
    assert Trigger.from_dict("gpuUtilization", {"high": 0.85, "low": 0.5, "windowS": 30}).window_s == 30


def test_the_chunk_budget_ratio_adds_the_targets_network_allowance():
    target = TargetConfig("azure", "overflow", "docker", chunk_budget_ms=500, network_allowance_ms=50)
    trigger = Trigger("chunkBudgetRatio", high=0.85, low=0.5)
    busy = server("xo-1", "azure", sessions=1)
    busy.chunks = {"p95_ms": 400.0}
    assert trigger.value(busy, target) == pytest.approx(0.9)
    # idle robots tell nothing; an empty server is as fast as it gets
    assert trigger.value(server("xo-2", "azure", sessions=1), target) is None
    assert trigger.value(server("xo-3", "azure"), target) == pytest.approx(0.1)


def test_an_idle_destination_is_charged_the_robots_share_where_it_runs_now():
    # the edge holds no sessions, but its GPU is shared: 0.4 is someone else's load
    gpu = Trigger("gpuUtilization", high=0.85, low=0.5, window_s=60)
    edge_target = TargetConfig("edge", "edge", "kubernetes", max_servers=1, max_sessions=2, triggers=[gpu])
    cloud_target = TargetConfig("azure", "overflow", "docker", max_servers=1, max_sessions=2, agent="a",
                                profiles={IMAGE: "p"}, triggers=[gpu])  # fmt: skip
    targets = (edge_target, cloud_target)

    def scene(cloud_util):
        edge = server("edge-1")
        edge.gpus = [{"utilization_percent": 40.0}]
        cloud = server("xo-cloud", "azure", sessions=1, connections=[conn("b")])
        cloud.gpus = [] if cloud_util is None else [{"utilization_percent": cloud_util * 100}]
        return [edge, cloud]

    for cloud_util, moves_back in ((0.7, False), (0.3, True), (None, False)):
        tracker = moves.TriggerTracker()
        servers = scene(cloud_util)
        track(tracker, servers, now=0, targets=targets)
        track(tracker, servers, now=60, targets=targets)
        move = plan(servers, tracker, now=60, targets=targets)
        # 0.4 + 0.7 would go hot at once; 0.4 + 0.3 stays below high; no value, no move
        assert (move is not None) == moves_back, cloud_util
