"""Mutual TLS on the TCP transport: both peers must hold certificates from the same CA."""

from __future__ import annotations

import contextlib
import socket
import ssl
import threading
import time
from pathlib import Path

import pytest

from remoter import autoremote, msgsock, msgtcp, tlsconfig
from remoter.msgtcp import MessageServerTCP, MessengerTCP
from tests.tls_fixtures import make_ca, write_identity


@pytest.fixture
def pki(tmp_path: Path) -> dict[str, dict[str, str]]:
    ca_key, ca_cert = make_ca()
    other_key, other_cert = make_ca("other-ca")
    return {
        "server": write_identity(tmp_path / "server", "stage-server", ca_key, ca_cert),
        "client": write_identity(tmp_path / "client", "robot-client", ca_key, ca_cert),
        "stranger": write_identity(tmp_path / "stranger", "stranger", other_key, other_cert),
    }


@pytest.fixture
def plaintext_process(monkeypatch):
    monkeypatch.setattr(msgsock, "msgkey", None)
    monkeypatch.setattr(msgtcp, "tls_client_context", None)
    monkeypatch.setattr(msgtcp, "tls_server_context", None)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _serve(monkeypatch, identity: dict[str, str]) -> tuple[MessageServerTCP, list[bytes], threading.Event]:
    settings = tlsconfig.TLSSettings(**identity)
    monkeypatch.setattr(msgtcp, "tls_server_context", tlsconfig.server_context(settings))
    received: list[bytes] = []
    got = threading.Event()

    def handle(data: bytes, messenger, _ep: str) -> None:
        received.append(data)
        messenger.senddata(b"ack:" + data)
        got.set()

    server = MessageServerTCP("127.0.0.1", _free_port(), None, handle, None)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, received, got


def _connect(monkeypatch, identity: dict[str, str] | None, port: int, replies: list[bytes]) -> MessengerTCP:
    context = tlsconfig.client_context(tlsconfig.TLSSettings(**identity)) if identity else None
    monkeypatch.setattr(msgtcp, "tls_client_context", context)
    return MessengerTCP(None, f"tcp://127.0.0.1:{port}", None, lambda data, _m, _ep: replies.append(data), None)


def test_peers_from_the_same_ca_exchange_messages(monkeypatch, pki, plaintext_process) -> None:
    server, received, got = _serve(monkeypatch, pki["server"])
    replies: list[bytes] = []
    client = _connect(monkeypatch, pki["client"], server.port, replies)
    try:
        assert isinstance(client.sock, ssl.SSLSocket)
        # the receive thread owns the connection's OpenSSL state between our calls: inspect it
        # under the connection lock, and allow for the post-handshake ticket still being read
        for _ in range(50):
            with client._ssl_lock:
                version = client.sock.version()
            if version is not None:
                break
            time.sleep(0.02)
        assert version == "TLSv1.3"
        with client._ssl_lock:
            assert tlsconfig.peer_identity(client.sock) == "stage-server"
        assert client.senddata(b"observation") is True
        assert got.wait(timeout=5)
        assert received == [b"observation"]
        for _ in range(50):
            if replies:
                break
            time.sleep(0.05)
        assert replies == [b"ack:observation"]
    finally:
        client.close()
        server.shutdown()


def test_client_from_another_ca_is_rejected_at_the_handshake(monkeypatch, pki, plaintext_process) -> None:
    server, received, _got = _serve(monkeypatch, pki["server"])
    try:
        with pytest.raises(ssl.SSLError):
            _connect(monkeypatch, pki["stranger"], server.port, [])
        assert received == []
    finally:
        server.shutdown()


def test_plaintext_client_cannot_talk_to_a_tls_server(monkeypatch, pki, plaintext_process) -> None:
    server, received, _got = _serve(monkeypatch, pki["server"])
    try:
        monkeypatch.setattr(msgtcp, "tls_client_context", None)
        closed = threading.Event()
        client = MessengerTCP(None, f"tcp://127.0.0.1:{server.port}", None, None, lambda _m, _ep: closed.set())
        client.senddata(b"plain")
        assert closed.wait(timeout=5)  # the server drops the connection during its handshake
        assert received == []
    finally:
        server.shutdown()


