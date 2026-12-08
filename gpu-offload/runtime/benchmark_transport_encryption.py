"""Loopback benchmark: plaintext frames vs the runtime's AES-GCM framing vs TLS 1.3 with mutual auth.

Each mode runs an echo server on 127.0.0.1 and measures the client round trip
for one frame of each size (send, server receives and echoes, client receives),
so every number covers two encryptions and two decryptions where they apply.
The AES-GCM mode calls the runtime's own ``encryptMessage``/``decryptMessage``
so the timestamp header, nonce, and replay window are included. The TLS mode
sends the same plaintext frames through ``ssl`` sockets with TLS 1.3 and a
client certificate, which is what full mutual TLS would cost. The handshake
table shows the one-time cost of opening a connection in each mode.

    uv run --extra test python benchmark_transport_encryption.py --iterations 200
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import os
import secrets
import socket
import ssl
import statistics
import struct
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from remoter import msgsock

SIZES = {
    "4 KB (action/state)": 4 * 1024,
    "64 KB": 64 * 1024,
    "256 KB": 256 * 1024,
    "1 MB": 1024 * 1024,
    "1.8 MB (2 cams uint8)": 2 * 640 * 480 * 3,
    "3.7 MB (1 cam float32)": 640 * 480 * 3 * 4,
    "7.4 MB (2 cams float32)": 2 * 640 * 480 * 3 * 4,
}
_LEN = struct.Struct("!I")


def _recv_exact(sock: Any, size: int) -> bytes:
    buffer = bytearray(size)
    view = memoryview(buffer)
    got = 0
    while got < size:
        n = sock.recv_into(view[got:], size - got)
        if n <= 0:
            raise ConnectionError("peer closed")
        got += n
    return bytes(buffer)


def _send_frame(sock: Any, payload: bytes) -> None:
    sock.sendall(_LEN.pack(len(payload)) + payload)


def _recv_frame(sock: Any) -> bytes:
    (size,) = _LEN.unpack(_recv_exact(sock, _LEN.size))
    return _recv_exact(sock, size)


# ---------------------------------------------------------------- certificates
def _make_cert(common_name: str, issuer_key: Any | None, issuer_cert: Any | None, *, ca: bool):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = dt.datetime.now(dt.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(issuer_cert.subject if issuer_cert is not None else name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if not ca:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
    cert = builder.sign(issuer_key if issuer_key is not None else key, hashes.SHA256())
    return key, cert


def _write_pki(directory: str) -> dict[str, str]:
    ca_key, ca_cert = _make_cert("bench-ca", None, None, ca=True)
    paths: dict[str, str] = {}
    for role in ("server", "client"):
        key, cert = _make_cert(f"bench-{role}", ca_key, ca_cert, ca=False)
        paths[f"{role}_cert"] = os.path.join(directory, f"{role}.pem")
        paths[f"{role}_key"] = os.path.join(directory, f"{role}.key")
        with open(paths[f"{role}_cert"], "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        with open(paths[f"{role}_key"], "wb") as f:
            f.write(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
    paths["ca"] = os.path.join(directory, "ca.pem")
    with open(paths["ca"], "wb") as f:
        f.write(ca_cert.public_bytes(serialization.Encoding.PEM))
    return paths


def _tls_contexts(paths: dict[str, str]) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.minimum_version = ssl.TLSVersion.TLSv1_3
    server.load_cert_chain(paths["server_cert"], paths["server_key"])
    server.load_verify_locations(paths["ca"])
    server.verify_mode = ssl.CERT_REQUIRED
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.minimum_version = ssl.TLSVersion.TLSv1_3
    client.load_cert_chain(paths["client_cert"], paths["client_key"])
    client.load_verify_locations(paths["ca"])
    client.check_hostname = True
    return server, client


# ---------------------------------------------------------------- echo server
class EchoServer(threading.Thread):
    def __init__(self, mode: str, key: bytes, tls_server: ssl.SSLContext | None) -> None:
        super().__init__(daemon=True)
        self.mode, self.key, self.tls_server = mode, key, tls_server
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        self.stop = threading.Event()

    def run(self) -> None:
        self.listener.settimeout(0.5)
        while not self.stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except TimeoutError:
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            if self.mode == "tls":
                conn = self.tls_server.wrap_socket(conn, server_side=True)
            while True:
                frame = _recv_frame(conn)
                if self.mode == "aesgcm":
                    plain = msgsock.decryptMessage(frame, self.key)
                    assert plain is not None
                    frame = msgsock.encryptMessage(plain, self.key)
                _send_frame(conn, frame)
        except (ConnectionError, OSError, ssl.SSLError):
            pass
        finally:
            conn.close()


def _connect(mode: str, port: int, tls_client: ssl.SSLContext | None) -> Any:
    sock = socket.create_connection(("127.0.0.1", port))
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    if mode == "tls":
        sock = tls_client.wrap_socket(sock, server_hostname="localhost")
    return sock


def _round_trip(mode: str, sock: Any, payload: bytes, key: bytes) -> None:
    frame = msgsock.encryptMessage(payload, key) if mode == "aesgcm" else payload
    _send_frame(sock, frame)
    reply = _recv_frame(sock)
    if mode == "aesgcm":
        reply = msgsock.decryptMessage(reply, key)
    assert reply == payload


def _time(fn: Callable[[], None], iterations: int) -> list[float]:
    samples = []
    for _ in range(iterations):
        started = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - started) * 1000.0)
    return samples


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--iterations", type=int, default=200)
    parser.add_argument("--handshakes", type=int, default=100)
    args = parser.parse_args()

    key = secrets.token_bytes(32)
    with tempfile.TemporaryDirectory() as directory:
        tls_server, tls_client = _tls_contexts(_write_pki(directory))
        servers = {mode: EchoServer(mode, key, tls_server) for mode in ("plain", "aesgcm", "tls")}
        for server in servers.values():
            server.start()

        print(f"OpenSSL: {ssl.OPENSSL_VERSION}; iterations per cell: {args.iterations}; TCP_NODELAY on; loopback\n")
        print("Handshake (connect + TLS handshake where applicable), ms")
        print(f"{'mode':<8} {'median':>8} {'p95':>8}")
        for mode, server in servers.items():

            def open_close(mode=mode, server=server) -> None:
                _connect(mode, server.port, tls_client).close()

            samples = _time(open_close, args.handshakes)
            print(f"{mode:<8} {statistics.median(samples):>8.3f} {statistics.quantiles(samples, n=20)[18]:>8.3f}")

        conns = {mode: _connect(mode, server.port, tls_client) for mode, server in servers.items()}
        print(f"\nRound trip for one frame (client -> server -> client), ms; TLS {conns['tls'].cipher()[0]}")
        header = (
            f"{'frame':<24}"
            + "".join(f"{m + ' med':>12}{m + ' p95':>12}" for m in servers)
            + f"{'aesgcm-plain':>14}{'tls-plain':>12}"
        )
        print(header)
        for label, size in SIZES.items():
            payload = os.urandom(size)
            iterations = max(20, args.iterations // (1 + size // (1024 * 1024)))
            medians: dict[str, float] = {}
            row = f"{label:<24}"
            for mode, sock in conns.items():
                for _ in range(5):
                    _round_trip(mode, sock, payload, key)  # warm up
                samples = _time(lambda m=mode, s=sock, p=payload: _round_trip(m, s, p, key), iterations)
                medians[mode] = statistics.median(samples)
                row += f"{medians[mode]:>12.3f}{statistics.quantiles(samples, n=20)[18]:>12.3f}"
            row += f"{medians['aesgcm'] - medians['plain']:>+14.3f}{medians['tls'] - medians['plain']:>+12.3f}"
            print(row)
        for sock in conns.values():
            sock.close()
        for server in servers.values():
            server.stop.set()


if __name__ == "__main__":
    main()
