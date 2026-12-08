"""The per-connection key exchange that protects Zenoh frames from the router and its other participants."""

from __future__ import annotations

import base64
import datetime as dt
import json

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from remoter import zenohauth
from tests.tls_fixtures import make_ca, write_identity

NAME = "xavier/overflow"
CONNID = "a1b2c3d4"


@pytest.fixture(scope="module")
def ca():
    return make_ca()


def _identity(tmp_path, name, ca) -> zenohauth.Identity:
    paths = write_identity(tmp_path / name, name, *ca)
    return zenohauth.Identity.from_files(paths["ca"], paths["cert"], paths["key"])


def test_both_sides_derive_the_same_fresh_key(tmp_path, ca):
    client, server = _identity(tmp_path, "robot", ca), _identity(tmp_path, "server", ca)
    hello = zenohauth.client_hello(client, NAME, CONNID)
    connid, reply, server_key = zenohauth.server_accept(server, NAME, hello.payload)
    client_key = zenohauth.client_finish(client, hello, NAME, CONNID, reply)
    assert connid == CONNID and client_key == server_key and len(client_key) == 32

    again = zenohauth.client_hello(client, NAME, CONNID)
    _, _, key2 = zenohauth.server_accept(server, NAME, again.payload)
    assert key2 != server_key  # every connection gets its own key


def test_a_client_from_another_ca_is_refused(tmp_path, ca):
    server = _identity(tmp_path, "server", ca)
    stranger = _identity(tmp_path, "stranger", make_ca("other-ca"))
    hello = zenohauth.client_hello(stranger, NAME, CONNID)
    with pytest.raises(zenohauth.HandshakeError, match="trusted CA"):
        zenohauth.server_accept(server, NAME, hello.payload)


def test_a_server_from_another_ca_is_refused(tmp_path, ca):
    client = _identity(tmp_path, "robot", ca)
    impostor = _identity(tmp_path, "impostor", make_ca("other-ca"))
    hello = zenohauth.client_hello(client, NAME, CONNID)
    # the impostor trusts the client's CA, so it accepts, but the client does not trust it
    impostor = zenohauth.Identity(client.cas, impostor.cert_pem, impostor.key)
    _, reply, _ = zenohauth.server_accept(impostor, NAME, hello.payload)
    with pytest.raises(zenohauth.HandshakeError, match="trusted CA"):
        zenohauth.client_finish(client, hello, NAME, CONNID, reply)


def test_a_hello_is_bound_to_its_server_name_and_key(tmp_path, ca):
    client, server = _identity(tmp_path, "robot", ca), _identity(tmp_path, "server", ca)
    hello = zenohauth.client_hello(client, NAME, CONNID)
    with pytest.raises(zenohauth.HandshakeError, match="signature"):
        zenohauth.server_accept(server, "xavier/other-server", hello.payload)

    fields = json.loads(hello.payload)
    fields["pub"] = base64.b64encode(bytes(32)).decode()  # someone swaps in their own key
    with pytest.raises(zenohauth.HandshakeError, match="signature"):
        zenohauth.server_accept(server, NAME, json.dumps(fields).encode())


def test_a_reply_signed_for_another_hello_is_refused(tmp_path, ca):
    client, server = _identity(tmp_path, "robot", ca), _identity(tmp_path, "server", ca)
    first = zenohauth.client_hello(client, NAME, CONNID)
    _, reply, _ = zenohauth.server_accept(server, NAME, first.payload)
    second = zenohauth.client_hello(client, NAME, CONNID)
    with pytest.raises(zenohauth.HandshakeError, match="signature"):
        zenohauth.client_finish(client, second, NAME, CONNID, reply)


def test_an_expired_certificate_is_refused(tmp_path, ca):
    ca_key, ca_cert = ca
    server = _identity(tmp_path, "server", ca)
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    expired = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "old")]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=2))
        .not_valid_after(now - dt.timedelta(days=1))
        .sign(ca_key, hashes.SHA256())
    )

    client = zenohauth.Identity(server.cas, expired.public_bytes(serialization.Encoding.PEM), key)
    hello = zenohauth.client_hello(client, NAME, CONNID)
    with pytest.raises(zenohauth.HandshakeError, match="not valid now"):
        zenohauth.server_accept(server, NAME, hello.payload)


@pytest.mark.parametrize(
    "payload",
    [b"{", b'{"v": 2}', b'{"v": 1}', b"{" + b" " * zenohauth.MAX_HELLO_BYTES + b"}", b'{"v": 1, "connid": "../x"}'],
)
def test_malformed_hellos_are_refused(tmp_path, ca, payload):
    server = _identity(tmp_path, "server", ca)
    with pytest.raises(zenohauth.HandshakeError):
        zenohauth.server_accept(server, NAME, payload)


def _namespaced(tmp_path, name, ca, namespace):
    paths = write_identity(tmp_path / f"{name}-{namespace}", name, *ca, namespace)
    return zenohauth.Identity.from_files(paths["ca"], paths["cert"], paths["key"])


def test_peers_from_another_namespace_are_refused_both_ways(tmp_path, ca, monkeypatch):
    monkeypatch.delenv("REMOTER_TLS_PEER_NAMESPACES", raising=False)
    server = _namespaced(tmp_path, "server", ca, "robots-a")
    same = _namespaced(tmp_path, "robot", ca, "robots-a")
    other = _namespaced(tmp_path, "robot", ca, "robots-b")

    hello = zenohauth.client_hello(same, NAME, CONNID)
    _, reply, key = zenohauth.server_accept(server, NAME, hello.payload)
    assert zenohauth.client_finish(same, hello, NAME, CONNID, reply) == key

    with pytest.raises(zenohauth.HandshakeError, match="namespace robots-b"):
        zenohauth.server_accept(server, NAME, zenohauth.client_hello(other, NAME, CONNID).payload)

    # a server in robots-a that would accept anyone still is not accepted by a robots-b client
    lenient = zenohauth.Identity(server.cas, server.cert_pem, server.key, None)
    hello = zenohauth.client_hello(other, NAME, CONNID)
    _, reply, _ = zenohauth.server_accept(lenient, NAME, hello.payload)
    with pytest.raises(zenohauth.HandshakeError, match="namespace robots-a"):
        zenohauth.client_finish(other, hello, NAME, CONNID, reply)


def test_listed_namespaces_are_accepted(tmp_path, ca, monkeypatch):
    monkeypatch.setenv("REMOTER_TLS_PEER_NAMESPACES", "robots-b")
    server = _namespaced(tmp_path, "server", ca, "robots-a")
    other = _namespaced(tmp_path, "robot", ca, "robots-b")
    zenohauth.server_accept(server, NAME, zenohauth.client_hello(other, NAME, CONNID).payload)
