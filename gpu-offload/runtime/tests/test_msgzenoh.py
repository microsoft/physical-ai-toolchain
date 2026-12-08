"""The Zenoh transport: connections over publish/subscribe between two Zenoh sessions."""

from __future__ import annotations

import json
import socket
import threading
import time

import pytest

zenoh = pytest.importorskip("zenoh")

from remoter import msgsock, msgzenoh, zenohauth  # noqa: E402 - after the optional-dependency skip
from remoter.batching import cascade  # noqa: E402
from tests.tls_fixtures import make_ca, write_identity  # noqa: E402


@pytest.fixture(autouse=True)
def _plaintext_unless_a_test_says_otherwise(monkeypatch):
    # the transport tests below run without keys; the security tests remove this
    monkeypatch.setattr(msgsock, "msgkey", None)
    monkeypatch.setattr(msgzenoh, "identity", None)
    monkeypatch.setenv(msgzenoh.ALLOW_PLAINTEXT_ENV, "1")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _peer(listen: str | None = None, connect: str | None = None):
    config = zenoh.Config()
    config.insert_json5("mode", '"peer"')
    config.insert_json5("scouting/multicast/enabled", "false")
    if listen:
        config.insert_json5("listen/endpoints", json.dumps([listen]))
    if connect:
        config.insert_json5("connect/endpoints", json.dumps([connect]))
    return zenoh.open(config)


@pytest.fixture
def sessions():
    endpoint = f"tcp/127.0.0.1:{_free_port()}"
    server_session = _peer(listen=endpoint)
    client_session = _peer(connect=endpoint)
    time.sleep(0.3)  # let the two peers finish their handshake
    yield server_session, client_session
    client_session.close()
    server_session.close()


def _echo_server(session, name: str, closed: list[str]) -> msgzenoh.MessageServerZenoh:
    def handle(data: bytes, msgr, ep: str) -> None:
        msgr.senddata(len(data).to_bytes(8, "big") + data[:16])

    server = msgzenoh.MessageServerZenoh(name, None, handle, lambda msgr, ep: closed.append(ep), session=session)
    server.start()
    return server


def test_round_trip_large_frames_and_close(sessions):
    server_session, client_session = sessions
    closed: list[str] = []
    server = _echo_server(server_session, "xavier/test-echo", closed)
    replies: list[bytes] = []
    arrived = threading.Event()

    def handle(data: bytes, msgr, ep: str) -> None:
        replies.append(data)
        arrived.set()

    client = msgzenoh.MessengerZenoh(
        "zenoh://xavier/test-echo", None, handle, lambda msgr, ep: closed.append("client"), session=client_session
    )
    assert client.ep == "zenoh://xavier/test-echo"
    for payload in (b"hello", bytes(range(256)) * 8_000):  # a camera frame's worth: 2 MB
        arrived.clear()
        assert client.senddata(payload)
        assert arrived.wait(10)
        assert int.from_bytes(replies[-1][:8], "big") == len(payload)
        assert replies[-1][8:] == payload[:16]
    client.close()
    deadline = time.monotonic() + 5
    while len(closed) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert "client" in closed
    assert any(ep.startswith("zenoh://xavier/test-echo/") for ep in closed), closed
    server.shutdown()


def test_server_vanishing_closes_the_client(sessions):
    server_session, client_session = sessions
    closed: list[str] = []
    _echo_server(server_session, "xavier/test-vanish", [])
    msgzenoh.MessengerZenoh(
        "zenoh://xavier/test-vanish", None, None, lambda msgr, ep: closed.append(ep), session=client_session
    )
    server_session.close()  # the server process dies: its liveliness tokens go with it
    deadline = time.monotonic() + 10
    while not closed and time.monotonic() < deadline:
        time.sleep(0.05)
    assert closed == ["zenoh://xavier/test-vanish"]


def test_connect_without_a_server_is_refused(sessions, monkeypatch):
    _, client_session = sessions
    monkeypatch.setenv(msgzenoh.CONNECT_TIMEOUT_ENV, "1")
    started = time.monotonic()
    with pytest.raises(ConnectionRefusedError):
        msgzenoh.MessengerZenoh("zenoh://xavier/nobody", session=client_session)
    assert time.monotonic() - started < 5


def test_ping_and_isself(sessions):
    server_session, client_session = sessions
    server = _echo_server(server_session, "xavier/test-ping", [])
    msgzenoh.set_session(client_session)
    try:
        # a readiness probe: the client may not have learned of the server's queryable yet
        deadline = time.monotonic() + 10
        answered = msgzenoh.ping("xavier/test-ping", timeout=1)
        while not answered and time.monotonic() < deadline:
            time.sleep(0.1)
            answered = msgzenoh.ping("xavier/test-ping", timeout=1)
        assert answered
    finally:
        msgzenoh.set_session(None)
    assert server.isself("zenoh://xavier/test-ping")
    assert not server.isself("zenoh://xavier/other")
    assert not server.isself("tcp://127.0.0.1:30001")


@pytest.mark.parametrize("bad", ["tcp://1.2.3.4:5", "zenoh://", "zenoh://a/*/b", "zenoh://a/@connect", "zenoh://a//b"])
def test_invalid_locations(bad):
    with pytest.raises(ValueError):
        msgzenoh.parse_location(bad)


def test_session_config_from_connect_env(monkeypatch):
    monkeypatch.delenv(msgzenoh.CONFIG_ENV, raising=False)
    monkeypatch.setenv(msgzenoh.CONNECT_ENV, "tcp/router-a:7447, tls/router-b:7448")
    config = json.loads(msgzenoh.session_config().get_json("connect/endpoints"))
    assert config == ["tcp/router-a:7447", "tls/router-b:7448"]
    assert json.loads(msgzenoh.session_config().get_json("mode")) == "client"


