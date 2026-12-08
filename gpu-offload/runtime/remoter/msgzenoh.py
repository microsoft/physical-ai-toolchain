"""Remoter connections over Zenoh, next to the TCP, UDP, and Unix transports.

A server is a Zenoh name instead of a host and port: ``zenoh://xavier/overflow-lab``.
Server and client each open an outbound Zenoh session to a router, so neither has
to be reachable from the other; only the router does. A connection is emulated
on top of publish/subscribe:

- the server declares a queryable ``<name>/@connect``; a client queries it with
  a fresh connection id, and the reply means the server is ready for it (no
  reply within the connect timeout is the equivalent of a refused TCP connect);
- client to server frames go on ``<name>/@conn/<id>/c``, server to client frames
  on ``<name>/@conn/<id>/s``; one Zenoh sample is one frame, reliable, in order,
  and blocking under congestion, so frames are never dropped;
- each side holds a liveliness token ``<name>/@live/<id>/c`` or ``.../s`` and
  watches the other's, so a side that vanishes (crash, lost link) closes the
  connection at once, not only after the heartbeat timeout;
- an empty sample is an orderly close.

Frames carry the same type byte and AES-GCM payload encryption as the other
transports (msgsock.Messenger). Zenoh's own TLS protects each link to a router
only; the router, and anyone it lets subscribe, sees what crosses it. So frames
are always encrypted end to end:

- with ``tls`` configured (:data:`identity`), each connection agrees on its own
  key in the connect query, signed with both sides' certificates (see
  :mod:`remoter.zenohauth`);
- otherwise with the process's ``REMOTER_KEY_FILE`` key (``encryption: true``).

With neither, connections are refused, unless ``REMOTER_ZENOH_ALLOW_PLAINTEXT=1``
is set for a trusted local setup. A connection id that is already connected is
refused, so no second party can attach to a live connection.

The session comes from the environment: ``REMOTER_ZENOH_CONFIG`` (a Zenoh JSON5
config file), else ``REMOTER_ZENOH_CONNECT`` (comma-separated router endpoints,
for example ``tcp/zenoh-router:7447``) in client mode, with
``REMOTER_ZENOH_TLS_DIR`` (ca.pem, cert.pem, key.pem) for ``tls/`` endpoints: the
router must present a certificate from ca.pem, and this side presents its own. ``eclipse-zenoh`` is an
optional dependency; nothing here is imported unless a ``zenoh://`` location is used.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

from . import msgsock, zenohauth
from .msgsock import Messenger, logger

SCHEME = "zenoh://"
CONFIG_ENV = "REMOTER_ZENOH_CONFIG"
CONNECT_ENV = "REMOTER_ZENOH_CONNECT"
TLS_DIR_ENV = "REMOTER_ZENOH_TLS_DIR"
CONNECT_TIMEOUT_ENV = "REMOTER_ZENOH_CONNECT_TIMEOUT_S"
DEFAULT_CONNECT_TIMEOUT_S = 10.0
_HANDSHAKE_RETRY_S = 0.2
ALLOW_PLAINTEXT_ENV = "REMOTER_ZENOH_ALLOW_PLAINTEXT"

# set by autoremote.configure_transport_security when the config enables tls
identity: zenohauth.Identity | None = None

_session: Any = None
_session_lock = threading.Lock()


def _zenoh() -> Any:
    try:
        import zenoh
    except ImportError as error:  # pragma: no cover - depends on the image
        raise RuntimeError("zenoh:// locations need the eclipse-zenoh package") from error
    return zenoh


def session_config() -> Any:
    """The Zenoh config this process opens its session with, from the environment."""
    zenoh = _zenoh()
    path = os.environ.get(CONFIG_ENV, "").strip()
    if path:
        return zenoh.Config.from_file(path)
    config = zenoh.Config()
    endpoints = [item.strip() for item in os.environ.get(CONNECT_ENV, "").split(",") if item.strip()]
    if endpoints:
        config.insert_json5("mode", '"client"')
        config.insert_json5("connect/endpoints", json.dumps(endpoints))
        config.insert_json5("scouting/multicast/enabled", "false")
    tls_dir = os.environ.get(TLS_DIR_ENV, "").strip()
    if tls_dir:
        tls = {
            "root_ca_certificate": os.path.join(tls_dir, "ca.pem"),
            "connect_certificate": os.path.join(tls_dir, "cert.pem"),
            "connect_private_key": os.path.join(tls_dir, "key.pem"),
            "enable_mtls": True,
        }
        config.insert_json5("transport/link/tls", json.dumps(tls))
    return config


def get_session() -> Any:
    """The process-wide Zenoh session, opened on first use."""
    global _session
    with _session_lock:
        if _session is None:
            _session = _zenoh().open(session_config())
            _close_at_exit()
            logger.info(f"Zenoh session {_session.info.zid()} open", color="cyan")
        return _session


def _close_at_exit() -> None:
    """Close the session when the interpreter exits.

    zenoh-python runs every Python callback on its own non-daemon thread, which lives
    until the subscriber or the session goes away, and Python joins non-daemon threads
    before it runs atexit handlers: with only atexit, the process never exits. The
    hook concurrent.futures uses to stop its workers runs before that join.
    """
    register = getattr(threading, "_register_atexit", None)
    if register is not None:
        try:
            register(close_session)
            return
        except RuntimeError:  # the interpreter is already shutting down
            pass
    atexit.register(close_session)


def close_session() -> None:
    global _session
    with _session_lock:
        session, _session = _session, None
    if session is not None:
        try:
            session.close()
        except Exception as error:
            logger.debug(f"Zenoh session close failed: {error}")


def set_session(session: Any) -> None:
    """Use an already opened session (tests, or an application that owns one)."""
    global _session
    with _session_lock:
        _session = session


def parse_location(loc: str) -> str:
    """The Zenoh name of a ``zenoh://name`` location."""
    if not loc.startswith(SCHEME):
        raise ValueError(f"not a zenoh location: {loc!r}")
    name = loc[len(SCHEME) :].strip("/")
    if not name or any(part in ("", "*", "**") or part.startswith("@") for part in name.split("/")):
        raise ValueError(f"invalid zenoh server name in {loc!r}")
    return name


