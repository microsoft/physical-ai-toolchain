"""The orchestrator: places each new inference session on a server, starting servers on demand.

Placement fronts (``remoter.placementfront``) ask ``POST /place`` where a call
from a client workload goes. A poll loop keeps every target's servers and their
load (sessions, GPUs) current; :mod:`policy` makes the choice under one lock, so
two robots arriving together never take the same last slot. The same loop
retires servers that have had no sessions for the target's idle grace, and
moves running robots between servers when a target's triggers say so
(:mod:`moves`): it marks the robot's connection on its server, whose next call
is then answered with ``SessionMoved`` and repeated at the destination.

    POST /place   {"workload": "ns/Kind/name", "stage": "gpu", "client": "...",
                   "function": "...", "session": true, "prefer": "<location>"}
                  -> {"location": "tcp://10.42.0.17:30001"} | 503 {"error": "..."}
    GET  /status  targets, servers, reservations
    GET  /metrics the fleet in the Prometheus text format (see :mod:`exposition`)
    GET  /healthz

Config (YAML, ``--config``):

    tierOrder: [edge, robot, overflow]
    metricsPort: 9100
    defaults: {maxSessions: 1, maxServers: 1, idleGraceS: 120, thresholds: {gpuMemoryPercent: 90}}
    targets:
      - {name: edge, tier: edge, kind: kubernetes, nodeSelector: {demo.xavier/role: offload}, maxServers: 2}
      - {name: azure, tier: overflow, kind: docker, agent: azure-overflow, idleExitS: 600,
         profiles: {"lerobot-so101:groot": so101-groot}}

Each server takes sessions until ``maxSessions`` or it is hot (a GPU over a
``thresholds`` entry, or a trigger above high). A target then starts another
server, up to ``maxServers``; a Kubernetes server whose pod no node can take
(``Unschedulable``: no free GPU, say) is deleted at once and the robot goes to
the next target, and the next new server tries the earlier target again. GPUs
over a threshold also stop new servers where a new one would share them: a
Docker host's, and a Kubernetes server's that claims no ``nvidia.com/gpu``.

Moves (off unless a target has triggers, or a robot sits on a later tier than a
server with room): ``defaults.triggers`` or a target's ``triggers``, e.g.
``{pressure: {high: 0.85, low: 0.5, windowS: 60}}``; ``defaults.cooldownS``
(300) and ``moveTimeoutS`` (120). A Kubernetes target's ``serverEnv`` adds
environment to its servers, e.g. the pressure source
``BATCHED_POLICY_PRESSURE_URL``. Built-in trigger metrics are ``pressure``,
``gpuUtilization``, and ``chunkBudgetRatio`` (a target's ``chunkBudgetMs``,
default 533, and ``networkAllowanceMs``, default 0). A trigger with a ``query``
is a PromQL expression evaluated each poll in the Prometheus at
``prometheus.url`` (:mod:`promsource`), e.g.
``{gpuBusy: {query: "...", high: 0.9, low: 0.5}}``.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import auth
import exposition
import moves
import promsource
import yaml
from policy import (
    CHUNK_BUDGET_MS,
    COOLDOWN_S,
    IDLE_EXIT_S,
    IDLE_GRACE_S,
    MOVE_TIMEOUT_S,
    RESERVATION_TTL_S,
    TRIGGER_WINDOW_S,
    Decision,
    NoCapacity,
    Reservation,
    ServerState,
    TargetConfig,
    Thresholds,
    Trigger,
    choose,
)

logger = logging.getLogger("xavier-orchestrator")

POLL_INTERVAL_S = 3.0
# a workload re-created under the same name must not keep its predecessor's resolved config
REQUEST_CACHE_S = 30.0
MAX_PLACE_BODY = 64 * 1024  # a placement request is a few short strings
READY_TIMEOUT_S = 900.0
READY_POLL_S = 2.0
# a retired server may still be listed while it shuts down; it must not be placed on again
RETIRED_HIDE_S = 120.0


def _triggers(raw: dict[str, Any] | None) -> list[Trigger]:
    return [Trigger.from_dict(metric, settings or {}) for metric, settings in (raw or {}).items()]


@dataclass
class OrchestratorConfig:
    targets: list[TargetConfig]
    tier_order: list[str]
    metrics_port: int = 9100
    ready_timeout_s: float = READY_TIMEOUT_S
    cooldown_s: float = COOLDOWN_S
    move_timeout_s: float = MOVE_TIMEOUT_S
    prometheus_url: str = ""  # where query triggers are evaluated
    prometheus_server_label: str = "server"
    # "kubernetes": POST /place needs the calling front's service account token (auth.py);
    # "none" accepts any caller, for a trusted development cluster only
    placement_auth: str = "kubernetes"
    # the namespaces whose workloads it places and where it runs servers; empty: any.
    # The chart's orchestrator.namespaces sets this and grants a Role in each.
    namespaces: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> OrchestratorConfig:
        defaults = raw.get("defaults") or {}
        base = Thresholds.from_dict(defaults.get("thresholds"))
        default_triggers = defaults.get("triggers")
        targets = []
        for item in raw.get("targets") or []:
            kind = item.get("kind", "kubernetes")
            if kind not in ("kubernetes", "docker"):
                raise ValueError(f"target {item.get('name')!r}: kind must be kubernetes or docker")
            if kind == "docker" and not item.get("agent"):
                raise ValueError(f"target {item.get('name')!r}: a docker target needs agent")
            idle_grace_s = float(item.get("idleGraceS", defaults.get("idleGraceS", IDLE_GRACE_S)))
            idle_exit_s = float(item.get("idleExitS", defaults.get("idleExitS", IDLE_EXIT_S)))
            if idle_grace_s <= 0:
                raise ValueError(f"target {item.get('name')!r}: idleGraceS must be positive")
            if kind == "docker" and idle_exit_s and idle_exit_s <= idle_grace_s:
                # the server would exit while the orchestrator still counts it as placeable
                raise ValueError(f"target {item.get('name')!r}: idleExitS must be 0 or longer than idleGraceS")
            targets.append(
                TargetConfig(
                    name=str(item["name"]),
                    tier=str(item.get("tier", item["name"])),
                    kind=kind,
                    max_servers=int(item.get("maxServers", defaults.get("maxServers", 1))),
                    max_sessions=int(item.get("maxSessions", defaults.get("maxSessions", 1))),
                    thresholds=Thresholds.from_dict(item.get("thresholds"), base),
                    node_selector=dict(item.get("nodeSelector") or {}),
                    agent=str(item.get("agent", "")),
                    profiles=dict(item.get("profiles") or {}),
                    idle_grace_s=idle_grace_s,
                    idle_exit_s=idle_exit_s,
                    triggers=_triggers(item.get("triggers", default_triggers)),
                    server_env={str(k): str(v) for k, v in (item.get("serverEnv") or {}).items()},
                    chunk_budget_ms=float(item.get("chunkBudgetMs", defaults.get("chunkBudgetMs", CHUNK_BUDGET_MS))),
                    network_allowance_ms=float(item.get("networkAllowanceMs", 0.0)),
                )
            )
        names = [target.name for target in targets]
        if len(set(names)) != len(names):
            raise ValueError("target names must be unique")
        prometheus = raw.get("prometheus") or {}
        queries: dict[str, str] = {}
        for target in targets:
            if target.chunk_budget_ms <= 0:
                raise ValueError(f"target {target.name!r}: chunkBudgetMs must be positive")
            for trigger in target.triggers:
                if not trigger.query:
                    continue
                if not prometheus.get("url"):
                    raise ValueError(
                        f"target {target.name!r}: trigger {trigger.metric} has a query but no prometheus.url"
                    )
                if queries.setdefault(trigger.metric, trigger.query) != trigger.query:
                    raise ValueError(f"trigger {trigger.metric}: one name, one query across targets")
        tier_order = list(raw.get("tierOrder") or sorted({target.tier for target in targets}))
        return cls(
            targets=targets,
            tier_order=tier_order,
            metrics_port=int(raw.get("metricsPort", 9100)),
            ready_timeout_s=float(raw.get("readyTimeoutS", READY_TIMEOUT_S)),
            cooldown_s=float(defaults.get("cooldownS", COOLDOWN_S)),
            move_timeout_s=float(defaults.get("moveTimeoutS", MOVE_TIMEOUT_S)),
            prometheus_url=str(prometheus.get("url", "")),
            prometheus_server_label=str(prometheus.get("serverLabel", "server")),
            placement_auth=_placement_auth(raw.get("placementAuth", "kubernetes")),
            namespaces=_namespaces(raw.get("namespaces")),
        )


def _namespaces(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"namespaces must be a list of namespace names, got {value!r}")
    return tuple(sorted(set(value)))


def _placement_auth(value: Any) -> str:
    if value not in ("kubernetes", "none"):
        raise ValueError(f"placementAuth must be kubernetes or none, got {value!r}")
    return str(value)


@dataclass
class _Starting:
    """A server being started; joiners wait on ``done`` instead of starting another."""

    state: ServerState
    done: threading.Event = field(default_factory=threading.Event)
    error: str = ""
    started_name: str = ""  # the real server's name once the target created it
    unschedulable: bool = False  # no node could take it: the waiters try the next target


class Unschedulable(RuntimeError):
    """No node can take a new server's pod."""