def test_client_refuses_a_server_from_another_ca(monkeypatch, pki, plaintext_process) -> None:
    server, _received, _got = _serve(monkeypatch, pki["stranger"])
    try:
        with pytest.raises(ssl.SSLError):
            _connect(monkeypatch, pki["client"], server.port, [])
    finally:
        server.shutdown()


def test_tls_settings_come_from_config_or_environment(monkeypatch, pki, tmp_path: Path) -> None:
    identity = pki["client"]
    assert tlsconfig.load_tls_settings({}) is None
    assert tlsconfig.load_tls_settings({"tls": False}) is None
    settings = tlsconfig.load_tls_settings({"tls": dict(identity, verify_hostname=True)})
    assert settings == tlsconfig.TLSSettings(identity["ca"], identity["cert"], identity["key"], True)

    for name, env_name in (
        ("ca", tlsconfig.TLS_CA_ENV),
        ("cert", tlsconfig.TLS_CERT_ENV),
        ("key", tlsconfig.TLS_KEY_ENV),
    ):
        monkeypatch.setenv(env_name, identity[name])
    assert tlsconfig.load_tls_settings({"tls": True}) == tlsconfig.TLSSettings(**identity)

    monkeypatch.delenv(tlsconfig.TLS_KEY_ENV)
    with pytest.raises(RuntimeError, match=tlsconfig.TLS_KEY_ENV):
        tlsconfig.load_tls_settings({"tls": True})
    with pytest.raises(ValueError, match="unknown keys"):
        tlsconfig.load_tls_settings({"tls": {"certificate": "x"}})
    with pytest.raises(FileNotFoundError):
        tlsconfig.load_tls_settings({"tls": dict(identity, key=str(tmp_path / "missing.key"))})
    with pytest.raises(ValueError, match="boolean or a mapping"):
        tlsconfig.load_tls_settings({"tls": "yes"})


def test_tls_stands_in_for_the_message_layer_unless_both_are_requested(monkeypatch, pki, tmp_path: Path) -> None:
    monkeypatch.delenv("REMOTER_KEY_FILE", raising=False)
    autoremote.configure_message_encryption({"tls": pki["client"]})
    assert msgtcp.tls_client_context is not None and msgtcp.tls_server_context is not None
    assert msgsock.msgkey is None  # no REMOTER_KEY_FILE needed

    key_file = tmp_path / "remoter.key"
    key_file.write_bytes(b"k" * 32)
    monkeypatch.setenv("REMOTER_KEY_FILE", str(key_file))
    autoremote.configure_message_encryption({"tls": pki["client"], "encryption": True})
    assert msgsock.msgkey == b"k" * 32  # both layers when asked for explicitly

    autoremote.configure_message_encryption({"encryption": False})
    assert msgtcp.tls_client_context is None and msgsock.msgkey is None


def test_concurrent_reads_and_writes_on_one_tls_connection_stay_consistent(monkeypatch, pki, plaintext_process):
    """The receive thread reads while callers write; OpenSSL forbids overlapping the two.

    Many frames flow in both directions at once, with the server echoing every frame and
    the TLS 1.3 session ticket arriving right after the handshake, which is when the first
    call goes out. A corrupted record surfaces as a closed connection or a missing echo.
    """
    server, received, _got = _serve(monkeypatch, pki["server"])
    replies: list[bytes] = []
    closed = threading.Event()
    context = tlsconfig.client_context(tlsconfig.TLSSettings(**pki["client"]))
    monkeypatch.setattr(msgtcp, "tls_client_context", context)
    client = MessengerTCP(
        None,
        f"tcp://127.0.0.1:{server.port}",
        None,
        lambda data, _m, _ep: replies.append(data),
        lambda _m, _ep: closed.set(),
    )
    frames = [f"{index:06d}".encode() * 2048 for index in range(400)]  # 12 KB each, several TLS records
    try:
        for frame in frames:
            assert client.senddata(frame) is True  # sends overlap the echoes the reader is consuming
        for _ in range(200):
            if len(replies) >= len(frames):
                break
            time.sleep(0.05)
        assert not closed.is_set(), "the TLS connection was closed under concurrent traffic"
        assert replies == [b"ack:" + frame for frame in frames]
        assert received == frames
    finally:
        client.close()
        server.shutdown()