def _require_protection(msgkey: Any) -> None:
    """Refuse to carry plaintext frames through a router unless explicitly allowed."""
    if identity is not None or msgkey is not None:
        return
    if os.environ.get(ALLOW_PLAINTEXT_ENV, "").strip() == "1":
        return
    raise ConnectionRefusedError(
        "zenoh:// frames cross a router, so they need tls (a per-connection key) or encryption: true; "
        f"set {ALLOW_PLAINTEXT_ENV}=1 only where the router and every participant are trusted"
    )


def connect_timeout_seconds() -> float:
    try:
        return float(os.environ.get(CONNECT_TIMEOUT_ENV, DEFAULT_CONNECT_TIMEOUT_S))
    except ValueError:
        return DEFAULT_CONNECT_TIMEOUT_S


class MessengerZenoh(Messenger):
    """One connection between a client and a server name, either side."""

    def __init__(
        self,
        ep: str,
        initfn: Callable[[Messenger, str], None] | None = None,
        handlefn: Callable[[bytes, Messenger, str], None] | None = None,
        closefn: Callable[[Messenger, str], None] | None = None,
        *,
        name: str | None = None,
        connid: str | None = None,
        startrecvthread: bool | None = None,
        session: Any = None,
        **kwargs: Any,
    ):
        """Client side: ``MessengerZenoh("zenoh://name", ...)`` connects. Server side: the
        server passes ``name`` and the client's ``connid`` and starts the receive loop itself."""
        self.session = session or get_session()
        self.isserver = connid is not None
        self.name = name or parse_location(ep)
        self.connid = connid or secrets.token_hex(8)
        mine, theirs = ("s", "c") if self.isserver else ("c", "s")
        base = f"{self.name}/@conn/{self.connid}"
        self._inbox: queue.Queue[bytes] = queue.Queue()
        self._pending: bytes | None = None
        self._entities: list[Any] = []
        self._peer_closed = False
        if not self.isserver and identity is None:
            _require_protection(kwargs.get("msgkey", msgsock.msgkey))
        zenoh = _zenoh()
        try:
            # subscribe before the connect handshake so no frame from the other side is missed
            self._entities.append(self.session.declare_subscriber(f"{base}/{theirs}", self._on_sample))
            self._publisher = self.session.declare_publisher(
                f"{base}/{mine}",
                congestion_control=zenoh.CongestionControl.BLOCK,
                reliability=zenoh.Reliability.RELIABLE,
                express=True,
            )
            self._entities.append(self._publisher)
            self._entities.append(self.session.liveliness().declare_token(f"{self.name}/@live/{self.connid}/{mine}"))
            if not self.isserver:
                key = self._handshake()
                if key is not None:
                    kwargs["msgkey"] = key
            # the other side's token: its disappearance closes the connection
            self._entities.append(
                self.session.liveliness().declare_subscriber(
                    f"{self.name}/@live/{self.connid}/{theirs}", self._on_liveliness, history=True
                )
            )
        except BaseException:
            self._undeclare()
            raise
        if not self.isserver:
            ep = f"{SCHEME}{self.name}"
        super().__init__(ep, initfn, handlefn, closefn, **kwargs)
        if startrecvthread if startrecvthread is not None else not self.isserver:
            threading.Thread(target=self.recvthread, daemon=True).start()
        if not self.isserver:
            logger.info(f"Client connection {self.connid} connected to server at {ep}", color="cyan")

    def _handshake(self) -> bytes | None:
        """Ask the server for this connection; returns the connection key when tls is configured."""
        # A query that matches no queryable this session knows of ends at once, without a
        # reply. Right after a session opens or a router restarts, the server's queryable
        # may not have reached this session yet, so ask again until the connect timeout.
        me = identity
        hello = zenohauth.client_hello(me, self.name, self.connid) if me is not None else None
        payload = hello.payload if hello is not None else self.connid.encode()
        timeout = connect_timeout_seconds()
        deadline = time.monotonic() + timeout
        while True:
            remaining = max(deadline - time.monotonic(), 0.1)
            replies = self.session.get(f"{self.name}/@connect", payload=payload, timeout=remaining)
            for reply in replies:
                if reply.ok is not None:
                    answer = reply.ok.payload.to_bytes()
                    if hello is None:
                        if answer == b"ok":
                            return None
                        raise ConnectionRefusedError(f"zenoh server {self.name} expects a tls handshake")
                    try:
                        return zenohauth.client_finish(me, hello, self.name, self.connid, answer)
                    except zenohauth.HandshakeError as error:
                        raise ConnectionRefusedError(
                            f"zenoh server {self.name} failed authentication: {error}"
                        ) from error
                if reply.err is not None:
                    raise ConnectionRefusedError(f"zenoh server {self.name} refused: {reply.err.payload.to_bytes()!r}")
            if time.monotonic() >= deadline:
                raise ConnectionRefusedError(f"no zenoh server answered as {self.name} within {timeout:g} s")
            time.sleep(min(_HANDSHAKE_RETRY_S, max(deadline - time.monotonic(), 0)))

    def _on_sample(self, sample: Any) -> None:
        self._inbox.put(sample.payload.to_bytes())

    def _on_liveliness(self, sample: Any) -> None:
        if sample.kind == _zenoh().SampleKind.DELETE:
            logger.info(f"Zenoh peer of {self.ep} is gone -- closing connection")
            self._peer_closed = True
            self._inbox.put(b"")

    def _networkrecv(self) -> bytes:
        return self._inbox.get()

    def _ingestrecvdata(self, data: bytes) -> None:
        self._pending = data

    def _handlerecvbytes(self) -> tuple[bool, bool, bytes | None]:
        frame, self._pending = self._pending, None
        if frame is None:
            return True, False, None
        return True, True, frame

    def _sendmessage(self, message: list[bytes]) -> int:
        frame = b"".join(message)
        self._publisher.put(frame)
        return len(frame)

    def _undeclare(self) -> None:
        for entity in reversed(self._entities):
            try:
                entity.undeclare()
            except Exception as error:
                logger.debug(f"Zenoh undeclare failed: {error}")
        self._entities = []

    def _close(self) -> None:
        if not self._peer_closed:
            try:
                self._publisher.put(b"")  # orderly close
            except Exception as error:
                logger.debug(f"Zenoh close notice to {self.ep} failed: {error}")
        self._undeclare()
        self._inbox.put(b"")  # wake our own receive loop


