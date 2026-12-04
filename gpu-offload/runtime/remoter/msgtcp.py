from __future__ import annotations

import os
import select
import socket
import socketserver
import ssl
import struct
import threading
from collections.abc import Callable

from . import msgsock
from .msgsock import Messenger, logger
from .safe_codec import CONFIGURED_LIMITS
from .tlsconfig import PeerNotAllowed, PeerPolicy, check_peer, peer_identity

_RECEIVE_CHUNK_BYTES = 256 * 1024
_TLS_POLL_SECONDS = 1.0  # how long a TLS reader waits for data before rechecking whether it was closed
# reject an oversized declared frame length before buffering it, rather than
# accumulating unbounded data in curmsg only for safe_codec to reject it later
_MAX_FRAME_BYTES = CONFIGURED_LIMITS.max_encoded_bytes + 1 + msgsock.ENCRYPTED_MESSAGE_OVERHEAD


CONNECT_TIMEOUT_ENV = "REMOTER_CONNECT_TIMEOUT_S"
_DEFAULT_CONNECT_TIMEOUT_S = 10.0
KEEPALIVE_IDLE_ENV = "REMOTER_KEEPALIVE_IDLE_S"
KEEPALIVE_INTERVAL_ENV = "REMOTER_KEEPALIVE_INTERVAL_S"
KEEPALIVE_COUNT_ENV = "REMOTER_KEEPALIVE_COUNT"
_DEFAULT_KEEPALIVE_IDLE_S = 30
_DEFAULT_KEEPALIVE_INTERVAL_S = 10
_DEFAULT_KEEPALIVE_COUNT = 3


def connect_timeout_seconds() -> float:
    """Seconds a TCP connect, and a TLS handshake on either side, may take before it is given up."""
    value = os.environ.get(CONNECT_TIMEOUT_ENV)
    if value is None or value.strip() == "":
        return _DEFAULT_CONNECT_TIMEOUT_S
    try:
        parsed = float(value)
    except ValueError as error:
        raise ValueError(f"{CONNECT_TIMEOUT_ENV} must be a positive number") from error
    if parsed <= 0:
        raise ValueError(f"{CONNECT_TIMEOUT_ENV} must be a positive number")
    return parsed


def _positive_int_env(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    try:
        parsed = int(value)
    except ValueError as error:
        raise ValueError(f"{name} must be a non-negative integer") from error
    if parsed < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return parsed


def keepalive_settings() -> tuple[int, int, int] | None:
    """(idle, interval, count) seconds for TCP keepalive, or None when disabled with idle 0."""
    idle = _positive_int_env(KEEPALIVE_IDLE_ENV, _DEFAULT_KEEPALIVE_IDLE_S)
    if idle == 0:
        return None
    interval = max(1, _positive_int_env(KEEPALIVE_INTERVAL_ENV, _DEFAULT_KEEPALIVE_INTERVAL_S))
    count = max(1, _positive_int_env(KEEPALIVE_COUNT_ENV, _DEFAULT_KEEPALIVE_COUNT))
    return idle, interval, count


def enable_keepalive(sock: socket.socket) -> bool:
    """Probe an idle TCP peer so a vanished one is noticed and its connection closed.

    A pod that disappears without its FIN reaching us (node loss, network
    partition, or a namespace torn down under the socket) otherwise leaves a
    half-open connection that never closes, and every object that connection
    owns stays alive on the server. Returns True when keepalive was enabled.
    """
    settings = keepalive_settings()
    if settings is None or sock.family != socket.AF_INET:
        return False
    idle, interval, count = settings
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for option, value in (("TCP_KEEPIDLE", idle), ("TCP_KEEPINTVL", interval), ("TCP_KEEPCNT", count)):
        if hasattr(socket, option):
            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, option), value)
    return True


# set by autoremote.configure_transport_security when the config enables tls; None means plaintext TCP
tls_client_context: ssl.SSLContext | None = None
tls_server_context: ssl.SSLContext | None = None
tls_peer_policy: PeerPolicy | None = None  # the peer namespaces accepted on both sides


def wrap_client_socket(sock: socket.socket, host: str) -> socket.socket:
    """Start TLS toward ``host`` when TLS is configured; the server must prove a certificate from our CA.

    The handshake runs under ``sock``'s timeout (the connect deadline).
    """
    if tls_client_context is None:
        return sock
    tls_sock = tls_client_context.wrap_socket(sock, server_hostname=host)
    try:
        check_peer(tls_sock, tls_peer_policy)
    except PeerNotAllowed:
        tls_sock.close()
        raise
    logger.info(f"TLS to {host}: {tls_sock.version()} {tls_sock.cipher()[0]} peer={peer_identity(tls_sock)}")
    tls_sock.setblocking(False)  # MessengerTCP drives reads and writes with select, see _tls_recv
    return tls_sock