def test_plain_tcp_probe_is_rejected_without_a_traceback(monkeypatch, pki, plaintext_process, capsys):
    server, received, _got = _serve(monkeypatch, pki["server"])
    try:
        with socket.create_connection(("127.0.0.1", server.port)) as probe:
            probe.sendall(b"not a client hello")
            with contextlib.suppress(ConnectionResetError):  # a reset is the other way a refusal shows up
                assert probe.recv(16) == b""  # the server closes without serving
        time.sleep(0.2)
        assert received == []
    finally:
        server.shutdown()
    assert "Traceback" not in capsys.readouterr().err


@pytest.fixture
def namespaced(tmp_path: Path) -> dict[str, dict[str, str]]:
    """One CA for the whole cluster, identities in two namespaces and one naming none."""
    ca_key, ca_cert = make_ca()
    return {
        "server-a": write_identity(tmp_path / "sa", "server", ca_key, ca_cert, "robots-a"),
        "client-a": write_identity(tmp_path / "ca", "client", ca_key, ca_cert, "robots-a"),
        "client-b": write_identity(tmp_path / "cb", "client", ca_key, ca_cert, "robots-b"),
        "server-b": write_identity(tmp_path / "sb", "server", ca_key, ca_cert, "robots-b"),
        "bare": write_identity(tmp_path / "bare", "external", ca_key, ca_cert),
    }


def _policy(monkeypatch, identity: dict[str, str]) -> None:
    monkeypatch.setattr(msgtcp, "tls_peer_policy", tlsconfig.peer_policy(tlsconfig.TLSSettings(**identity)))


def test_peers_in_one_namespace_talk(monkeypatch, namespaced, plaintext_process) -> None:
    monkeypatch.delenv(tlsconfig.PEER_NAMESPACES_ENV, raising=False)
    _policy(monkeypatch, namespaced["server-a"])
    server, received, got = _serve(monkeypatch, namespaced["server-a"])
    client = _connect(monkeypatch, namespaced["client-a"], server.port, [])
    try:
        client.senddata(b"hello")
        assert got.wait(timeout=5) and received == [b"hello"]
    finally:
        client.close()
        server.shutdown()


@pytest.mark.parametrize("client", ["client-b", "bare"])
def test_a_server_refuses_a_client_from_another_namespace(monkeypatch, namespaced, plaintext_process, client) -> None:
    monkeypatch.delenv(tlsconfig.PEER_NAMESPACES_ENV, raising=False)
    # the one policy in this process is the robots-a server's; the client, checking the
    # server under it, lets it through, so only the server's own check refuses
    _policy(monkeypatch, namespaced["server-a"])
    server, received, _got = _serve(monkeypatch, namespaced["server-a"])
    messenger = None
    try:
        closed = threading.Event()
        settings = tlsconfig.TLSSettings(**namespaced[client])
        monkeypatch.setattr(msgtcp, "tls_client_context", tlsconfig.client_context(settings))
        messenger = MessengerTCP(None, f"tcp://127.0.0.1:{server.port}", None, None, lambda _m, _ep: closed.set())
        with contextlib.suppress(OSError):
            messenger.senddata(b"hello")
        assert closed.wait(timeout=5)  # the server drops the connection after its check
        assert received == []
    finally:
        if messenger is not None:
            messenger.close()
        server.shutdown()


