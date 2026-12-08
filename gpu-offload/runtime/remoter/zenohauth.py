"""End-to-end keys for Zenoh connections, authenticated with the TLS identity.

A Zenoh router forwards every frame, so it, and anyone the router lets subscribe
to a connection's key expressions, sees frames unless they are encrypted end to
end. Zenoh's own TLS only protects each link to the router. When ``tls`` is
configured, each connection therefore agrees on its own AES-GCM key:

- the client's connect query carries an ephemeral X25519 public key, its
  certificate, and a signature by the certificate's key over the server name,
  connection id, and its public key;
- the server checks that the certificate was issued by a CA in its bundle and
  that the signature holds, and replies with its own ephemeral public key,
  certificate, and a signature over both public keys;
- both sides derive the connection key from the X25519 secret with HKDF.

Only holders of a certificate from the CA can connect or answer, frames are
confidential and authenticated end to end, and keys are new for every
connection. Certificates are checked the way the TCP transport checks them
when hostname verification is off: issued by the CA, within their validity, and
from a namespace this identity accepts (``tlsconfig.PeerPolicy``).
"""

from __future__ import annotations

import base64
import datetime as dt
import json
from dataclasses import dataclass
from typing import Any

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa, x25519
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .tlsconfig import PeerNotAllowed, PeerPolicy, certificate_namespace

VERSION = 1
_LABEL = b"remoter-zenoh-v1"
MAX_HELLO_BYTES = 16 * 1024  # a certificate and two short fields; anything larger is not a hello


class HandshakeError(Exception):
    """The peer's hello or reply cannot be trusted."""


@dataclass(frozen=True)
class Identity:
    """This process's certificate and key, and the CAs it accepts peers from."""

    cas: tuple[x509.Certificate, ...]
    cert_pem: bytes
    key: Any
    # the peer namespaces accepted (tlsconfig.PeerPolicy); None checks only the CA
    policy: PeerPolicy | None = None

    @classmethod
    def from_files(cls, ca: str, cert: str, key: str) -> Identity:
        with open(ca, "rb") as file:
            cas = tuple(x509.load_pem_x509_certificates(file.read()))
        with open(cert, "rb") as file:
            cert_pem = file.read()
        with open(key, "rb") as file:
            private_key = serialization.load_pem_private_key(file.read(), password=None)
        cert = x509.load_pem_x509_certificate(cert_pem)  # fail now, not on the first connection
        return cls(cas, cert_pem, private_key, PeerPolicy.for_certificate(cert))


def _sign(key: Any, data: bytes) -> bytes:
    if isinstance(key, ec.EllipticCurvePrivateKey):
        return key.sign(data, ec.ECDSA(hashes.SHA256()))
    if isinstance(key, ed25519.Ed25519PrivateKey):
        return key.sign(data)
    if isinstance(key, rsa.RSAPrivateKey):
        return key.sign(data, padding.PSS(padding.MGF1(hashes.SHA256()), padding.PSS.MAX_LENGTH), hashes.SHA256())
    raise HandshakeError(f"unsupported key type {type(key).__name__}")


def _verify(public_key: Any, signature: bytes, data: bytes) -> None:
    try:
        if isinstance(public_key, ec.EllipticCurvePublicKey):
            public_key.verify(signature, data, ec.ECDSA(hashes.SHA256()))
        elif isinstance(public_key, ed25519.Ed25519PublicKey):
            public_key.verify(signature, data)
        elif isinstance(public_key, rsa.RSAPublicKey):
            public_key.verify(
                signature, data, padding.PSS(padding.MGF1(hashes.SHA256()), padding.PSS.MAX_LENGTH), hashes.SHA256()
            )
        else:
            raise HandshakeError(f"unsupported certificate key type {type(public_key).__name__}")
    except InvalidSignature as error:
        raise HandshakeError("signature does not match the certificate") from error


