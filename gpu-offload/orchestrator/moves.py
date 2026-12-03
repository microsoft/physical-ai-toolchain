"""When to move a running robot, and where: hysteresis over server metrics.

Pure functions over snapshots, like :mod:`policy`. The service updates a
:class:`TriggerTracker` from each poll, asks :func:`plan_move` for at most one
move, and carries it out (see ``service.Orchestrator.rebalance``).

* **Move out** of a server when one of its target's triggers stays at or above
  ``high`` for the trigger's window. The robot goes where a new robot would,
  excluding the hot target.
* **Move back** to an earlier tier only when every trigger of the destination
  server stays at or below ``low`` for its window, and the destination stays
  below ``high`` with the robot added (its value plus one session's share of it
  per moved session).
* A robot is a client connection on a server. Its age there is its cooldown:
  one younger than ``cooldown_s`` (just placed, or just moved) does not move.
* A trigger with no value (no metrics, or no pressure source) neither moves a
  robot nor admits one: the server is neither hot nor cool.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from policy import Decision, NoCapacity, Reservation, ServerState, TargetConfig, choose, used_slots


@dataclass
class _Window:
    above_since: float | None = None
    below_since: float | None = None


@dataclass
class TriggerTracker:
    """How long each server's trigger metrics have been above high or below low."""

    windows: dict[tuple[str, str], _Window] = field(default_factory=dict)

    def update(self, servers: list[ServerState], targets: dict[str, TargetConfig], now: float) -> None:
        seen = set()
        for server in servers:
            target = targets.get(server.target)
            if target is None or not server.ready:
                continue
            for trigger in target.triggers:
                key = (server.name, trigger.metric)
                seen.add(key)
                window = self.windows.setdefault(key, _Window())
                value = trigger.value(server, target)
                if value is None:
                    window.above_since = window.below_since = None
                    continue
                if value < trigger.high:
                    window.above_since = None
                elif window.above_since is None:
                    window.above_since = now
                if value > trigger.low:
                    window.below_since = None
                elif window.below_since is None:
                    window.below_since = now
        self.windows = {key: window for key, window in self.windows.items() if key in seen}

    def hot(self, server: ServerState, target: TargetConfig, now: float) -> str | None:
        """Why the server should shed a robot: a trigger at or above high for its whole window."""
        for trigger in target.triggers:
            window = self.windows.get((server.name, trigger.metric))
            if window and window.above_since is not None and now - window.above_since >= trigger.window_s:
                value = trigger.value(server, target)
                if value is None:
                    continue
                return f"{trigger.metric} {value:.2f} >= {trigger.high:g} for {now - window.above_since:.0f} s"
        return None

    def over_high(self, server: ServerState, target: TargetConfig) -> bool:
        """Takes no new robot now: a trigger at or above high, however briefly."""
        for trigger in target.triggers:
            value = trigger.value(server, target)
            if value is not None and value >= trigger.high:
                return True
        return False

    def cool(self, server: ServerState, target: TargetConfig, now: float) -> bool:
        """Every trigger at or below low for its whole window (true for a target without triggers)."""
        for trigger in target.triggers:
            window = self.windows.get((server.name, trigger.metric))
            if window is None or window.below_since is None or now - window.below_since < trigger.window_s:
                return False
        return True

    def room_after(
        self,
        server: ServerState,
        target: TargetConfig,
        sessions: int,
        source: ServerState | None = None,
        source_target: TargetConfig | None = None,
    ) -> bool:
        """Every trigger stays below high with ``sessions`` more, each costing one current session's share.

        A server with no sessions has no share to go by (on a shared GPU its value is
        someone else's load), so the share is the one each session has on ``source``,
        where the robot runs now; without that value the move is not made.
        """
        for trigger in target.triggers:
            value = trigger.value(server, target)
            if value is None:
                return False
            if server.sessions:
                share = value / server.sessions
            else:
                source_value = None
                if source is not None and source.sessions:
                    source_value = trigger.value(source, source_target or target)
                if source_value is None:
                    return False
                share = source_value / source.sessions
            if value + share * sessions >= trigger.high:
                return False
        return True

    def blocked(self, servers: list[ServerState], targets: dict[str, TargetConfig]) -> set[str]:
        return {
            server.name
            for server in servers
            if server.target in targets and self.over_high(server, targets[server.target])
        }


@dataclass
class Move:
    source: ServerState
    connection: str
    sessions: int
    reason: str
    destination: ServerState | None = None  # an existing server
    target: TargetConfig | None = None  # or a new server on this target


def movable(server: ServerState, cooldown_s: float) -> dict[str, Any] | None:
    """The connection to move off ``server``: holding sessions, settled past the cooldown, youngest first."""
    candidates = [
        connection
        for connection in server.connections
        if connection.get("sessions", 0) > 0
        and connection.get("age_s", 0.0) >= cooldown_s
        and not connection.get("moving")
    ]
    return min(candidates, key=lambda c: (c["sessions"], c["age_s"])) if candidates else None


def plan_move(
    servers: list[ServerState],
    targets: list[TargetConfig],
    tier_order: list[str],
    reservations: list[Reservation],
    tracker: TriggerTracker,
    now: float,
    wall_now: float,
    cooldown_s: float,
    images: dict[str, str],
    target_gpus: dict[str, list[dict[str, Any]]] | None = None,
) -> Move | None:
    """At most one move: out of a hot server first, else back to an earlier tier."""
    by_name = {target.name: target for target in targets}
    rank = {tier: index for index, tier in enumerate(tier_order)}

    def tier_rank(server: ServerState) -> int:
        return rank.get(by_name[server.target].tier, len(rank))

    ready = sorted(
        (s for s in servers if s.ready and not s.starting and s.target in by_name),
        key=lambda s: (tier_rank(s), s.name),
    )
    blocked = tracker.blocked(ready, by_name)

    for source in ready:
        reason = tracker.hot(source, by_name[source.target], now)
        connection = movable(source, cooldown_s) if reason else None
        if connection is None:
            continue
        others = [s for s in servers if s.target != source.target]
        other_targets = [t for t in targets if t.name != source.target]
        try:
            decision: Decision = choose(
                source.key,
                images.get(source.key, ""),
                others,
                other_targets,
                tier_order,
                reservations,
                wall_now,
                target_gpus,
                slots=connection["sessions"],
                blocked=blocked,
                # a new server needs the key's image; without it only existing servers are destinations
                new_servers=source.key in images,
            )
        except NoCapacity:
            continue
        return Move(source, connection["connection"], connection["sessions"], reason, decision.server, decision.target)

    for source in reversed(ready):
        connection = movable(source, cooldown_s)
        if connection is None:
            continue
        sessions = connection["sessions"]
        candidates = []
        for destination in ready:
            target = by_name[destination.target]
            if (
                destination.key != source.key
                or tier_rank(destination) >= tier_rank(source)
                or destination.name in blocked
                or used_slots(destination, reservations, wall_now) + sessions > target.max_sessions
                or not tracker.cool(destination, target, now)
                or not tracker.room_after(destination, target, sessions, source, by_name[source.target])
            ):
                continue
            candidates.append((tier_rank(destination), -destination.sessions, destination.name, destination))
        if candidates:
            destination = min(candidates)[3]
            reason = f"back to tier {by_name[destination.target].tier}: {destination.name} stays low"
            return Move(source, connection["connection"], sessions, reason, destination=destination)
    return None
