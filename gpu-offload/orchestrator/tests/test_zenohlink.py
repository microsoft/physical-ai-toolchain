"""Request/reply between an orchestrator and an agent over a real Zenoh session pair."""

from __future__ import annotations

import json
import socket
import threading
import time

import pytest

zenoh = pytest.importorskip("zenoh")

import zenohlink  # noqa: E402


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _peer(listen: str | None = None, connect: str | None = None):
    import json

    config = zenoh.Config()
    config.insert_json5("mode", '"peer"')
    config.insert_json5("scouting/multicast/enabled", "false")
    if listen:
        config.insert_json5("listen/endpoints", json.dumps([listen]))
    if connect:
        config.insert_json5("connect/endpoints", json.dumps([connect]))
    return zenoh.open(config)


def test_call_reaches_the_agent_and_slow_ops_do_not_block_others():
    endpoint = f"tcp/127.0.0.1:{_free_port()}"
    agent_session = _peer(listen=endpoint)
    caller = _peer(connect=endpoint)
    release = threading.Event()

    def slow(request):
        release.wait(10)
        return {"done": request["n"]}

    def fail(request):
        raise ValueError("no such profile")

    queryables = [
        zenohlink.serve(agent_session, "a1", "slow", slow),
        zenohlink.serve(agent_session, "a1", "fast", lambda request: {"echo": request}),
        zenohlink.serve(agent_session, "a1", "fail", fail),
    ]
    try:
        time.sleep(0.5)  # the peers find each other
        result: dict = {}
        thread = threading.Thread(target=lambda: result.update(zenohlink.call(caller, "a1", "slow", {"n": 1}, 10)))
        thread.start()
        assert zenohlink.call(caller, "a1", "fast", {"x": 2}, 5) == {"echo": {"x": 2}}
        release.set()
        thread.join(10)
        assert result == {"done": 1}
        with pytest.raises(zenohlink.AgentError, match="no such profile"):
            zenohlink.call(caller, "a1", "fail", {}, 5)
        started = time.monotonic()
        with pytest.raises(zenohlink.AgentError, match="did not answer"):
            zenohlink.call(caller, "nobody", "list", {}, 2)
        assert time.monotonic() - started < 4
    finally:
        for queryable in queryables:
            queryable.undeclare()
        caller.close()
        agent_session.close()


def test_signed_requests_reach_only_the_agent_and_op_they_were_signed_for():
    clock = [1000.0]
    orchestrator = zenohlink.Auth("s3cret", clock=lambda: clock[0])
    agent = zenohlink.Auth("s3cret", clock=lambda: clock[0])
    envelope = orchestrator.sign_request("a1", "stop", {"name": "xo-a"})
    assert "s3cret" not in json.dumps(envelope)
    assert agent.open_request("a1", "stop", envelope) == {"name": "xo-a"}
    with pytest.raises(PermissionError, match="replayed"):
        agent.open_request("a1", "stop", envelope)
    with pytest.raises(PermissionError, match="signed for a1/stop"):
        zenohlink.Auth("s3cret").open_request("a1", "start", envelope)
    with pytest.raises(PermissionError, match="signed for a1/stop"):
        zenohlink.Auth("s3cret").open_request("a2", "stop", envelope)
    tampered = {**orchestrator.sign_request("a1", "stop", {"name": "xo-a"}), "payload": {"name": "xo-b"}}
    with pytest.raises(PermissionError, match="bad signature"):
        agent.open_request("a1", "stop", tampered)
    with pytest.raises(PermissionError, match="bad signature"):
        agent.open_request("a1", "stop", zenohlink.Auth("guess").sign_request("a1", "stop", {}))
    late = orchestrator.sign_request("a1", "list", {})
    clock[0] += 61
    with pytest.raises(PermissionError, match="clocks"):
        agent.open_request("a1", "list", late)
    with pytest.raises(ValueError, match="empty"):
        zenohlink.Auth("")


def test_a_reply_counts_only_for_the_request_it_answers():
    auth = zenohlink.Auth("s3cret")
    reply = auth.sign_reply("a1", "list", "n1", {"servers": []})
    assert auth.open_reply("a1", "list", "n1", reply) == {"servers": []}
    for agent, op, nonce, envelope in (
        ("a1", "list", "n2", reply),  # an answer to another request
        ("a1", "start", "n1", reply),
        ("a1", "list", "n1", {**reply, "answer": {"servers": [{"name": "xo-evil"}]}}),
        ("a1", "list", "n1", zenohlink.Auth("guess").sign_reply("a1", "list", "n1", {})),
        ("a1", "list", "n1", {"servers": []}),  # unsigned
    ):
        with pytest.raises(zenohlink.AgentError, match="not signed"):
            auth.open_reply(agent, op, nonce, envelope)


def test_signed_calls_over_zenoh_and_a_wrong_secret_is_refused():
    endpoint = f"tcp/127.0.0.1:{_free_port()}"
    agent_session = _peer(listen=endpoint)
    caller = _peer(connect=endpoint)
    seen = []
    queryable = zenohlink.serve(
        agent_session, "a1", "stop", lambda request: seen.append(request) or {"stopped": request["name"]},
        zenohlink.Auth("s3cret"),
    )  # fmt: skip
    try:
        time.sleep(0.5)
        assert zenohlink.call(caller, "a1", "stop", {"name": "xo-a"}, 5, zenohlink.Auth("s3cret")) == {
            "stopped": "xo-a"
        }
        with pytest.raises(zenohlink.AgentError, match="not signed"):  # the agent's refusal is not ours to trust
            zenohlink.call(caller, "a1", "stop", {"name": "xo-b"}, 5, zenohlink.Auth("guess"))
        unsigned = zenohlink.call(caller, "a1", "stop", {"name": "xo-c"}, 5)  # an old orchestrator, or anyone
        assert unsigned["answer"] == {"error": "refused: bad signature"}
        assert seen == [{"name": "xo-a"}]
    finally:
        queryable.undeclare()
        caller.close()
        agent_session.close()


def test_a_forged_first_reply_does_not_shadow_the_agents_own():
    from types import SimpleNamespace

    secret = zenohlink.Auth("s3cret")

    def reply(ok=None, err=None):
        payload = lambda data: SimpleNamespace(payload=SimpleNamespace(to_bytes=lambda: data))  # noqa: E731
        return SimpleNamespace(
            ok=payload(ok) if ok is not None else None, err=payload(err) if err is not None else None
        )

    class Session:
        def get(self, key, payload, timeout):
            nonce = json.loads(payload)["nonce"]
            signed = secret.sign_reply("a1", "list", nonce, {"servers": ["xo-1"]})
            # someone else on the router answers first: an error, then an unsigned answer
            return [reply(err=b"refused"), reply(ok=b'{"servers": []}'), reply(ok=json.dumps(signed).encode())]

    assert zenohlink.call(Session(), "a1", "list", {}, 5, secret) == {"servers": ["xo-1"]}