def test_a_client_refuses_a_server_from_another_namespace(monkeypatch, namespaced, plaintext_process) -> None:
    monkeypatch.delenv(tlsconfig.PEER_NAMESPACES_ENV, raising=False)
    # the one policy in this process is the client's: the robots-b server lets the
    # robots-a client in under it, so only the client's own check refuses
    _policy(monkeypatch, namespaced["client-a"])
    server, _received, _got = _serve(monkeypatch, namespaced["server-b"])
    try:
        with pytest.raises(tlsconfig.PeerNotAllowed, match="robots-b"):
            _connect(monkeypatch, namespaced["client-a"], server.port, [])
    finally:
        server.shutdown()


def test_other_namespaces_are_accepted_only_when_listed(monkeypatch, namespaced) -> None:
    settings = tlsconfig.TLSSettings(**namespaced["server-a"])
    monkeypatch.delenv(tlsconfig.PEER_NAMESPACES_ENV, raising=False)
    policy = tlsconfig.peer_policy(settings)
    assert policy.namespace == "robots-a"
    policy.check("robots-a")
    for other in ("robots-b", None):
        with pytest.raises(tlsconfig.PeerNotAllowed):
            policy.check(other)
    monkeypatch.setenv(tlsconfig.PEER_NAMESPACES_ENV, " robots-b , ")
    tlsconfig.peer_policy(settings).check("robots-b")
    with pytest.raises(tlsconfig.PeerNotAllowed):
        tlsconfig.peer_policy(settings).check("robots-c")
    monkeypatch.setenv(tlsconfig.PEER_NAMESPACES_ENV, "*")
    tlsconfig.peer_policy(settings).check(None)
    # identities that name no namespace accept each other, and nothing else
    monkeypatch.delenv(tlsconfig.PEER_NAMESPACES_ENV)
    bare = tlsconfig.peer_policy(tlsconfig.TLSSettings(**namespaced["bare"]))
    bare.check(None)
    with pytest.raises(tlsconfig.PeerNotAllowed):
        bare.check("robots-a")


def test_configure_installs_the_peer_policy(monkeypatch, namespaced) -> None:
    monkeypatch.delenv(tlsconfig.PEER_NAMESPACES_ENV, raising=False)
    identity = namespaced["client-a"]
    autoremote.configure_transport_security({"tls": dict(identity)})
    try:
        assert msgtcp.tls_peer_policy.namespace == "robots-a"
    finally:
        autoremote.configure_transport_security({})
    assert msgtcp.tls_peer_policy is None


def test_a_client_gives_up_on_a_server_that_stalls_the_handshake(monkeypatch, pki, plaintext_process) -> None:
    # accepts the TCP connection, then never answers the ClientHello
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    held = []
    threading.Thread(target=lambda: held.append(listener.accept()), daemon=True).start()
    monkeypatch.setenv(msgtcp.CONNECT_TIMEOUT_ENV, "0.5")
    started = time.monotonic()
    try:
        with pytest.raises(OSError):  # TimeoutError
            _connect(monkeypatch, pki["client"], listener.getsockname()[1], [])
        assert time.monotonic() - started < 5
    finally:
        for conn, _ in held:
            conn.close()
        listener.close()


def test_a_server_drops_a_peer_that_stalls_the_handshake(monkeypatch, pki, plaintext_process, capsys) -> None:
    monkeypatch.setenv(msgtcp.CONNECT_TIMEOUT_ENV, "0.5")
    server, received, got = _serve(monkeypatch, pki["server"])
    silent = socket.create_connection(("127.0.0.1", server.port))
    try:
        silent.settimeout(5)
        started = time.monotonic()
        assert silent.recv(1) == b""  # the server closes it once the handshake deadline passes
        assert time.monotonic() - started < 4
        # and still serves others
        client = _connect(monkeypatch, pki["client"], server.port, [])
        client.senddata(b"after")
        assert got.wait(timeout=5) and received == [b"after"]
        client.close()
    finally:
        silent.close()
        server.shutdown()