def test_session_config_with_a_tls_identity(monkeypatch):
    monkeypatch.delenv(msgzenoh.CONFIG_ENV, raising=False)
    monkeypatch.setenv(msgzenoh.CONNECT_ENV, "tls/hub.example:31448")
    monkeypatch.setenv(msgzenoh.TLS_DIR_ENV, "/zenoh-tls")
    tls = json.loads(msgzenoh.session_config().get_json("transport/link/tls"))
    assert tls["root_ca_certificate"] == "/zenoh-tls/ca.pem"
    assert tls["connect_certificate"] == "/zenoh-tls/cert.pem"
    assert tls["connect_private_key"] == "/zenoh-tls/key.pem"
    assert tls["enable_mtls"] is True


def test_cascade_keeps_zenoh_locations(monkeypatch):
    monkeypatch.setenv(cascade.CASCADE_LOCATIONS_ENV, "10.0.0.2:30001")
    monkeypatch.setenv(cascade.OVERFLOW_SERVERS_ENV, "zenoh://xavier/overflow, 10.0.0.9:30002")
    monkeypatch.setattr(cascade, "is_self", lambda location: False)
    siblings = cascade.sibling_locations(visited=("10.0.0.1:30001",))
    assert siblings == ["10.0.0.2:30001", "zenoh://xavier/overflow", "10.0.0.9:30002"]
    assert [cascade._with_scheme(s) for s in siblings] == [
        "tcp://10.0.0.2:30001",
        "zenoh://xavier/overflow",
        "tcp://10.0.0.9:30002",
    ]
    # a server already visited is not offered again, whichever transport names it
    assert "zenoh://xavier/overflow" not in cascade.sibling_locations(visited=("zenoh://xavier/overflow",))


def _identity(tmp_path, name, ca) -> zenohauth.Identity:
    paths = write_identity(tmp_path / name, name, *ca)
    return zenohauth.Identity.from_files(paths["ca"], paths["cert"], paths["key"])


def _connect_replies(session, name: str, payload: bytes) -> list:
    return list(session.get(f"{name}/@connect", payload=payload, timeout=5))


def test_plaintext_is_refused_without_tls_or_a_key(sessions, monkeypatch):
    server_session, client_session = sessions
    monkeypatch.delenv(msgzenoh.ALLOW_PLAINTEXT_ENV)
    with pytest.raises(ConnectionRefusedError, match="tls"):
        msgzenoh.MessageServerZenoh("xavier/test-plain", session=server_session).start()
    with pytest.raises(ConnectionRefusedError, match="tls"):
        msgzenoh.MessengerZenoh("zenoh://xavier/test-plain", session=client_session)


def test_a_live_connection_id_cannot_be_taken_over(sessions):
    server_session, client_session = sessions
    server = _echo_server(server_session, "xavier/test-takeover", [])
    client = msgzenoh.MessengerZenoh("zenoh://xavier/test-takeover", session=client_session)
    replies = _connect_replies(client_session, "xavier/test-takeover", client.connid.encode())
    assert replies and replies[0].err is not None
    assert b"in use" in replies[0].err.payload.to_bytes()
    client.close()
    server.shutdown()


def test_tls_frames_are_encrypted_end_to_end(sessions, monkeypatch, tmp_path):
    server_session, client_session = sessions
    monkeypatch.delenv(msgzenoh.ALLOW_PLAINTEXT_ENV)
    ca = make_ca()
    monkeypatch.setattr(msgzenoh, "identity", _identity(tmp_path, "server", ca))
    server = _echo_server(server_session, "xavier/test-tls", [])
    # anyone on the router can subscribe to a connection's frames
    seen: list[bytes] = []
    spy = client_session.declare_subscriber(
        "xavier/test-tls/@conn/**", lambda sample: seen.append(sample.payload.to_bytes())
    )
    monkeypatch.setattr(msgzenoh, "identity", _identity(tmp_path, "robot", ca))
    replies: list[bytes] = []
    arrived = threading.Event()

    def handle(data: bytes, msgr, ep: str) -> None:
        replies.append(data)
        arrived.set()

    client = msgzenoh.MessengerZenoh("zenoh://xavier/test-tls", None, handle, None, session=client_session)
    secret = b"joint positions and camera frame " * 4
    assert client.senddata(secret)
    assert arrived.wait(10)
    assert replies[-1][8:] == secret[:16]
    assert seen and not any(secret[:16] in frame for frame in seen)
    # a bare connection id, as a client without tls sends, is not accepted
    replies_plain = _connect_replies(client_session, "xavier/test-tls", b"abc123")
    assert replies_plain and replies_plain[0].err is not None
    spy.undeclare()
    client.close()
    server.shutdown()


def test_tls_client_from_another_ca_is_refused(sessions, monkeypatch, tmp_path):
    server_session, client_session = sessions
    monkeypatch.setattr(msgzenoh, "identity", _identity(tmp_path, "server", make_ca()))
    server = _echo_server(server_session, "xavier/test-tls-ca", [])
    monkeypatch.setattr(msgzenoh, "identity", _identity(tmp_path, "stranger", make_ca("other-ca")))
    with pytest.raises(ConnectionRefusedError, match="trusted CA"):
        msgzenoh.MessengerZenoh("zenoh://xavier/test-tls-ca", session=client_session)
    server.shutdown()
