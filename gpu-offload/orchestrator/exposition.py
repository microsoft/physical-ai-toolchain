"""The orchestrator's view in the Prometheus text format (``GET /metrics``).

Every server is reported here, including those on Docker hosts that Prometheus
cannot reach, so one scrape of the orchestrator covers the whole fleet: its
load and chunk latency as the servers last reported them (``xavier_server_*``,
labeled ``server``, ``target``, ``tier``), the trigger values moves were judged
on, per-target capacity, and counters of placements, starts, moves, and
retirements.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import ClassVar

from policy import ServerState, TargetConfig

Labels = tuple[tuple[str, str], ...]


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(labels: Labels) -> str:
    return "{" + ",".join(f'{key}="{_escape(str(value))}"' for key, value in labels) + "}" if labels else ""


def _number(value: float) -> str:
    value = float(value)
    return str(int(value)) if value.is_integer() else repr(value)


@dataclass
class Family:
    name: str
    kind: str  # gauge | counter | histogram
    help: str
    samples: list[tuple[str, Labels, float]] = field(default_factory=list)  # (suffix, labels, value)

    def add(self, labels: Labels, value: float, suffix: str = "") -> None:
        self.samples.append((suffix, labels, value))


def render(families: Iterable[Family]) -> str:
    lines: list[str] = []
    for family in families:
        if not family.samples:
            continue
        lines.append(f"# HELP {family.name} {family.help}")
        lines.append(f"# TYPE {family.name} {family.kind}")
        lines.extend(
            f"{family.name}{suffix}{_labels(labels)} {_number(value)}" for suffix, labels, value in family.samples
        )
    return "\n".join(lines) + "\n"


class Counters:
    """Monotonic counts by name and labels; the caller holds the orchestrator's lock."""

    HELP: ClassVar[dict[str, str]] = {
        "xavier_placements_total": "Sessions placed, by target and whether they joined a server or started one.",
        "xavier_placement_refusals_total": "Session placements refused for lack of capacity.",
        "xavier_server_starts_total": "Servers started, by target and result.",
        "xavier_retirements_total": "Servers retired, by target and reason.",
        "xavier_moves_total": "Robot moves, by result.",
    }

    def __init__(self) -> None:
        self.values: dict[tuple[str, Labels], float] = {}

    def inc(self, name: str, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        self.values[key] = self.values.get(key, 0.0) + 1

    def families(self) -> list[Family]:
        families = {name: Family(name, "counter", text) for name, text in self.HELP.items()}
        for (name, labels), value in sorted(self.values.items()):
            families[name].add(labels, value)
        return list(families.values())


def fleet(
    servers: list[ServerState],
    targets: list[TargetConfig],
    target_gpus: dict[str, list[dict]],
    unreachable: set[str],
    blocked: set[str],
    move_in_flight: bool,
) -> list[Family]:
    """Gauges of the current view."""
    by_name = {target.name: target for target in targets}
    info = Family("xavier_server_info", "gauge", "One per server, with its key, node, and namespace.")
    ready = Family("xavier_server_ready", "gauge", "1 when the server takes calls.")
    sessions = Family("xavier_server_sessions", "gauge", "Live and reserved sessions, as the server reports.")
    connections = Family("xavier_server_connections", "gauge", "Client connections (robots) on the server.")
    pressure = Family("xavier_server_pressure", "gauge", "The pressure metric the server reads.")
    utilization = Family("xavier_server_gpu_utilization_ratio", "gauge", "GPU utilization the server sees, 0-1.")
    memory = Family("xavier_server_gpu_memory_used_bytes", "gauge", "GPU memory in use, as the server sees it.")
    memory_total = Family("xavier_server_gpu_memory_total_bytes", "gauge", "GPU memory, as the server sees it.")
    chunks = Family("xavier_server_chunk_seconds", "histogram", "Server time per action chunk: queue and forward.")
    p95 = Family("xavier_server_chunk_p95_seconds", "gauge", "p95 server time per chunk over the last minute.")
    trigger_value = Family("xavier_server_trigger_value", "gauge", "Each trigger's value as the orchestrator read it.")
    blocked_family = Family("xavier_server_blocked", "gauge", "1 while a trigger is above high: no new robots.")
    for server in sorted(servers, key=lambda s: s.name):
        target = by_name.get(server.target)
        if target is None or server.starting:
            continue
        base: Labels = (("server", server.name), ("target", server.target), ("tier", target.tier))
        info.add((*base, ("key", server.key), ("namespace", server.namespace), ("node", server.node)), 1)
        ready.add(base, 1 if server.ready else 0)
        blocked_family.add(base, 1 if server.name in blocked else 0)
        if not server.metrics_at:
            continue
        sessions.add(base, server.sessions)
        connections.add(base, sum(1 for c in server.connections if c.get("sessions", 0) > 0))
        if server.pressure is not None:
            pressure.add(base, server.pressure)
        for gpu in server.gpus:
            labels = (*base, ("gpu", str(gpu.get("index", "?"))))
            if gpu.get("utilization_percent") is not None:
                utilization.add(labels, gpu["utilization_percent"] / 100.0)
            if gpu.get("memory_used_mib") is not None:
                memory.add(labels, gpu["memory_used_mib"] * 1048576)
            if gpu.get("memory_total_mib"):
                memory_total.add(labels, gpu["memory_total_mib"] * 1048576)
        if server.chunks.get("buckets") is not None:
            for bound, count in server.chunks["buckets"]:
                chunks.add((*base, ("le", _number(bound))), count, "_bucket")
            chunks.add((*base, ("le", "+Inf")), server.chunks.get("count", 0), "_bucket")
            chunks.add(base, server.chunks.get("sum_s", 0.0), "_sum")
            chunks.add(base, server.chunks.get("count", 0), "_count")
        if server.chunks.get("p95_ms") is not None:
            p95.add(base, server.chunks["p95_ms"] / 1000.0)
        for trigger in target.triggers:
            value = trigger.value(server, target)
            if value is not None:
                trigger_value.add((*base, ("trigger", trigger.metric)), value)

    target_servers = Family("xavier_target_servers", "gauge", "Servers on the target.")
    max_servers = Family("xavier_target_max_servers", "gauge", "Most servers the target may run.")
    max_sessions = Family("xavier_target_max_sessions", "gauge", "Most sessions per server on the target.")
    reachable = Family("xavier_target_reachable", "gauge", "1 when the target answered its last poll.")
    host_gpu = Family("xavier_target_gpu_utilization_ratio", "gauge", "Docker host GPU utilization, 0-1.")
    thresholds = Family("xavier_trigger_threshold", "gauge", "Trigger thresholds per target.")
    for target in targets:
        labels: Labels = (("target", target.name), ("tier", target.tier))
        target_servers.add(labels, sum(1 for s in servers if s.target == target.name and not s.starting))
        max_servers.add(labels, target.max_servers)
        max_sessions.add(labels, target.max_sessions)
        reachable.add(labels, 0 if target.name in unreachable else 1)
        for gpu in target_gpus.get(target.name, []):
            if gpu.get("utilization_percent") is not None:
                host_gpu.add((*labels, ("gpu", str(gpu.get("index", "?")))), gpu["utilization_percent"] / 100.0)
        for trigger in target.triggers:
            for bound, value in (("high", trigger.high), ("low", trigger.low)):
                thresholds.add((*labels, ("trigger", trigger.metric), ("bound", bound)), value)
    in_flight = Family("xavier_move_in_flight", "gauge", "1 while a robot is being moved.")
    in_flight.add((), 1 if move_in_flight else 0)
    return [
        info,
        ready,
        sessions,
        connections,
        pressure,
        utilization,
        memory,
        memory_total,
        chunks,
        p95,
        trigger_value,
        blocked_family,
        target_servers,
        max_servers,
        max_sessions,
        reachable,
        host_gpu,
        thresholds,
        in_flight,
    ]
