"""The Docker target reads the agent's list into server states and passes the idle exit time."""

from __future__ import annotations

from types import SimpleNamespace

import dockerhost
from policy import TargetConfig


def _target(monkeypatch, answers):
    calls = []

    def call(session, agent, op, payload, timeout_s, auth):
        calls.append((op, payload, auth))
        return answers[op]

    monkeypatch.setenv("XAVIER_AGENT_TOKEN", "t0k")
    monkeypatch.setattr(dockerhost.zenohlink, "call", call)
    config = TargetConfig("azure", "overflow", "docker", agent="a", profiles={"img": "p"}, idle_exit_s=600)
    return dockerhost.DockerTarget(config, session=None), calls


def test_list_marks_exited_servers_and_reads_sessions(monkeypatch):
    metrics = {"sessions": 1, "reserved": 1, "gpus": []}
    servers = [
        {"name": "xo-a", "key": "k", "location": "zenoh://xavier/xo-a", "running": True, "metrics": metrics},
        {"name": "xo-b", "key": "k", "location": "zenoh://xavier/xo-b", "running": False, "metrics": None},
        {"name": "xo-c", "key": "k", "location": "zenoh://xavier/xo-c", "running": False, "starting": True},
    ]
    target, _ = _target(monkeypatch, {"list": {"servers": servers, "gpus": []}})
    found = {server.name: server for server in target.refresh()}
    assert found["xo-a"].ready and found["xo-a"].sessions == 2 and not found["xo-a"].exited
    assert found["xo-b"].exited and not found["xo-b"].ready
    assert not found["xo-c"].exited  # still being started


def test_start_asks_for_the_idle_exit(monkeypatch):
    target, calls = _target(monkeypatch, {"start": {"location": "zenoh://xavier/xo-1"}})
    request = SimpleNamespace(image="img", key="abcdef0123", workload_id="ns/Job/r0")
    target.start(request)
    op, payload, auth = calls[0]
    assert op == "start" and payload["idleExitS"] == 600 and payload["profile"] == "p"
    assert "token" not in payload and auth.secret == "t0k"  # signed, never sent


def test_requests_are_not_sent_without_a_token(monkeypatch):
    import pytest

    target, calls = _target(monkeypatch, {"list": {"servers": [], "gpus": []}})
    monkeypatch.delenv("XAVIER_AGENT_TOKEN")
    with pytest.raises(dockerhost.zenohlink.AgentError, match="not set"):
        target.refresh()
    assert calls == []
