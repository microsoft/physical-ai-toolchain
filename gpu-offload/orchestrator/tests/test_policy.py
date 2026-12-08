from __future__ import annotations

import pytest
from policy import RESERVATION_TTL_S, NoCapacity, Reservation, ServerState, TargetConfig, Thresholds
from policy import choose as choose_placement

IMAGE = "lerobot-so101:groot"
EDGE = TargetConfig("edge", "edge", "kubernetes", max_servers=2, max_sessions=1)
ROBOT = TargetConfig("robot-node", "robot", "kubernetes", max_servers=1, max_sessions=1)
CLOUD = TargetConfig("azure", "overflow", "docker", max_servers=1, max_sessions=2, agent="a", profiles={IMAGE: "p"})
TIERS = ["edge", "robot", "overflow"]


def server(name, target="edge", key="k", sessions=0, gpus=None, ready=True, metrics_at=100.0, shared=True):
    return ServerState(name, target, key, f"tcp://{name}:1", ready=ready, sessions=sessions,
                       gpus=gpus or [], metrics_at=metrics_at, shared_gpu=shared)  # fmt: skip


def gpu(used, total=1000, util=10):
    return {"index": 0, "memory_used_mib": used, "memory_total_mib": total, "utilization_percent": util}


def choose(servers, targets=(EDGE, ROBOT, CLOUD), reservations=(), now=101.0, target_gpus=None, skip=None):
    return choose_placement("k", IMAGE, list(servers), list(targets), TIERS, list(reservations), now, target_gpus,
                         skip=skip)  # fmt: skip


def test_first_robot_starts_a_server_on_the_first_tier():
    assert choose([]).target is EDGE


def test_a_server_with_room_is_joined_before_a_new_server_on_its_tier_or_later():
    roomy = server("s1", sessions=0)
    assert choose([roomy]).server is roomy
    cloud = server("c1", target="azure", sessions=1)
    assert choose([server("e1", sessions=1), server("e2", sessions=1), cloud]).target is ROBOT


def test_a_new_edge_server_beats_joining_the_cloud():
    cloud = server("c1", target="azure", sessions=1)
    assert choose([cloud]).target is EDGE
    full_edge = [server("e1", sessions=1), server("e2", sessions=1), server("r1", target="robot-node", sessions=1)]
    assert choose([*full_edge, cloud]).server is cloud  # no earlier tier can start one
    assert choose([cloud], skip={"edge", "robot-node"}).server is cloud  # no GPU free for one


def test_full_servers_fill_tiers_in_order():
    one = server("s1", sessions=1)
    assert choose([one]).target is EDGE  # edge may run two servers
    two = server("s2", sessions=1)
    assert choose([one, two]).target is ROBOT
    three = server("s3", target="robot-node", sessions=1)
    assert choose([one, two, three]).target is CLOUD


def test_earlier_tier_then_fuller_server_is_preferred():
    cloud = server("c", target="azure", sessions=0)
    fuller = server("c2", target="azure", sessions=1)
    edge = server("e", sessions=0)
    assert choose([cloud, fuller, edge]).server is edge
    assert choose([cloud, fuller], targets=[CLOUD]).server is fuller


def test_a_reservation_newer_than_the_last_sample_takes_the_slot():
    s1 = server("s1", sessions=0, metrics_at=100.0)
    fresh = Reservation("s1", "c", "w", at=100.5)
    assert choose([s1], reservations=[fresh]).target is EDGE  # s1 is taken: start another
    counted = Reservation("s1", "c", "w", at=90.0)  # older than the sample: already in sessions
    assert choose([s1], reservations=[counted]).server is s1
    expired = Reservation("s1", "c", "w", at=101.0 - RESERVATION_TTL_S - 1)
    assert choose([s1], reservations=[expired]).server is s1


def test_gpu_thresholds_close_servers_and_targets():
    busy = server("s1", sessions=0, gpus=[gpu(950)])
    assert choose([busy], targets=[EDGE, CLOUD]).target is CLOUD, "edge GPU memory 95% >= 90%"
    hot = TargetConfig("edge", "edge", "kubernetes", max_servers=2,
                       thresholds=Thresholds(gpu_memory_percent=None, gpu_utilization_percent=85))  # fmt: skip
    warm = server("s1", gpus=[gpu(100, util=86)])
    assert choose([warm], targets=[hot, CLOUD]).target is CLOUD
    assert choose([], targets=[EDGE, CLOUD], target_gpus={"edge": [gpu(990)]}).target is CLOUD


def test_a_hot_gpu_of_its_own_closes_its_server_but_not_the_target():
    # 2 nodes x 4 GPUs, a GPU per server: one server's full GPU leaves seven others
    edge = TargetConfig("edge", "edge", "kubernetes", max_servers=8, max_sessions=2)
    hot = server("s1", sessions=1, gpus=[gpu(950)], shared=False)
    assert choose([hot], targets=[edge, CLOUD]).target is edge
    # sharing the node's GPUs, the new server would land on the same full GPU
    shared = server("s1", sessions=1, gpus=[gpu(950)], shared=True)
    assert choose([shared], targets=[edge, CLOUD]).target is CLOUD


def test_a_target_that_could_not_schedule_a_server_is_skipped_for_new_servers_only():
    roomy = server("s1", sessions=0)
    assert choose([roomy], skip={"edge"}).server is roomy  # its running servers still take robots
    assert choose([], skip={"edge"}).target is ROBOT
    with pytest.raises(NoCapacity, match="no node can take another server"):
        choose([], targets=[EDGE], skip={"edge"})


def test_starting_servers_are_joinable_and_unready_ones_are_not():
    placeholder = ServerState("starting-1", "azure", "k", starting=True)
    assert choose([placeholder], targets=[CLOUD]).server is placeholder
    crashed = server("s1", ready=False)
    assert choose([crashed], targets=[EDGE]).target is EDGE  # counts toward maxServers, takes no session
    with pytest.raises(NoCapacity, match="2/2 servers"):
        choose([crashed, server("s2", ready=False)], targets=[EDGE])


def test_no_capacity_lists_every_reason():
    with pytest.raises(NoCapacity) as error:
        full = server("s1", target="robot-node", sessions=1)
        choose([full], targets=[ROBOT, TargetConfig("d", "overflow", "docker")])
    assert "1/1 sessions" in str(error.value) and "no profile" in str(error.value)
