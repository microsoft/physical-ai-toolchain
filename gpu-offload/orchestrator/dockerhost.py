"""Docker host targets: servers started and listed by the host's agent over Zenoh.

The agent (``agent.py``) owns the details of running a server on its host; the
orchestrator names only a profile, which the target's config maps from the
stage's server image, and a server name. The agent's servers serve as
``zenoh://<prefix>/<name>``, so clients reach them through the routers too, and
exit on their own after the target's ``idleExitS`` without sessions, so a cloud
server stops even when the orchestrator is gone.
"""

from __future__ import annotations

import logging
import os
import secrets
from typing import Any

import zenohlink
from kube import ServerRequest, apply_metrics, start_purpose
from policy import ServerState, TargetConfig

logger = logging.getLogger(__name__)

TOKEN_ENV = "XAVIER_AGENT_TOKEN"
LIST_TIMEOUT_S = 10.0
START_TIMEOUT_S = 900.0


class DockerTarget:
    def __init__(self, config: TargetConfig, session: Any) -> None:
        self.config = config
        self.session = session
        self.gpus: list[dict[str, Any]] = []
        self.reachable = False
        self.auth: zenohlink.Auth | None = None  # signs every request with the agent token

    @property
    def name(self) -> str:
        return self.config.name

    def _call(self, op: str, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        if self.auth is None:
            token = os.environ.get(TOKEN_ENV, "")
            if not token:
                raise zenohlink.AgentError(f"{TOKEN_ENV} is not set: requests to agent {self.config.agent} are signed")
            self.auth = zenohlink.Auth(token)
        return zenohlink.call(self.session, self.config.agent, op, payload, timeout_s, self.auth)

    def start(self, request: ServerRequest) -> ServerState:
        profile = self.config.profiles.get(request.image)
        if profile is None:
            raise ValueError(f"target {self.name} has no profile for image {request.image}")
        name = f"xo-{request.key[:8]}-{secrets.token_hex(3)}"
        answer = self._call(
            "start",
            {
                "profile": profile,
                "name": name,
                "key": request.key,
                "maxSessions": self.config.max_sessions,
                "idleExitS": int(self.config.idle_exit_s),
            },
            START_TIMEOUT_S,
        )
        logger.info("started server %s on %s %s: %s", name, self.name, start_purpose(request), answer["location"])
        return ServerState(
            name=name, target=self.name, key=request.key, location=answer["location"], ready=True, shared_gpu=True
        )

    def refresh(self) -> list[ServerState]:
        try:
            answer = self._call("list", {}, LIST_TIMEOUT_S)
        except zenohlink.AgentError as error:
            if self.reachable:
                logger.warning("target %s: %s", self.name, error)
            self.reachable = False
            raise
        self.reachable = True
        self.gpus = list(answer.get("gpus", []))
        servers = []
        for item in answer.get("servers", []):
            metrics = item.get("metrics")
            state = ServerState(
                name=item["name"],
                target=self.name,
                key=item.get("key", ""),
                location=item.get("location", ""),
                ready=bool(item.get("running")) and metrics is not None,
                # a server that exited (idle, or crashed) stays listed until it is removed
                exited=not item.get("running") and not item.get("starting"),
                node=self.config.agent,
                shared_gpu=True,  # the host's GPUs, which the agent also reports
            )
            if metrics is not None:
                apply_metrics(state, metrics)
            servers.append(state)
        return servers

    def mark_move(self, server: ServerState, connection: str, location: str) -> None:
        """The agent marks the move on its host; the server's admin port is not reachable from here."""
        self._call("move", {"name": server.name, "connection": connection, "location": location}, LIST_TIMEOUT_S)

    def stop(self, server: ServerState) -> None:
        self._call("stop", {"name": server.name}, LIST_TIMEOUT_S)