def wrap_accepted_socket(sock: socket.socket, ep: str) -> socket.socket:
    """Complete the TLS handshake on an accepted connection; the client must present a certificate from our CA.

    The handshake must finish within the connect timeout (``REMOTER_CONNECT_TIMEOUT_S``).
    """
    if tls_server_context is None:
        return sock
    # a peer that connects and goes silent must not hold this server thread before it is authenticated
    sock.settimeout(connect_timeout_seconds())
    tls_sock = tls_server_context.wrap_socket(sock, server_side=True)
    try:
        check_peer(tls_sock, tls_peer_policy)
    except PeerNotAllowed:
        tls_sock.close()
        raise
    logger.info(f"TLS from {ep}: {tls_sock.version()} {tls_sock.cipher()[0]} peer={peer_identity(tls_sock)}")
    tls_sock.setblocking(False)  # MessengerTCP drives reads and writes with select, see _tls_recv
    return tls_sock


class MessengerTCP(Messenger):
    GetLen = 0
    GetData = 1

    def __init__(
        self,
        sock: socket.socket | None,
        ep: str,
        initfn: Callable[[Messenger, str], None] | None = None,
        handlefn: Callable[[bytes, Messenger, str], None] | None = None,
        closefn: Callable[[Messenger, str], None] | None = None,
        startrecvthread: bool = False,
        *,
        msgkey: bytes | object | None = msgsock._PROCESS_KEY,
    ):
        if sock is None:
            # create socket and connect to server
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            # of form tcp://host:port
            assert ep.startswith("tcp://"), "Invalid endpoint for MessengerTCP, must start with tcp://"
            host, port = ep[6:].split(":")
            # a vanished peer (for example a deleted pod IP) blackholes SYNs rather than
            # refusing them; without a deadline the connect blocks for the kernel's retry
            # window and a client whose server died appears to hang forever
            sock.settimeout(connect_timeout_seconds())
            sock.connect((host, int(port)))
            enable_keepalive(sock)
            # the TLS handshake keeps the connect deadline: a server that stalls mid-handshake
            # would otherwise hang this client just as a blackholed connect did
            sock = wrap_client_socket(sock, host)
            if not isinstance(sock, ssl.SSLSocket):
                sock.settimeout(None)
            startrecvthread = True  # for client side, start recv thread
            logger.info(f"Client endpoint {sock.getsockname()} connected to server at {ep}", color="cyan")

        self.sock = sock
        # OpenSSL does not allow one connection to be read and written from two threads at
        # once, and the receive thread reads while callers and the heartbeat write. Every
        # OpenSSL call on a TLS socket therefore runs under this lock; the reader waits for
        # data with select on the file descriptor, which needs no lock.
        self._ssl_lock = threading.Lock()
        super().__init__(ep, initfn, handlefn, closefn, msgkey=msgkey)
        self.state = MessengerTCP.GetLen
        self.curmsg = bytearray()
        if startrecvthread:
            threading.Thread(target=self.recvthread, daemon=True).start()

    def _networkrecv(self):
        try:
            if isinstance(self.sock, ssl.SSLSocket):
                return self._tls_recv()
            return self.sock.recv(_RECEIVE_CHUNK_BYTES)
        except (OSError, ValueError) as e:
            logger.debug(f"Socket error on recv {e}")
            return b""  # indicate connection closed or error by returning empty bytes

    def _tls_recv(self) -> bytes:
        """Read from a TLS socket without ever overlapping a write on the same connection.

        The socket is non-blocking, so OpenSSL says when it needs the file descriptor
        (``SSLWantReadError``) and the wait happens in ``select`` with the lock released.
        A blocking read under the lock would stall writers, and ``select`` alone cannot
        see bytes OpenSSL has already pulled into its own buffer.
        """
        while True:
            want_write = False
            chunks: list[bytes] = []
            received = 0
            with self._ssl_lock:
                # one recv returns at most one 16 KB TLS record; draining every record OpenSSL can
                # hand over now keeps a multi-megabyte frame from costing a loop iteration per record
                while received < _RECEIVE_CHUNK_BYTES:
                    try:
                        chunk = self.sock.recv(_RECEIVE_CHUNK_BYTES - received)
                    except ssl.SSLWantReadError:
                        break
                    except ssl.SSLWantWriteError:
                        want_write = True
                        break
                    if not chunk:  # EOF: hand back what arrived first, the next call reports the close
                        if not chunks:
                            return b""
                        break
                    chunks.append(chunk)
                    received += len(chunk)
            if chunks:
                return b"".join(chunks) if len(chunks) > 1 else chunks[0]
            if self.closecalled:
                return b""
            if want_write:
                select.select([], [self.sock], [], _TLS_POLL_SECONDS)
            else:
                select.select([self.sock], [], [], _TLS_POLL_SECONDS)

    def _tls_send(self, message: list[bytes]) -> int:
        """Write a whole frame to a TLS socket under the lock, waiting for the descriptor without it."""
        data = b"".join(message)
        view = memoryview(data)
        while view:
            want_read = False
            with self._ssl_lock:
                try:
                    sent = self.sock.send(view)
                    view = view[sent:]
                    continue
                except ssl.SSLWantWriteError:
                    pass
                except ssl.SSLWantReadError:
                    want_read = True
            if self.closecalled:
                raise OSError("socket connection closed while sending message")
            if want_read:
                select.select([self.sock], [], [], _TLS_POLL_SECONDS)
            else:
                select.select([], [self.sock], [], _TLS_POLL_SECONDS)
        return len(data)

    def _ingestrecvdata(self, data: bytes):
        self.curmsg.extend(data)

    def _handlerecvbytes(self) -> tuple[bool, bool, bytes | None]:
        while True:
            if self.state == MessengerTCP.GetLen:
                if len(self.curmsg) < 4:
                    return True, False, None  # not enough data to get length yet
                self.msglen = int.from_bytes(self.curmsg[:4], "big")
                if self.msglen > _MAX_FRAME_BYTES:
                    logger.warning(
                        f"Received oversized frame length {self.msglen} from {self.ep} "
                        f"(max {_MAX_FRAME_BYTES}) -- closing connection"
                    )
                    return False, False, None  # reject before buffering to avoid unbounded memory growth
                logger.debug(f"Received message length from {self.ep}: {self.msglen}")
                del self.curmsg[:4]
                self.state = MessengerTCP.GetData
            elif self.state == MessengerTCP.GetData:
                if len(self.curmsg) < self.msglen:
                    return True, False, None  # not enough data to get full message yet
                msg = bytes(self.curmsg[: self.msglen])
                del self.curmsg[: self.msglen]
                self.state = MessengerTCP.GetLen
                return True, True, msg
            else:
                logger.warning(f"Invalid state {self.state} in MessengerTCP for {self.ep} -- closing connection")
                return False, False, None  # invalid state, close connection

    def _close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError as e:
            logger.debug(f"Socket error on shutdown {e}")
        try:
            self.sock.close()
        except OSError as e:
            logger.debug(f"Socket error on close {e}")

    def _sendmessage(self, message: list[bytes]) -> int | None:
        # insert 4 byte length header before message which is last element of message list
        msglen = sum(len(m) for m in message)
        logger.debug(f"Sending message to {self.ep} of length {msglen} plus header length 4 to indicate message length")
        message = [msglen.to_bytes(4, "big")] + message  # noqa: RUF005 vendored from microsoft/xavier, not refactored
        if isinstance(self.sock, ssl.SSLSocket):
            return self._tls_send(message)
        return msgsock.sendallmsg(self.sock, message)


