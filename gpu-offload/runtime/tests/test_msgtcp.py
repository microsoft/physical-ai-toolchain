from __future__ import annotations

import socket

import pytest

from remoter.msgtcp import _MAX_FRAME_BYTES, MessengerTCP


def _connected_pair() -> tuple[socket.socket, socket.socket]:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.connect(listener.getsockname())
    server, _ = listener.accept()
    listener.close()
    return client, server


def test_handlerecvbytes_rejects_oversized_declared_length():
    client_sock, server_sock = _connected_pair()
    try:
        msgr = MessengerTCP(server_sock, "tcp://peer:1")
        msgr.curmsg = bytearray((_MAX_FRAME_BYTES + 1).to_bytes(4, "big"))

        success, complete, msg = msgr._handlerecvbytes()

        assert success is False
        assert complete is False
        assert msg is None
    finally:
        client_sock.close()
        server_sock.close()


def test_handlerecvbytes_accepts_length_at_the_limit():
    client_sock, server_sock = _connected_pair()
    try:
        msgr = MessengerTCP(server_sock, "tcp://peer:1")
        msgr.curmsg = bytearray(_MAX_FRAME_BYTES.to_bytes(4, "big"))

        success, complete, msg = msgr._handlerecvbytes()

        # header accepted; now waiting for the (not-yet-arrived) message body
        assert success is True
        assert complete is False
        assert msg is None
        assert msgr.msglen == _MAX_FRAME_BYTES
    finally:
        client_sock.close()
        server_sock.close()


def test_connect_timeout_defaults_and_env(monkeypatch):
    from remoter import msgtcp

    monkeypatch.delenv(msgtcp.CONNECT_TIMEOUT_ENV, raising=False)
    assert msgtcp.connect_timeout_seconds() == 10.0
    monkeypatch.setenv(msgtcp.CONNECT_TIMEOUT_ENV, "2.5")
    assert msgtcp.connect_timeout_seconds() == 2.5
    monkeypatch.setenv(msgtcp.CONNECT_TIMEOUT_ENV, "0")
    try:
        msgtcp.connect_timeout_seconds()
    except ValueError:
        pass
    else:
        raise AssertionError("a zero timeout must be rejected")


def test_connect_to_a_blackholed_peer_gives_up_quickly(monkeypatch):
    """A vanished pod IP drops SYNs; the client must not sit in the kernel retry window."""
    import time

    from remoter import msgtcp

    monkeypatch.setenv(msgtcp.CONNECT_TIMEOUT_ENV, "0.5")
    started = time.monotonic()
    try:
        MessengerTCP(None, "tcp://10.255.255.1:9")
    except OSError:
        pass
    else:
        raise AssertionError("connect to a non-routable address must fail")
    assert time.monotonic() - started < 5.0


def test_keepalive_probes_idle_tcp_peers(monkeypatch):
    from remoter import msgtcp

    monkeypatch.setenv(msgtcp.KEEPALIVE_IDLE_ENV, "7")
    monkeypatch.setenv(msgtcp.KEEPALIVE_INTERVAL_ENV, "2")
    monkeypatch.setenv(msgtcp.KEEPALIVE_COUNT_ENV, "4")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        assert msgtcp.enable_keepalive(sock) is True
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 1
        if hasattr(socket, "TCP_KEEPIDLE"):
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == 7
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == 2
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == 4

    monkeypatch.setenv(msgtcp.KEEPALIVE_IDLE_ENV, "0")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        assert msgtcp.enable_keepalive(sock) is False
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 0

    monkeypatch.setenv(msgtcp.KEEPALIVE_IDLE_ENV, "-1")
    with pytest.raises(ValueError):
        msgtcp.keepalive_settings()