class PlacementRefused(RuntimeError):
    """``retry``: the refusal is for lack of room now, so the placement front asks again
    later; a server that failed to start is not retried (it could start one per try)."""

    def __init__(self, message: str, *, retry: bool = False) -> None:
        super().__init__(message)
        self.retry = retry


@dataclass
class _MoveInFlight:
    plan: moves.Move
    started: float  # monotonic
    location: str = ""  # where the robot was sent, once marked
    marked_at: float | None = None


class Orchestrator:
    """Placement state and decisions; targets do the work (see kube.py, dockerhost.py)."""

    def __init__(self, config: OrchestratorConfig, targets: dict[str, Any], resolve, source=None) -> None:
        self.config = config
        self.source = source  # promsource.PrometheusSource for query triggers, or None
        self.targets = targets  # name -> KubernetesTarget | DockerTarget
        self.resolve = resolve  # (workload_id, stage) -> kube.ServerRequest
        self.lock = threading.Lock()
        self.servers: dict[str, ServerState] = {}
        self.target_gpus: dict[str, list[dict[str, Any]]] = {}
        self.unreachable: set[str] = set()
        self.starting: dict[str, _Starting] = {}
        self.reservations: list[Reservation] = []
        self.requests: dict[str, tuple[float, Any]] = {}  # "workload|stage" -> (resolved at, request)
        self.idle_since: dict[str, float] = {}  # server -> when it was first seen with no sessions
        self.retired: dict[str, float] = {}  # server -> when it was retired
        self.tracker = moves.TriggerTracker()
        self.images: dict[str, str] = {}  # server key -> image, from placements
        self.key_requests: dict[str, Any] = {}  # server key -> a request that starts such a server
        self.recovery_tried: set[tuple[str, str]] = set()  # (workload, stage) read for a lost template
        self.move: _MoveInFlight | None = None
        self.next_move_at = 0.0  # monotonic; a move changes the load the next one is judged on
        self.queried: dict[str, dict[str, float]] = {}  # query trigger -> server -> value
        self.query_failed: set[str] = set()
        self.counters = exposition.Counters()

    # --- state -------------------------------------------------------------------------

    def refresh(self) -> None:
        """Re-read every target's servers and load; a target that fails keeps its last view."""
        for name, target in self.targets.items():
            try:
                found = target.refresh()
            except Exception as error:
                with self.lock:
                    if name not in self.unreachable:
                        logger.warning("target %s unavailable: %s", name, error)
                    self.unreachable.add(name)
                continue
            with self.lock:
                self.unreachable.discard(name)
                self.target_gpus[name] = list(getattr(target, "gpus", []) or [])
                for server_name in [key for key, server in self.servers.items() if server.target == name]:
                    if server_name not in self.starting:
                        del self.servers[server_name]
                # a server still being started is tracked by its placeholder until ready
                in_start = {starting.started_name for starting in self.starting.values()}
                for server in found:
                    if server.name not in in_start and server.name not in self.retired:
                        self.servers[server.name] = server
                self._apply_queried()
                now = time.time()
                self.reservations = [
                    reservation
                    for reservation in self.reservations
                    if now - reservation.at < RESERVATION_TTL_S and reservation.server in self.servers
                ]
        self._recover_templates()

    def _recover_templates(self) -> None:
        """Rebuild the start template of keys whose servers outlived the orchestrator.

        Templates come from placements, so after a restart a key whose robots were
        placed earlier has none, and a move that needs a new server for it cannot
        start one. A Kubernetes server names the workload and stage it was built from;
        each is resolved once, as a placement would.
        """
        with self.lock:
            wanted = {
                (server.workload, server.stage)
                for server in self.servers.values()
                if server.workload and server.stage and server.key not in self.key_requests
            } - self.recovery_tried
            self.recovery_tried |= wanted
        for workload, stage in sorted(wanted):
            try:
                request = self._request(workload, stage)  # records the template, as placements do
            except Exception as error:
                # gone or changed: the key gets a template with its next placement
                logger.info("no start template from %s (%s): %s", workload, stage, error)
                continue
            logger.info("recovered the start template for %s from %s", request.key, workload)

    def query_triggers(self) -> None:
        """Evaluate each query trigger in Prometheus, then hand every server its values.

        A failed query leaves its trigger without values (no moves either way on
        it) until the next poll succeeds.
        """
        if self.source is None:
            return
        queries = {t.metric: t.query for target in self.config.targets for t in target.triggers if t.query}
        results: dict[str, dict[str, float]] = {}
        for name, expression in queries.items():
            try:
                results[name] = self.source.query(expression)
            except promsource.QueryError as error:
                if name not in self.query_failed:
                    logger.warning("trigger %s: %s", name, error)
                self.query_failed.add(name)
                results[name] = {}
                continue
            if name in self.query_failed:
                logger.info("trigger %s: Prometheus answers again", name)
                self.query_failed.discard(name)
        with self.lock:
            self.queried = results
            self._apply_queried()

    def _apply_queried(self) -> None:
        """Under the lock: the last query results onto the current server states."""
        for server in self.servers.values():
            server.queried = {
                name: values[server.name] for name, values in self.queried.items() if server.name in values
            }

    def poll_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            for step in (self.refresh, self.query_triggers, self.retire_idle, self.rebalance):
                try:
                    step()
                except Exception:
                    # one bad poll must not end polling: idle servers would never be retired
                    logger.exception("poll step %s failed; continuing", step.__name__)
            stop.wait(POLL_INTERVAL_S)

    def _idle(self, server: ServerState, reserved: set[str]) -> bool:
        """No sessions by a fresh sample and none on the way; missing metrics never count as idle."""
        return (
            server.ready
            and not server.starting
            and server.name not in self.starting
            and server.metrics_at > 0
            and server.sessions == 0
            and server.name not in reserved
        )

    def retire_idle(self, now: float | None = None) -> list[str]:
        """Stop servers idle for their target's grace, and remove exited ones; returns their names.

        A server leaves the placement view in the same locked step that finds it
        idle, so no placement can choose it while it is being stopped.
        """
        now = time.monotonic() if now is None else now
        by_name = {target.name: target for target in self.config.targets}
        retiring: list[tuple[ServerState, str]] = []
        with self.lock:
            reserved = {reservation.server for reservation in self.reservations}
            for name, server in list(self.servers.items()):
                target = by_name.get(server.target)
                if server.exited and name not in self.starting:
                    retiring.append((server, "exited"))
                elif server.unschedulable and name not in self.starting:
                    # left from a start this orchestrator no longer waits on (it restarted, say)
                    retiring.append((server, f"no node can take it: {server.unschedulable}"))
                elif target is not None and self._idle(server, reserved):
                    since = self.idle_since.setdefault(name, now)
                    if now - since >= target.idle_grace_s:
                        retiring.append((server, f"no sessions for {now - since:.0f} s"))
                else:
                    self.idle_since.pop(name, None)
            for server, reason in retiring:
                kind = "exited" if reason == "exited" else "unschedulable" if server.unschedulable else "idle"
                self.counters.inc("xavier_retirements_total", target=server.target, reason=kind)
                self.servers.pop(server.name, None)
                self.idle_since.pop(server.name, None)
                self.retired[server.name] = now
            self.idle_since = {name: at for name, at in self.idle_since.items() if name in self.servers}
            self.retired = {name: at for name, at in self.retired.items() if now - at < RETIRED_HIDE_S}
        for server, reason in retiring:
            logger.info("retiring server %s on %s: %s", server.name, server.target, reason)
            try:
                self.targets[server.target].stop(server)
            except Exception as error:
                # it shows up again once hidden no longer, and is retired again if still idle
                logger.warning("stopping %s on %s failed: %s", server.name, server.target, error)
        return [server.name for server, _ in retiring]

    def metrics_text(self) -> str:
        with self.lock:
            servers = list(self.servers.values())
            by_name = {target.name: target for target in self.config.targets}
            families = exposition.fleet(
                servers,
                self.config.targets,
                self.target_gpus,
                self.unreachable,
                self.tracker.blocked(servers, by_name),
                self.move is not None,
            )
            families += self.counters.families()
        return exposition.render(families)

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        with self.lock:
            return {
                "tierOrder": self.config.tier_order,
                "targets": [
                    {
                        "name": target.name,
                        "tier": target.tier,
                        "kind": target.kind,
                        "maxServers": target.max_servers,
                        "maxSessions": target.max_sessions,
                        "reachable": target.name not in self.unreachable,
                        "gpus": self.target_gpus.get(target.name, []),
                    }
                    for target in self.config.targets
                ],
                "servers": [
                    {**server.as_dict(), "idleS": round(now - self.idle_since[server.name], 1)}
                    if server.name in self.idle_since
                    else server.as_dict()
                    for server in sorted(self.servers.values(), key=lambda s: s.name)
                ],
                "reservations": [vars(reservation) for reservation in self.reservations],
                "move": None
                if self.move is None
                else {
                    "connection": self.move.plan.connection,
                    "sessions": self.move.plan.sessions,
                    "from": self.move.plan.source.name,
                    "to": self.move.location or "(starting a server)",
                    "reason": self.move.plan.reason,
                    "s": round(now - self.move.started, 1),
                },
            }

    # --- placement ---------------------------------------------------------------------

    def _request(self, workload: str, stage: str):
        namespaces = self.config.namespaces
        if namespaces and workload.split("/", 1)[0] not in namespaces:
            # it has no access there; refuse before reading the API server
            raise auth.Forbidden(f"{workload}: namespace not served (orchestrator.namespaces)")
        cache_key = f"{workload}|{stage}"
        with self.lock:
            cached = self.requests.get(cache_key)
        if cached is not None and time.monotonic() - cached[0] < REQUEST_CACHE_S:
            return cached[1]
        request = self.resolve(workload, stage)  # reads the API server: not under the lock
        with self.lock:  # rebalance reads these on the poll thread
            self.requests[cache_key] = (time.monotonic(), request)
            self.images[request.key] = request.image
            self.key_requests[request.key] = request
        return request

    def place(self, workload: str, stage: str, client: str, session: bool, prefer: str = "") -> str:
        """Location for one call from ``client``; sessions take a slot, other calls do not.

        A call without a session goes to ``prefer`` (the server the client's last
        session went to) while that server lives, else to the workload's own or any
        ready server.
        """
        request = self._request(workload, stage)
        if not session:
            with self.lock:
                ready = [s for s in self.servers.values() if s.key == request.key and s.ready]
                mine = {r.server for r in self.reservations if r.workload == workload}
                ready.sort(key=lambda s: (s.location != prefer, s.name not in mine, s.name))
                if ready:
                    return ready[0].location
        skip: set[str] = set()  # targets that could not schedule a server for this call
        while True:
            starting, target, decision = self._choose_and_start(request, workload, client, session, skip)
            if isinstance(starting, str):
                return self._placed(starting, target, decision, session)
            # wait outside the lock: a start takes minutes and others must keep placing
            if starting.done.wait(self.config.ready_timeout_s) and not starting.error:
                return self._placed(starting.state.location, target, decision, session)
            if starting.unschedulable:
                logger.info("%s (%s): %s; trying the next target", workload, client, starting.error)
                skip.add(starting.state.target)
                continue
            if starting.error:
                raise PlacementRefused(f"server for {workload} did not start: {starting.error}")
            raise PlacementRefused(f"server {starting.state.name} not ready in {self.config.ready_timeout_s:.0f} s")

    def _placed(self, location: str, target: TargetConfig, decision: str, session: bool) -> str:
        """Count a session once it has somewhere to go: a start that failed placed nothing."""
        if session:
            with self.lock:
                self.counters.inc("xavier_placements_total", target=target.name, tier=target.tier, decision=decision)
        return location

    def _choose_and_start(self, request, workload: str, client: str, session: bool, skip: set[str]):
        """(a ready server's location, or the start to wait for, the target, "join" or "new")."""
        with self.lock:
            targets = [t for t in self.config.targets if t.name not in self.unreachable]
            by_name = {target.name: target for target in self.config.targets}
            try:
                decision: Decision = choose(
                    request.key,
                    request.image,
                    list(self.servers.values()),
                    targets,
                    self.config.tier_order,
                    self.reservations,
                    time.time(),
                    self.target_gpus,
                    blocked=self.tracker.blocked(list(self.servers.values()), by_name),
                    skip=skip,
                )
            except NoCapacity as error:
                if session:
                    self.counters.inc("xavier_placement_refusals_total")
                raise PlacementRefused(f"no room for {workload}: {error}", retry=True) from error
            if decision.server is not None:
                server = decision.server
                if session:
                    self.reservations.append(Reservation(server.name, client, workload, time.time()))
                target = by_name[server.target]
                starting = self.starting.get(server.name)
                if starting is None:
                    logger.info("%s (%s) joins %s on %s", workload, client, server.name, server.target)
                    return server.location, target, "join"
                logger.info("%s (%s) joins %s on %s, still starting", workload, client, server.name, server.target)
                return starting, target, "join"
            return self._begin_start(decision.target, request, workload, client, session), decision.target, "new"

    def _begin_start(self, target_config: TargetConfig, request, workload: str, client: str, session: bool):
        """Under the lock: add a placeholder server and start it on a thread."""
        placeholder = ServerState(
            name=f"starting-{target_config.name}-{time.monotonic_ns()}",
            target=target_config.name,
            key=request.key,
            namespace=request.namespace,
            starting=True,
        )
        starting = _Starting(placeholder)
        self.servers[placeholder.name] = placeholder
        self.starting[placeholder.name] = starting
        if session:
            self.reservations.append(Reservation(placeholder.name, client, workload, time.time()))
        logger.info("%s (%s) needs a new server on %s", workload, client, target_config.name)
        threading.Thread(
            target=self._run_start, args=(starting, self.targets[target_config.name], request), daemon=True
        ).start()
        return starting

    def _run_start(self, starting: _Starting, target, request) -> None:
        placeholder = starting.state.name
        try:
            started: ServerState = target.start(request)
            with self.lock:
                starting.started_name = started.name
            deadline = time.monotonic() + self.config.ready_timeout_s
            while not started.ready:
                if started.unschedulable:
                    raise Unschedulable(f"no node can take {started.name}: {started.unschedulable}")
                if time.monotonic() > deadline:
                    raise TimeoutError(f"{started.name} not ready in {self.config.ready_timeout_s:.0f} s")
                time.sleep(READY_POLL_S)
                fresh = {server.name: server for server in target.refresh()}
                if started.name in fresh:
                    started = fresh[started.name]
            with self.lock:
                # the real server replaces the placeholder, reservations move with it
                self.servers.pop(placeholder, None)
                self.servers[started.name] = started
                for reservation in self.reservations:
                    if reservation.server == placeholder:
                        reservation.server = started.name
                starting.state = started
                self.starting.pop(placeholder, None)
                self.starting[started.name] = starting
            logger.info("server %s ready at %s", started.name, started.location)
            with self.lock:
                self.counters.inc("xavier_server_starts_total", target=target.name, result="ready")
        except Exception as error:
            starting.error = str(error)
            starting.unschedulable = isinstance(error, Unschedulable)
            if starting.unschedulable:
                logger.warning("%s; deleting it", error)
            else:
                logger.error("starting a server on %s failed: %s", target.name, error)
            if starting.started_name:
                # a server that never became ready is never idle either: without this it
                # would hold a slot of maxServers, and maybe a GPU, for good
                self._stop_failed(target, starting)
            with self.lock:
                result = "unschedulable" if starting.unschedulable else "failed"
                self.counters.inc("xavier_server_starts_total", target=target.name, result=result)
                self.servers.pop(placeholder, None)
                self.reservations = [r for r in self.reservations if r.server != placeholder]
        finally:
            starting.done.set()
            with self.lock:
                self.starting.pop(starting.state.name, None)
                self.starting.pop(placeholder, None)

    def _stop_failed(self, target, starting: _Starting) -> None:
        """Delete a server that did not start, hidden while it goes, so it holds no slot of maxServers."""
        server = starting.state
        with self.lock:
            name = starting.started_name or server.name
            self.retired[name] = time.monotonic()
            self.servers.pop(name, None)
        try:
            target.stop(ServerState(name, server.target, server.key, namespace=server.namespace))
        except Exception as error:
            # hidden as retired meanwhile; deleting is retried when it shows up again
            logger.warning("deleting %s on %s failed: %s", name, target.name, error)

    # --- moves -------------------------------------------------------------------------

    def rebalance(self, now: float | None = None) -> moves.Move | None:
        """Track triggers, finish the move in flight, and start at most one new move."""
        now = time.monotonic() if now is None else now
        by_name = {target.name: target for target in self.config.targets}
        with self.lock:
            fresh = [
                server
                for server in self.servers.values()
                if server.metrics_at and time.time() - server.metrics_at < 4 * POLL_INTERVAL_S
            ]
            self.tracker.update(fresh, by_name, now)
            if self.move is not None:
                self._check_move(now)
                return None
            if now < self.next_move_at:
                return None
            reachable = [t for t in self.config.targets if t.name not in self.unreachable]
            plan = moves.plan_move(
                [s for s in fresh if s.target in {t.name for t in reachable}],
                reachable,
                self.config.tier_order,
                self.reservations,
                self.tracker,
                now,
                time.time(),
                self.config.cooldown_s,
                {key: image for key, image in self.images.items() if key in self.key_requests},
                self.target_gpus,
            )
            if plan is None:
                return None
            self.move = _MoveInFlight(plan, now)
            for _ in range(plan.sessions if plan.destination is not None else 0):
                self.reservations.append(Reservation(plan.destination.name, f"move:{plan.connection}", "", time.time()))
        logger.info(
            "moving %s (%d session(s)) off %s on %s to %s: %s",
            plan.connection,
            plan.sessions,
            plan.source.name,
            plan.source.target,
            plan.destination.name if plan.destination is not None else f"a new server on {plan.target.name}",
            plan.reason,
        )
        threading.Thread(target=self._run_move, args=(self.move,), daemon=True).start()
        return plan

    def _check_move(self, now: float) -> None:
        """Under the lock: is the robot off its old server, or has its move run out of time?"""
        flight = self.move
        assert flight is not None
        source = self.servers.get(flight.plan.source.name)
        still_there = source is not None and any(
            c.get("connection") == flight.plan.connection and c.get("sessions", 0) > 0 for c in source.connections
        )
        done = flight.marked_at is not None and not still_there
        timed_out = now - (flight.marked_at or flight.started) > self.config.move_timeout_s + (
            0 if flight.marked_at is not None else self.config.ready_timeout_s
        )
        if not (done or timed_out):
            return
        self.counters.inc("xavier_moves_total", result="moved" if done else "timed_out")
        if done:
            logger.info("moved %s off %s to %s", flight.plan.connection, flight.plan.source.name, flight.location)
        else:
            logger.warning(
                "move of %s off %s did not happen in time; it stays", flight.plan.connection, flight.plan.source.name
            )
        self.move = None
        windows = [t.window_s for target in self.config.targets for t in target.triggers]
        self.next_move_at = now + max(windows, default=TRIGGER_WINDOW_S)

    def _run_move(self, flight: _MoveInFlight) -> None:
        plan = flight.plan
        try:
            if plan.destination is not None:
                location = plan.destination.location
            else:
                with self.lock:
                    # the model's last placement is the template; the server records that
                    # workload, and the log names the move, not it
                    request = copy.copy(self.key_requests[plan.source.key])
                    request.purpose = f"for a move of {plan.connection} (built from {request.workload_id})"
                    # the plan saw only servers with fresh metrics; count starting ones too
                    count = sum(1 for server in self.servers.values() if server.target == plan.target.name)
                    if count >= plan.target.max_servers:
                        raise RuntimeError(f"{plan.target.name} has {count}/{plan.target.max_servers} servers")
                    starting = self._begin_start(plan.target, request, f"move:{plan.connection}", plan.connection, True)
                if not starting.done.wait(self.config.ready_timeout_s) or starting.error:
                    raise RuntimeError(f"destination server did not start: {starting.error or 'timeout'}")
                location = starting.state.location
            self.targets[plan.source.target].mark_move(plan.source, plan.connection, location)
            with self.lock:
                flight.location, flight.marked_at = location, time.monotonic()
            logger.info("marked %s on %s to move to %s", plan.connection, plan.source.name, location)
        except Exception as error:
            logger.error("moving %s off %s failed: %s", plan.connection, plan.source.name, error)
            with self.lock:
                self.counters.inc("xavier_moves_total", result="failed")
                if self.move is flight:
                    self.move = None
                    self.next_move_at = time.monotonic() + self.config.cooldown_s / 5


