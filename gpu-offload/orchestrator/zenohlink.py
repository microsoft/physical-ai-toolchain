"""Request/reply over Zenoh between the orchestrator and Docker host agents.

An agent serves ``xavier/agent/<host>/<op>`` queryables; the orchestrator asks
them with JSON payloads. Both sides connect out to a Zenoh router, so a Docker
host needs no inbound port. Only the standard library and ``eclipse-zenoh``
are used, so an agent runs from this file and ``agent.py`` alone.

Environment (both sides):

    XAVIER_ZENOH_CONNECT   comma-separated router endpoints, e.g. tls/10.0.0.4:31448
    XAVIER_ZENOH_TLS_DIR   ca.pem, cert.pem, key.pem for tls/ endpoints

With an :class:`Auth`, the shared secret never travels. Each request is signed
(HMAC-SHA256 over the agent, op, time, a fresh nonce, and the payload), and
the agent refuses a bad signature, a time more than ``SIGNATURE_WINDOW_S`` off
its clock, or a nonce it has seen; each reply is signed over the request's
nonce, so the caller refuses a reply that did not come from the agent or
answers another request. The routers in between, which see the payloads in the
clear even on TLS links, can neither act as the orchestrator nor answer as the
agent.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

CONNECT_ENV = "XAVIER_ZENOH_CONNECT"
TLS_DIR_ENV = "XAVIER_ZENOH_TLS_DIR"
KEY_PREFIX = "xavier/agent"
# a query to a key nobody serves ends at once; the agent may be reconnecting to its router
NO_REPLY_RETRY_S = 1.0
SIGNATURE_WINDOW_S = 60.0  # the hosts' clocks must agree this closely (NTP)


class AgentError(RuntimeError):
    """The agent answered with an error, or did not answer."""


def _digest(secret: str, kind: str, fields: dict[str, Any]) -> str:
    message = kind.encode() + b"\n" + json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


class Auth:
    """Signs and checks requests and replies with a secret both sides hold."""

    def __init__(self, secret: str, window_s: float = SIGNATURE_WINDOW_S, clock: Callable[[], float] = time.time):
        if not secret:
            raise ValueError("the shared secret is empty")
        self.secret = secret
        self.window_s = window_s
        self.clock = clock
        self.lock = threading.Lock()
        self.seen: dict[str, float] = {}  # nonce -> time, kept for the window

    def sign_request(self, agent: str, op: str, payload: dict[str, Any]) -> dict[str, Any]:
        fields = {"agent": agent, "op": op, "ts": self.clock(), "nonce": secrets.token_hex(16), "payload": payload}
        return {**fields, "sig": _digest(self.secret, "request", fields)}

    def open_request(self, agent: str, op: str, envelope: dict[str, Any]) -> dict[str, Any]:
        """The payload of a request this secret signed for ``agent``/``op``; raises PermissionError."""
        fields = {key: envelope.get(key) for key in ("agent", "op", "ts", "nonce", "payload")}
        if not hmac.compare_digest(str(envelope.get("sig", "")), _digest(self.secret, "request", fields)):
            raise PermissionError("bad signature")
        if fields["agent"] != agent or fields["op"] != op:
            raise PermissionError(f"signed for {fields['agent']}/{fields['op']}")
        now, ts, nonce = self.clock(), fields["ts"], str(fields["nonce"])
        if not isinstance(ts, (int, float)) or not math.isfinite(ts) or abs(now - ts) > self.window_s:
            raise PermissionError(f"request time off by more than {self.window_s:.0f} s; check both hosts' clocks")
        with self.lock:
            for old in [n for n, at in self.seen.items() if now - at > 2 * self.window_s]:
                del self.seen[old]
            if nonce in self.seen:
                raise PermissionError("replayed request")
            self.seen[nonce] = now
        payload = fields["payload"]
        return payload if isinstance(payload, dict) else {}

    def sign_reply(self, agent: str, op: str, nonce: str, answer: dict[str, Any]) -> dict[str, Any]:
        fields = {"agent": agent, "op": op, "nonce": nonce, "answer": answer}
        return {"nonce": nonce, "answer": answer, "sig": _digest(self.secret, "reply", fields)}

    def open_reply(self, agent: str, op: str, nonce: str, envelope: Any) -> dict[str, Any]:
        """The answer of a reply the agent signed for the request with ``nonce``; raises AgentError."""
        envelope = envelope if isinstance(envelope, dict) else {}
        fields = {"agent": agent, "op": op, "nonce": nonce, "answer": envelope.get("answer")}
        if not hmac.compare_digest(str(envelope.get("sig", "")), _digest(self.secret, "reply", fields)):
            raise AgentError(f"agent {agent} {op}: the reply is not signed for this request")
        answer = fields["answer"]
        return answer if isinstance(answer, dict) else {}


def agent_key(agent: str, op: str) -> str:
    return f"{KEY_PREFIX}/{agent}/{op}"


def open_session(connect: str | None = None, tls_dir: str | None = None) -> Any:
    import zenoh

    connect = connect if connect is not None else os.environ.get(CONNECT_ENV, "")
    tls_dir = tls_dir if tls_dir is not None else os.environ.get(TLS_DIR_ENV, "")
    config = zenoh.Config()
    endpoints = [item.strip() for item in connect.split(",") if item.strip()]
    if endpoints:
        config.insert_json5("mode", '"client"')
        config.insert_json5("connect/endpoints", json.dumps(endpoints))
        config.insert_json5("scouting/multicast/enabled", "false")
    if tls_dir:
        tls = {
            "root_ca_certificate": os.path.join(tls_dir, "ca.pem"),
            "connect_certificate": os.path.join(tls_dir, "cert.pem"),
            "connect_private_key": os.path.join(tls_dir, "key.pem"),
            "enable_mtls": True,
        }
        config.insert_json5("transport/link/tls", json.dumps(tls))
    return zenoh.open(config)


def call(
    session: Any, agent: str, op: str, payload: dict[str, Any], timeout_s: float, auth: Auth | None = None
) -> dict[str, Any]:
    """Ask ``agent`` to run ``op``; returns its JSON answer or raises AgentError."""
    deadline = time.monotonic() + timeout_s
    while True:
        # a fresh nonce per try: a try nobody answered may still have reached the agent
        envelope = auth.sign_request(agent, op, payload) if auth else payload
        body = json.dumps(envelope).encode("utf-8")
        remaining = max(0.1, deadline - time.monotonic())
        rejected = ""  # why the replies so far were not taken
        # Any participant the router admits can answer on the agent's key, and the first
        # reply is not necessarily the agent's: with auth, take the first signed one.
        for reply in session.get(agent_key(agent, op), payload=body, timeout=remaining):
            if reply.ok is None:
                rejected = reply.err.payload.to_bytes().decode(errors="replace")
                if auth:
                    continue  # an error reply carries no signature; the agent's own reply may follow
                raise AgentError(f"agent {agent} {op}: {rejected}")
            try:
                answer = json.loads(reply.ok.payload.to_bytes())
                if auth:
                    answer = auth.open_reply(agent, op, envelope["nonce"], answer)
            except (ValueError, AgentError) as error:
                rejected = str(error)
                logger.warning("agent %s %s: ignoring a reply: %s", agent, op, error)
                continue
            if isinstance(answer, dict) and answer.get("error"):
                raise AgentError(f"agent {agent} {op}: {answer['error']}")
            return answer
        if time.monotonic() + NO_REPLY_RETRY_S >= deadline:
            detail = f" (replies not taken: {rejected})" if rejected else ""
            raise AgentError(f"agent {agent} did not answer {op} within {timeout_s:.0f} s{detail}")
        time.sleep(NO_REPLY_RETRY_S)


def serve(
    session: Any, agent: str, op: str, handler: Callable[[dict[str, Any]], dict[str, Any]], auth: Auth | None = None
) -> Any:
    """Answer ``op`` with ``handler``; each query runs on its own thread, so a slow
    ``start`` never holds up a ``list``. With ``auth``, only requests it signed run."""

    def on_query(query: Any) -> None:
        def run() -> None:
            nonce = ""
            try:
                raw = query.payload.to_bytes() if query.payload is not None else b"{}"
                request = json.loads(raw or b"{}")
                if auth:
                    nonce = str(request.get("nonce", "")) if isinstance(request, dict) else ""
                    request = auth.open_request(agent, op, request if isinstance(request, dict) else {})
                answer = handler(request)
            except PermissionError as error:
                logger.warning("agent %s %s refused: %s", agent, op, error)
                answer = {"error": f"refused: {error}"}
            except Exception as error:  # the orchestrator sees the reason, the agent keeps serving
                logger.warning("agent %s %s failed: %s", agent, op, error)
                answer = {"error": str(error)}
            if auth:
                answer = auth.sign_reply(agent, op, nonce, answer)
            try:
                query.reply(query.key_expr, json.dumps(answer).encode("utf-8"))
            except Exception as error:
                logger.error("agent %s %s: could not reply: %r", agent, op, error)
            finally:
                # the reply is delivered once the query is finalized; anything still holding
                # it (a logged exception's traceback) would otherwise delay that to the timeout
                query.drop()

        threading.Thread(target=run, name=f"agent-{op}", daemon=True).start()

    return session.declare_queryable(agent_key(agent, op), on_query)
