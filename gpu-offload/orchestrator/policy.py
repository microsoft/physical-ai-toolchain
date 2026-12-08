"""Where a new session goes: an existing server with room, or a new server on a target.

Pure functions over snapshots, so every rule is testable without a cluster. The
service takes its lock, builds the snapshot, calls :func:`choose`, and acts on
the decision.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# A reservation stands for a client that was sent to a server but whose session the
# server's metrics may not show yet. Reservations older than the server's latest
# sample (minus this slack) are assumed to be counted there already.
RESERVATION_SLACK_S = 2.0
RESERVATION_TTL_S = 60.0
# a server with no sessions for this long is retired
IDLE_GRACE_S = 120.0
# Docker servers exit on their own after this long without sessions, so they stop even
# when the orchestrator is gone; longer than the grace, so the orchestrator normally acts first
IDLE_EXIT_S = 600.0
# a robot that moved, or was placed, stays put this long
COOLDOWN_S = 300.0
# a moving robot's next call carries the move; one that makes none within this is left where it is
MOVE_TIMEOUT_S = 120.0
TRIGGER_WINDOW_S = 60.0
# the time a robot takes to execute one chunk (16 actions at 30 Hz): its next must be back by then
CHUNK_BUDGET_MS = 533.0


@dataclass
class Trigger:
    """Hysteresis on one server metric: move out above ``high``, move back only below ``low``.

    Either must hold for ``window_s`` in a row. Built-in metrics, read from the
    servers' own reports: ``pressure`` (the server's pressure metric, e.g. from
    ``remoter.batching.metrics_server``), ``gpuUtilization`` (busiest GPU, 0-1),
    and ``chunkBudgetRatio`` (p95 server time per chunk over the last minute plus
    the target's network allowance, over the chunk budget). A trigger with a
    ``query`` is a PromQL expression instead, evaluated by Prometheus; its name
    is free and each server's value is the result sample labeled with its name.
    """

    metric: str
    high: float
    low: float
    window_s: float = TRIGGER_WINDOW_S
    query: str = ""  # PromQL; empty for a built-in metric

    @classmethod
    def from_dict(cls, metric: str, raw: dict[str, Any]) -> Trigger:
        query = str(raw.get("query") or "").strip()
        if not query and metric not in METRICS:
            raise ValueError(f"unknown trigger metric {metric!r}; one of {sorted(METRICS)}, or give a query")
        if query and metric in METRICS:
            raise ValueError(f"trigger {metric}: a query trigger needs a name other than a built-in metric")
        trigger = cls(
            metric=metric,
            high=float(raw["high"]),
            low=float(raw["low"]),
            window_s=float(raw.get("windowS", TRIGGER_WINDOW_S)),
            query=query,
        )
        if not trigger.low < trigger.high:
            raise ValueError(f"trigger {metric}: low must be below high")
        return trigger

    def value(self, server: ServerState, target: TargetConfig) -> float | None:
        if self.query:
            return server.queried.get(self.metric)
        return METRICS[self.metric](server, target)


def _pressure(server: ServerState, target: TargetConfig) -> float | None:
    return server.pressure


def _gpu_utilization(server: ServerState, target: TargetConfig) -> float | None:
    values = [gpu.get("utilization_percent") for gpu in server.gpus]
    values = [value for value in values if value is not None]
    return max(values) / 100.0 if values else None


def _chunk_budget_ratio(server: ServerState, target: TargetConfig) -> float | None:
    p95 = server.chunks.get("p95_ms")
    if p95 is None:
        # a server nobody uses is as fast as it gets; one whose robots are idle tells nothing
        if server.metrics_at and server.sessions == 0:
            p95 = 0.0
        else:
            return None
    return (float(p95) + target.network_allowance_ms) / target.chunk_budget_ms


METRICS = {"pressure": _pressure, "gpuUtilization": _gpu_utilization, "chunkBudgetRatio": _chunk_budget_ratio}


@dataclass
class Thresholds:
    """Above any of these a server or target takes no new sessions; None disables one."""

    gpu_memory_percent: float | None = 90.0
    gpu_utilization_percent: float | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None, base: Thresholds | None = None) -> Thresholds:
        base = base or cls()
        raw = raw or {}
        return cls(
            gpu_memory_percent=raw.get("gpuMemoryPercent", base.gpu_memory_percent),
            gpu_utilization_percent=raw.get("gpuUtilizationPercent", base.gpu_utilization_percent),
        )


@dataclass
class TargetConfig:
    name: str
    tier: str
    kind: str  # "kubernetes" | "docker"
    max_servers: int = 1
    max_sessions: int = 1
    thresholds: Thresholds = field(default_factory=Thresholds)
    node_selector: dict[str, str] = field(default_factory=dict)  # kubernetes
    agent: str = ""  # docker: the agent's name under xavier/agent/
    profiles: dict[str, str] = field(default_factory=dict)  # docker: server image -> agent profile
    idle_grace_s: float = IDLE_GRACE_S
    idle_exit_s: float = IDLE_EXIT_S  # docker only; 0 = never exit on its own
    triggers: list[Trigger] = field(default_factory=list)
    server_env: dict[str, str] = field(default_factory=dict)  # kubernetes: extra server environment
    chunk_budget_ms: float = CHUNK_BUDGET_MS
    network_allowance_ms: float = 0.0  # round trip a robot adds to reach this target's servers

    def can_run(self, image: str) -> bool:
        return self.kind == "kubernetes" or image in self.profiles


@dataclass
class ServerState:
    name: str
    target: str
    key: str
    location: str = ""
    ready: bool = False
    starting: bool = False  # a placeholder for a server being started: joinable, not yet reachable
    exited: bool = False  # its process is gone for good (a Docker server that exited): remove it
    sessions: int = 0  # live plus reserved, as the server last reported
    metrics_at: float = 0.0  # when sessions/gpus were sampled; 0 = never
    gpus: list[dict[str, Any]] = field(default_factory=list)
    namespace: str = ""
    # client connections and their sessions, as the server reports them
    connections: list[dict[str, Any]] = field(default_factory=list)
    pressure: float | None = None
    admin: dict[str, Any] = field(default_factory=dict)  # how the target reaches the server's /move
    chunks: dict[str, Any] = field(default_factory=dict)  # server time per chunk (serverstats "chunks")
    node: str = ""  # the Kubernetes node, or the Docker target's agent
    unschedulable: str = ""  # Kubernetes: why no node can take its pod; empty if scheduled or ready
    # it has no GPU of its own (no nvidia.com/gpu claim, or a Docker host's): a new server would
    # share its GPUs, so their load also says whether one fits. A server with its own GPU being
    # busy closes only that server; a new one gets another GPU or is not scheduled.
    shared_gpu: bool = False
    queried: dict[str, float] = field(default_factory=dict)  # query trigger name -> value from Prometheus
    # the workload and stage it was built from (Kubernetes servers): a restarted
    # orchestrator rebuilds its template for the key from them
    workload: str = ""
    stage: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "target": self.target,
            "key": self.key,
            "location": self.location,
            "ready": self.ready,
            "starting": self.starting,
            "exited": self.exited,
            "sessions": self.sessions,
            "gpus": self.gpus,
            "namespace": self.namespace,
            "connections": self.connections,
            "pressure": self.pressure,
            "node": self.node,
            "chunkP95Ms": self.chunks.get("p95_ms"),
            "queried": self.queried,
            "sharedGpu": self.shared_gpu,
            "unschedulable": self.unschedulable,
        }


@dataclass
class Reservation:
    server: str
    client: str
    workload: str
    at: float


@dataclass
class Decision:
    server: ServerState | None = None  # join this server
    target: TargetConfig | None = None  # or start a new server here


class NoCapacity(RuntimeError):
    """No server has room and no target may start one."""


def gpu_over(gpus: list[dict[str, Any]], thresholds: Thresholds) -> str | None:
    """The first threshold the GPU readings are above, as a reason; None if within all."""
    for gpu in gpus:
        total = gpu.get("memory_total_mib") or 0
        if thresholds.gpu_memory_percent is not None and total:
            percent = 100.0 * gpu.get("memory_used_mib", 0) / total
            if percent >= thresholds.gpu_memory_percent:
                return f"GPU {gpu.get('index', '?')} memory {percent:.0f}% >= {thresholds.gpu_memory_percent:.0f}%"
        utilization = gpu.get("utilization_percent")
        limit = thresholds.gpu_utilization_percent
        if limit is not None and utilization is not None and utilization >= limit:
            return f"GPU {gpu.get('index', '?')} utilization {utilization}% >= {limit:.0f}%"
    return None


def used_slots(server: ServerState, reservations: list[Reservation], now: float) -> int:
    pending = sum(
        1
        for reservation in reservations
        if reservation.server == server.name
        and now - reservation.at < RESERVATION_TTL_S
        and reservation.at > server.metrics_at - RESERVATION_SLACK_S
    )
    return server.sessions + pending


def choose(
    key: str,
    image: str,
    servers: list[ServerState],
    targets: list[TargetConfig],
    tier_order: list[str],
    reservations: list[Reservation],
    now: float,
    target_gpus: dict[str, list[dict[str, Any]]] | None = None,
    slots: int = 1,
    blocked: set[str] | None = None,
    new_servers: bool = True,
    skip: set[str] | None = None,
) -> Decision:
    """Pick a server with room for ``slots`` more sessions of ``key``, else a target to start one on.

    The earliest tier wins: a server with room there is joined (batching costs
    no GPU memory), the fullest first so the others can empty out; else a new
    server is started there if its target is below its limits; else the next
    tier is tried the same way. So a new edge server beats joining a cloud one. Servers in
    ``blocked`` (a trigger above its high threshold) take nothing; targets in
    ``skip`` (one could not schedule a server just now) start none.

    A server takes sessions until it is full or hot (its GPUs over a threshold, or
    a trigger above high). A target starts servers until ``maxServers``, or its
    scheduler finds no room; only GPUs a new server would share (a Docker host's,
    or those of servers without a GPU of their own) being over a threshold also
    stop it.
    """
    blocked = blocked or set()
    skip = skip or set()
    target_gpus = target_gpus or {}
    by_name = {target.name: target for target in targets}
    rank = {tier: index for index, tier in enumerate(tier_order)}

    def tier_rank(target: TargetConfig) -> int:
        return rank.get(target.tier, len(rank))

    reasons: list[str] = []
    candidates = []
    for server in servers:
        target = by_name.get(server.target)
        if server.key != key or target is None or not (server.ready or server.starting):
            continue
        if server.name in blocked:
            reasons.append(f"{server.name}: above a trigger's high threshold")
            continue
        used = used_slots(server, reservations, now)
        if used + slots > target.max_sessions:
            reasons.append(f"{server.name}: {used}/{target.max_sessions} sessions")
            continue
        over = gpu_over(server.gpus, target.thresholds)
        if over:
            reasons.append(f"{server.name}: {over}")
            continue
        candidates.append((tier_rank(target), -used, server.name, server))
    best = min(candidates) if candidates else None
    if not new_servers:
        if best is not None:
            return Decision(server=best[3])
        raise NoCapacity("; ".join(reasons) or "no server with room")

    for target in sorted(targets, key=lambda item: (tier_rank(item), item.name)):
        if best is not None and tier_rank(target) >= best[0]:
            break  # a server with room on this tier or an earlier one beats a new server here
        if not target.can_run(image):
            reasons.append(f"{target.name}: no profile for {image}")
            continue
        if target.name in skip:
            reasons.append(f"{target.name}: no node can take another server")
            continue
        count = sum(1 for server in servers if server.target == target.name)
        if count >= target.max_servers:
            reasons.append(f"{target.name}: {count}/{target.max_servers} servers")
            continue
        readings = list(target_gpus.get(target.name, []))
        readings.extend(gpu for s in servers if s.target == target.name and s.shared_gpu for gpu in s.gpus)
        over = gpu_over(readings, target.thresholds)
        if over:
            reasons.append(f"{target.name}: {over}")
            continue
        return Decision(target=target)
    if best is not None:
        return Decision(server=best[3])
    raise NoCapacity("; ".join(reasons) or "no targets configured")