def front_deployment_name(workload_id: str, stage: str) -> str:
    """The Deployment of a workload's placement front for ``stage`` (the stage's server name)."""
    import mutate

    return mutate._deployment_name({"name": workload_id.rsplit("/", 1)[-1]}, stage)


def make_handler(orchestrator: Orchestrator, authenticator=None) -> type[BaseHTTPRequestHandler]:
    """``authenticator``: an ``auth.TokenReviewAuth`` that POST /place callers must pass, or
    None to accept any caller (``placementAuth: none``)."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "xavier-orchestrator/1.0"

        def _local(self) -> bool:
            return self.client_address[0] in ("127.0.0.1", "::1")

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, sort_keys=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/healthz":
                self._send(200, {"ok": True})
            elif self.path == "/status":
                # every server's address and load: from inside the pod (kubectl exec) only
                if authenticator is not None and not self._local():
                    self._send(403, {"error": "status is served to local callers only"})
                    return
                self._send(200, orchestrator.status())
            elif self.path == "/metrics":
                body = orchestrator.metrics_text().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/place":
                self._send(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= MAX_PLACE_BODY:
                    raise ValueError("body too large")
                request = json.loads(self.rfile.read(length) or b"{}")
                if authenticator is not None:
                    caller = authenticator.caller(auth.bearer_token(self.headers.get("Authorization", "")))
                    workload_id = str(request["workload"])
                    auth.authorize(caller, workload_id, front_deployment_name(workload_id, str(request["stage"])))
                location = orchestrator.place(
                    str(request["workload"]),
                    str(request["stage"]),
                    str(request.get("client", "")),
                    bool(request.get("session", True)),
                    str(request.get("prefer", "")),
                )
            except auth.Unauthorized as error:
                logger.warning("placement refused: %s", error)
                self._send(401, {"error": f"unauthorized: {error}"})
                return
            except auth.Forbidden as error:
                logger.warning("placement refused: %s", error)
                self._send(403, {"error": f"forbidden: {error}"})
                return
            except PlacementRefused as error:
                logger.warning("%s", error)
                self._send(503, {"error": str(error), "retry": error.retry})
                return
            except (KeyError, ValueError, TypeError) as error:
                self._send(400, {"error": f"bad placement request: {error}"})
                return
            except Exception as error:
                logger.exception("placement failed")
                self._send(500, {"error": str(error)})
                return
            self._send(200, {"location": location})

        def log_message(self, format: str, *args: Any) -> None:
            return

    return Handler


def build(config: OrchestratorConfig) -> Orchestrator:
    """Wire real targets: the Kubernetes API in cluster, Zenoh for Docker agents."""
    import kube
    import mutate
    from kubernetes import config as kube_config

    kube_config.load_incluster_config() if os.environ.get("KUBERNETES_SERVICE_HOST") else kube_config.load_kube_config()
    apis = kube.Apis()
    namespace = mutate.controller_namespace()
    targets: dict[str, Any] = {}
    session = None
    for target in config.targets:
        if target.kind == "kubernetes":
            targets[target.name] = kube.KubernetesTarget(
                target,
                apis,
                orchestrator_namespace=namespace,
                metrics_port=config.metrics_port,
                namespaces=config.namespaces,
            )
        else:
            import dockerhost
            import zenohlink

            session = session or zenohlink.open_session()
            targets[target.name] = dockerhost.DockerTarget(target, session)
    source = None
    if config.prometheus_url:
        source = promsource.PrometheusSource(config.prometheus_url, config.prometheus_server_label)
    return Orchestrator(
        config, targets, lambda workload, stage: kube.resolve_workload(apis, workload, stage), source=source
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Xavier inference placement orchestrator")
    parser.add_argument("--config", required=True)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    logging.basicConfig(
        level=os.environ.get("XAVIER_ORCHESTRATOR_LOGLEVEL", "INFO").upper(),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    with open(args.config, encoding="utf-8") as file:
        config = OrchestratorConfig.from_dict(yaml.safe_load(file) or {})
    orchestrator = build(config)
    authenticator = None
    if config.placement_auth == "kubernetes":
        from kubernetes import client

        authenticator = auth.TokenReviewAuth(client.AuthenticationV1Api())
    else:
        logger.warning("placementAuth: none -- any pod that reaches this service can start servers")
    stop = threading.Event()
    orchestrator.refresh()
    threading.Thread(target=orchestrator.poll_forever, args=(stop,), daemon=True).start()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(orchestrator, authenticator))
    server.daemon_threads = True
    logger.info(
        "orchestrator on %s:%d, targets %s",
        args.host,
        args.port,
        ", ".join(f"{t.name} ({t.tier}, {t.kind})" for t in config.targets),
    )
    try:
        server.serve_forever()
    finally:
        stop.set()


if __name__ == "__main__":
    main()