class MessageServerZenoh:
    """Serve a remoter under a Zenoh name; the counterpart of MessageServerTCP."""

    def __init__(
        self,
        name: str,
        initfn: Callable[[Messenger, str], None] | None = None,
        handlefn: Callable[[bytes, Messenger, str], None] | None = None,
        closefn: Callable[[Messenger, str], None] | None = None,
        *,
        session: Any = None,
    ):
        self.name = parse_location(f"{SCHEME}{name}") if not name.startswith(SCHEME) else parse_location(name)
        self.initfn, self.handlefn, self.closefn = initfn, handlefn, closefn
        self.session = session
        self._stopped = threading.Event()
        self._queryables: list[Any] = []
        self._connids: set[str] = set()
        self.identity: zenohauth.Identity | None = None
        self._connids_lock = threading.Lock()

    @property
    def location(self) -> str:
        return f"{SCHEME}{self.name}"

    def start(self) -> None:
        self.identity = identity  # the tls identity in force when the server starts
        if self.identity is None:
            _require_protection(msgsock.msgkey)
        self.session = self.session or get_session()
        self._queryables.append(self.session.declare_queryable(f"{self.name}/@connect", self._on_connect))
        self._queryables.append(self.session.declare_queryable(f"{self.name}/@ping", self._on_ping))
        logger.info(f"Zenoh server listening as {self.location}", color="cyan")

    def serve_forever(self) -> None:
        if not self._queryables:
            self.start()
        self._stopped.wait()

    def shutdown(self) -> None:
        for queryable in self._queryables:
            try:
                queryable.undeclare()
            except Exception as error:
                logger.debug(f"Zenoh undeclare failed: {error}")
        self._queryables = []
        self._stopped.set()

    def _on_ping(self, query: Any) -> None:
        query.reply(query.key_expr, b"pong")

    def _on_connect(self, query: Any) -> None:
        payload = query.payload.to_bytes() if query.payload is not None else b""
        me = self.identity
        extra: dict[str, Any] = {}
        reply = b"ok"
        if me is not None:
            if not zenohauth.is_hello(payload):
                query.reply_err(b"this server requires a tls handshake")
                return
            try:
                connid, reply, extra["msgkey"] = zenohauth.server_accept(me, self.name, payload)
            except zenohauth.HandshakeError as error:
                logger.warning(f"Zenoh connection to {self.location} refused: {error}")
                query.reply_err(f"authentication failed: {error}".encode())
                return
        else:
            if zenohauth.is_hello(payload):
                query.reply_err(b"this server has no tls identity; configure tls on both sides")
                return
            connid = payload.decode(errors="replace")
            if not connid.isalnum() or len(connid) > 64:
                query.reply_err(b"invalid connection id")
                return
        with self._connids_lock:
            if connid in self._connids:
                logger.warning(f"Zenoh connection id {connid} is already connected on {self.location}; refused")
                query.reply_err(b"connection id in use")
                return
            self._connids.add(connid)
        ep = f"{self.location}/{connid}"
        try:
            msgr = MessengerZenoh(
                ep, None, self.handlefn, None, name=self.name, connid=connid, session=self.session, **extra
            )
        except Exception as error:
            self._release(connid)
            logger.error(f"Zenoh connection {connid} failed: {error}")
            query.reply_err(str(error).encode())
            return
        if self.initfn is not None:
            self.initfn(msgr, ep)
        query.reply(query.key_expr, reply)
        threading.Thread(target=self._serve, args=(msgr, ep), daemon=True).start()
        logger.info(f"Zenoh connection {connid} accepted on {self.location}", color="cyan")

    def _release(self, connid: str) -> None:
        with self._connids_lock:
            self._connids.discard(connid)

    def _serve(self, msgr: MessengerZenoh, ep: str) -> None:
        try:
            msgr.recvthread()
        finally:
            try:
                if self.closefn is not None:
                    self.closefn(msgr, ep)
                msgr.close()
            finally:
                self._release(msgr.connid)

    def isself(self, ep: str) -> bool:
        return ep.startswith(SCHEME) and ep[len(SCHEME) :].strip("/") == self.name


def ping(name: str, timeout: float = 5.0) -> bool:
    """Whether a server answers as ``name`` (a readiness probe that opens no connection)."""
    session = get_session()
    for reply in session.get(f"{parse_location(f'{SCHEME}{name}')}/@ping", timeout=timeout):
        if reply.ok is not None:
            return True
    return False