def getMsgReqHandler(
    initfn: Callable[[Messenger, str], None] | None = None,
    handlefn: Callable[[bytes, Messenger, str], None] | None = None,
    closefn: Callable[[Messenger, str], None] | None = None,
):
    class MessageRequestHandler(socketserver.BaseRequestHandler):
        def __init__(self, *args, **kwdargs):
            self.msgr: MessengerTCP | None = None
            self.closefn = closefn
            super().__init__(*args, **kwdargs)

        def setup(self):
            # check if socket is unix or tcp
            sock: socket.socket = self.request
            if sock.family == socket.AF_UNIX:
                if self.client_address == "":
                    # generate a unique ep for this client based on its socket name
                    ucred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                    pid, uid, gid = struct.unpack("3i", ucred)
                    remoteaddr = f"{pid}:{uid}:{gid}"
                    ep = f"unix://{remoteaddr}"
                else:
                    ep = f"unix://{self.client_address}"  # a single value, make sure client binds to it
            elif sock.family == socket.AF_INET:
                # get ep from client address
                ep = f"tcp://{self.client_address[0]}:{self.client_address[1]}"
                enable_keepalive(sock)
                try:
                    sock = wrap_accepted_socket(sock, ep)
                except (ssl.SSLError, OSError) as error:
                    # an unauthenticated peer never reaches the message layer; a plain TCP probe
                    # (readiness checks, port scans) lands here too, so this is a warning, not a crash
                    logger.warning(f"Rejected connection from {ep}: TLS handshake failed ({error})", color="yellow")
                    self.msgr = None
                    return
            else:
                raise ValueError(f"Unsupported socket family for client connection: {sock.family}")
            # initfn handled in setup and closefn handled in finish
            self.msgr = MessengerTCP(sock, ep, None, handlefn, None)
            if initfn is not None:
                initfn(self.msgr, ep)

        def handle(self):
            if self.msgr is None:
                return  # the TLS handshake rejected this peer
            self.msgr.recvthread()  # handle gets called on separate thread for each client, so can block on recvthread

        def finish(self):
            if self.closefn is not None and self.msgr is not None:
                self.closefn(self.msgr, self.msgr.ep)
            if self.msgr is not None:
                self.msgr.close()

    return MessageRequestHandler


class MessageServerTCP(socketserver.ThreadingTCPServer):
    allow_reuse_address = True  # allow quick restart of server

    def __init__(
        self,
        host,
        port,
        initfn: Callable[[Messenger, str], None] | None = None,
        handlefn: Callable[[bytes, Messenger, str], None] | None = None,
        closefn: Callable[[Messenger, str], None] | None = None,
    ):
        self.host = host
        self.port = port
        super().__init__((host, port), getMsgReqHandler(initfn, handlefn, closefn))

    def isself(self, ep):
        protocol, addr = ep.split("://", 1)
        if protocol != "tcp":
            return False
        host, port = addr.split(":", 1)
        return msgsock.isselfip(host, int(port), self.port)
