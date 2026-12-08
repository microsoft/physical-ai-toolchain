"""Sends one large message over a real TCP connection under the process's codec limits.

Run as ``python -m tests.codec_limits_probe SIZE_BYTES`` with ``REMOTER_MAX_*`` set in the
environment. Limits are read when the runtime is imported, so each setting needs its own
process. Prints one ``CODEC_LIMITS_PROBE=`` JSON line saying whether the message arrived.
"""

from __future__ import annotations

import contextlib
import json
import secrets
import socket
import sys
import threading

from remoter import msgsock, remoter
from remoter.msgtcp import MessengerTCP
from remoter.safe_codec import CONFIGURED_LIMITS, CodecLimitsError

RESULT_PREFIX = "CODEC_LIMITS_PROBE="


def main() -> None:
    size = int(sys.argv[1])
    key = secrets.token_bytes(32)
    msgsock.msgkey = key
    msgsock.initheartbeat = True  # no heartbeat thread for a one-message probe
    received: list[bytes] = []
    arrived = threading.Event()

    def handle(data: bytes, _messenger: msgsock.Messenger, _endpoint: str) -> None:
        received.append(remoter.deserialize_payload(data))
        arrived.set()

    value = bytes(range(256)) * (size // 256)
    try:
        payload = remoter.serialize_payload(value)
    except CodecLimitsError:
        # The sender refuses too, so send a raw frame of the same size to exercise the receiver.
        payload = bytes(size)
    client_sock, server_sock = socket.socketpair()
    with client_sock, server_sock:
        messenger = MessengerTCP(server_sock, "tcp://probe-peer:1", handlefn=handle)
        thread = threading.Thread(target=messenger.recvthread, daemon=True)
        thread.start()
        frame = messenger.data + msgsock.encryptMessage(payload, key)
        # The receiver may close the connection while an oversized frame is still being sent.
        with contextlib.suppress(OSError):
            client_sock.sendall(len(frame).to_bytes(4, "big") + frame)
        arrived.wait(timeout=20)
        client_sock.shutdown(socket.SHUT_RDWR)
        thread.join(timeout=5)
        messenger.close()

    result = {
        "max_encoded_bytes": CONFIGURED_LIMITS.max_encoded_bytes,
        "max_bytes_length": CONFIGURED_LIMITS.max_bytes_length,
        "payload_bytes": len(payload),
        "delivered": bool(received) and received[0] == value,
    }
    print(RESULT_PREFIX + json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