def _trusted_certificate(identity: Identity, cert_pem: bytes) -> x509.Certificate:
    try:
        cert = x509.load_pem_x509_certificate(cert_pem)
    except ValueError as error:
        raise HandshakeError("peer certificate is not a PEM certificate") from error
    now = dt.datetime.now(dt.UTC)
    if not cert.not_valid_before_utc <= now <= cert.not_valid_after_utc:
        raise HandshakeError("peer certificate is not valid now")
    for ca in identity.cas:
        if not ca.not_valid_before_utc <= now <= ca.not_valid_after_utc:
            continue
        try:
            cert.verify_directly_issued_by(ca)
        except (ValueError, TypeError, InvalidSignature):
            continue
        if identity.policy is not None:
            try:
                identity.policy.check(certificate_namespace(cert))
            except PeerNotAllowed as error:
                raise HandshakeError(str(error)) from error
        return cert
    raise HandshakeError("peer certificate was not issued by a trusted CA")


def _transcript(role: bytes, name: str, connid: str, *public_keys: bytes) -> bytes:
    return b"|".join((_LABEL, role, name.encode(), connid.encode(), *public_keys))


def _encode(fields: dict[str, Any]) -> bytes:
    return json.dumps(
        {k: base64.b64encode(v).decode() if isinstance(v, bytes) else v for k, v in fields.items()}
    ).encode()


def _decode(payload: bytes, binary: tuple[str, ...]) -> dict[str, Any]:
    if len(payload) > MAX_HELLO_BYTES:
        raise HandshakeError("handshake message too large")
    try:
        fields = json.loads(payload)
        if not isinstance(fields, dict) or fields.get("v") != VERSION:
            raise HandshakeError("unsupported handshake version")
        return {k: base64.b64decode(fields[k], validate=True) if k in binary else fields[k] for k in fields}
    except (ValueError, KeyError, TypeError) as error:
        raise HandshakeError("malformed handshake message") from error


def _public_bytes(key: x25519.X25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _derive(private: x25519.X25519PrivateKey, peer_public: bytes, name: str, connid: str, c_pub: bytes, s_pub: bytes):
    try:
        shared = private.exchange(x25519.X25519PublicKey.from_public_bytes(peer_public))
    except ValueError as error:
        raise HandshakeError("bad ephemeral public key") from error
    info = _transcript(b"key", name, connid, c_pub, s_pub)
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(shared)


@dataclass
class ClientHello:
    payload: bytes
    _private: x25519.X25519PrivateKey
    _public: bytes


def client_hello(identity: Identity, name: str, connid: str) -> ClientHello:
    private = x25519.X25519PrivateKey.generate()
    public = _public_bytes(private)
    signature = _sign(identity.key, _transcript(b"client", name, connid, public))
    payload = _encode({"v": VERSION, "connid": connid, "pub": public, "cert": identity.cert_pem, "sig": signature})
    return ClientHello(payload, private, public)


def is_hello(payload: bytes) -> bool:
    """Whether a connect payload is a hello rather than a bare connection id."""
    return payload[:1] == b"{"


def server_accept(identity: Identity, name: str, payload: bytes) -> tuple[str, bytes, bytes]:
    """Check a client hello; return its connection id, the reply to send, and the connection key."""
    hello = _decode(payload, ("pub", "cert", "sig"))
    connid = hello.get("connid")
    if not isinstance(connid, str) or not connid.isalnum() or len(connid) > 64:
        raise HandshakeError("invalid connection id")
    cert = _trusted_certificate(identity, hello["cert"])
    _verify(cert.public_key(), hello["sig"], _transcript(b"client", name, connid, hello["pub"]))
    private = x25519.X25519PrivateKey.generate()
    public = _public_bytes(private)
    key = _derive(private, hello["pub"], name, connid, hello["pub"], public)
    signature = _sign(identity.key, _transcript(b"server", name, connid, hello["pub"], public))
    reply = _encode({"v": VERSION, "pub": public, "cert": identity.cert_pem, "sig": signature})
    return connid, reply, key


def client_finish(identity: Identity, hello: ClientHello, name: str, connid: str, reply: bytes) -> bytes:
    """Check the server's reply to ``hello``; return the connection key."""
    answer = _decode(reply, ("pub", "cert", "sig"))
    cert = _trusted_certificate(identity, answer["cert"])
    _verify(cert.public_key(), answer["sig"], _transcript(b"server", name, connid, hello._public, answer["pub"]))
    return _derive(hello._private, answer["pub"], name, connid, hello._public, answer["pub"])
