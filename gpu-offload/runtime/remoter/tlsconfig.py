"""Mutual TLS for the TCP transport.

Configured by the top-level ``tls`` setting of ``remote.yaml``. ``tls: true``
reads the certificate paths from ``REMOTER_TLS_CA``, ``REMOTER_TLS_CERT``, and
``REMOTER_TLS_KEY``, the way ``encryption: true`` reads ``REMOTER_KEY_FILE``; a
mapping names them inline (``ca``, ``cert``, ``key``, ``verify_hostname``).

Every process uses the same certificate as server and as client, and both ends
verify the peer's chain against ``ca``. One authority may serve a whole cluster,
so a chain alone is not enough: certificates name their Kubernetes namespace in
a URI SAN (``spiffe://xavier.offload/ns/<namespace>/...``, added by the
controller and by ``issue_tls_identity.sh --workload-namespace``), and a peer is
accepted only from this identity's own namespace, or from those listed in
``REMOTER_TLS_PEER_NAMESPACES`` (comma-separated; ``*`` accepts any). Two
identities that name no namespace accept each other. Hostname verification is
off by default because peers are addressed by pod or host IP; turn it on when
servers have stable names in their certificates. TLS 1.3 is the minimum. Once
TLS is on, the AES-GCM message layer with the shared key is redundant and stays
off unless ``encryption: true`` is set explicitly. Zenoh connections, which
cross a router, still encrypt every frame: with a key each connection agrees on
using this same certificate (see :mod:`remoter.zenohauth`).
"""

from __future__ import annotations

import os
import ssl
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from cryptography import x509

TLS_CA_ENV = "REMOTER_TLS_CA"
TLS_CERT_ENV = "REMOTER_TLS_CERT"
TLS_KEY_ENV = "REMOTER_TLS_KEY"
_PATH_KEYS = {"ca": TLS_CA_ENV, "cert": TLS_CERT_ENV, "key": TLS_KEY_ENV}
_ALLOWED_KEYS = set(_PATH_KEYS) | {"verify_hostname"}
PEER_NAMESPACES_ENV = "REMOTER_TLS_PEER_NAMESPACES"
NAMESPACE_URI_PREFIX = "spiffe://xavier.offload/ns/"


class PeerNotAllowed(ssl.SSLError):
    """A peer with a valid certificate from another namespace than this identity accepts."""


def namespace_from_uris(uris: Iterable[str]) -> str | None:
    """The namespace a certificate's URI SANs name, or None."""
    for uri in uris:
        if uri.startswith(NAMESPACE_URI_PREFIX):
            namespace = uri[len(NAMESPACE_URI_PREFIX) :].split("/", 1)[0]
            if namespace:
                return namespace
    return None


def certificate_namespace(cert: x509.Certificate) -> str | None:
    try:
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return None
    return namespace_from_uris(names.get_values_for_type(x509.UniformResourceIdentifier))


@dataclass(frozen=True)
class PeerPolicy:
    """Which namespaces' peers this identity talks to."""

    namespace: str | None  # this identity's own
    extra: frozenset[str] = frozenset()
    any_namespace: bool = False

    @classmethod
    def for_certificate(cls, cert: x509.Certificate) -> PeerPolicy:
        raw = os.environ.get(PEER_NAMESPACES_ENV, "")
        names = frozenset(item.strip() for item in raw.split(",") if item.strip())
        return cls(certificate_namespace(cert), names - {"*"}, "*" in names)

    def check(self, peer_namespace: str | None, peer: str = "peer") -> None:
        if self.any_namespace or peer_namespace == self.namespace or peer_namespace in self.extra:
            return
        accepted = sorted(self.extra | {self.namespace or "(none)"})
        raise PeerNotAllowed(
            f"{peer} certificate names namespace {peer_namespace or '(none)'}; this identity accepts "
            f"{', '.join(accepted)} ({PEER_NAMESPACES_ENV} adds more)"
        )


@dataclass(frozen=True)
class TLSSettings:
    ca: str
    cert: str
    key: str
    verify_hostname: bool = False


def load_tls_settings(cfg: dict[str, Any]) -> TLSSettings | None:
    """Return the TLS settings the config asks for, or None when TLS is off."""
    raw = cfg.get("tls", False)
    if raw is False or raw is None:
        return None
    if raw is True:
        values: dict[str, Any] = {}
    elif isinstance(raw, dict):
        unknown = set(raw) - _ALLOWED_KEYS
        if unknown:
            raise ValueError(f"tls has unknown keys {sorted(unknown)}; allowed: {sorted(_ALLOWED_KEYS)}")
        if raw.get("enabled") is False:
            return None
        values = dict(raw)
    else:
        raise ValueError("tls must be a boolean or a mapping with ca, cert, key, and verify_hostname")
    paths: dict[str, str] = {}
    for name, env_name in _PATH_KEYS.items():
        value = values.get(name) or os.environ.get(env_name)
        if not value or not isinstance(value, str):
            raise RuntimeError(f"tls requires {name!r} in the tls mapping or {env_name} in the environment")
        if not os.path.isfile(value):
            raise FileNotFoundError(f"tls {name} file not found: {value}")
        paths[name] = value
    verify_hostname = values.get("verify_hostname", False)
    if not isinstance(verify_hostname, bool):
        raise ValueError("tls.verify_hostname must be a boolean")
    return TLSSettings(paths["ca"], paths["cert"], paths["key"], verify_hostname)


def _base_context(purpose: ssl.Purpose, settings: TLSSettings) -> ssl.SSLContext:
    context = ssl.create_default_context(purpose, cafile=settings.ca)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(settings.cert, settings.key)
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def server_context(settings: TLSSettings) -> ssl.SSLContext:
    """Accept only clients that present a certificate chaining to ``ca``."""
    return _base_context(ssl.Purpose.CLIENT_AUTH, settings)


def client_context(settings: TLSSettings) -> ssl.SSLContext:
    """Connect only to servers whose certificate chains to ``ca``; present our own."""
    context = _base_context(ssl.Purpose.SERVER_AUTH, settings)
    context.check_hostname = settings.verify_hostname
    return context


def peer_policy(settings: TLSSettings) -> PeerPolicy:
    with open(settings.cert, "rb") as file:
        return PeerPolicy.for_certificate(x509.load_pem_x509_certificate(file.read()))


def check_peer(sock: Any, policy: PeerPolicy | None) -> None:
    """Refuse a verified peer from a namespace ``policy`` does not accept."""
    if policy is None:
        return
    cert = sock.getpeercert() or {}
    uris = [value for kind, value in cert.get("subjectAltName", ()) if kind == "URI"]
    policy.check(namespace_from_uris(uris), f"peer {peer_identity(sock) or ''}".strip())


def peer_identity(sock: Any) -> str | None:
    """Common name of the verified peer certificate, for logs."""
    getpeercert = getattr(sock, "getpeercert", None)
    if getpeercert is None:
        return None
    try:
        cert = getpeercert()
    except (ValueError, OSError):
        return None
    if not cert:
        return None
    for rdn in cert.get("subject", ()):
        for key, value in rdn:
            if key == "commonName":
                return str(value)
    return None
