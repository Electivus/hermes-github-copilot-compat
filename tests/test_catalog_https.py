"""The /models deadline and a client's close stop a read over HTTPS, the only scheme Copilot's hosts take.

The peer is a loopback HTTPS server whose certificate the client verifies against a CA made for the test. It
answers a valid catalog a few bytes at a time, so the read keeps making progress past the deadline.
"""

from __future__ import annotations

import datetime
import importlib
import ipaddress
import json
import socket
import ssl
import threading
import time

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from catalogs import sample_catalog
from conftest import FAKE_PAT

session_module = importlib.import_module("copilot_compat.session")
catalog_module = importlib.import_module("copilot_compat.catalog")

SAMPLE_LEVELS = ("low", "medium", "high", "xhigh", "max")
DEADLINE = 0.5
TRICKLE_SECONDS = 3.0


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _certificates(directory) -> tuple[str, str, str]:
    """A CA file for the client, and a certificate for 127.0.0.1 it signed with its key, for the server."""
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key, leaf_key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "copilot-compat test CA")])
    ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True
        )
        .add_extension(ca_ski, critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")]))
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    ca_file, cert_file, key_file = directory / "ca.pem", directory / "leaf.pem", directory / "leaf.key"
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return str(ca_file), str(cert_file), str(key_file)


class SlowHttpsPeer:
    """Answers each connection with a valid catalog spread over ``TRICKLE_SECONDS``, or, with ``handshake``
    False, never starts TLS at all. ``release`` ends every connection."""

    def __init__(self, cert_file: str, key_file: str, *, handshake: bool = True) -> None:
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(cert_file, key_file)
        self._handshake = handshake
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self.release = threading.Event()
        self.connections = 0
        self.requests = 0
        self._threads = [threading.Thread(target=self._accept, daemon=True)]
        self._threads[0].start()

    @property
    def base_url(self) -> str:
        return f"https://127.0.0.1:{self.port}"

    def close(self) -> None:
        self.release.set()
        self._listener.close()
        for thread in self._threads:
            thread.join(5)

    def _accept(self) -> None:
        while not self.release.is_set():
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            thread = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            self._threads.append(thread)
            thread.start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            if not self._handshake:
                self.release.wait(10)
                return
            with self._context.wrap_socket(conn, server_side=True) as tls:
                request = b""
                while b"\r\n\r\n" not in request:
                    data = tls.recv(4096)
                    if not data:
                        return
                    request += data
                self.requests += 1
                body = json.dumps(sample_catalog()).encode()
                tls.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                )
                pieces = 30
                step = -(-len(body) // pieces)
                for start in range(0, len(body), step):
                    if self.release.wait(TRICKLE_SECONDS / pieces):
                        return
                    tls.sendall(body[start : start + step])
        except OSError:
            pass
        finally:
            conn.close()


@pytest.fixture
def certificates(tmp_path, monkeypatch):
    ca_file, cert_file, key_file = _certificates(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", ca_file)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(session_module, "CATALOG_DEADLINE_SECONDS", DEADLINE, raising=False)
    return cert_file, key_file


@pytest.fixture
def peer(certificates):
    built: list[SlowHttpsPeer] = []

    def build(**kwargs) -> SlowHttpsPeer:
        item = SlowHttpsPeer(*certificates, **kwargs)
        built.append(item)
        return item

    yield build
    for item in built:
        item.close()


def session_for(peer: SlowHttpsPeer, clock: Clock, *, held: bool):
    catalogs = session_module.CatalogStore(clock)
    if held:
        catalogs.put(catalog_module.parse_catalog(sample_catalog()))
        clock.now += session_module.CATALOG_TTL_SECONDS
    return session_module.CompatSession(peer.base_url, lambda: FAKE_PAT, catalogs=catalogs), catalogs


def renewal(catalogs) -> threading.Thread:
    thread = catalogs._renewal
    assert thread is not None, "no renewal started"
    return thread


def test_the_peer_serves_a_verified_catalog_when_given_the_time(peer, monkeypatch):
    monkeypatch.setattr(session_module, "CATALOG_DEADLINE_SECONDS", TRICKLE_SECONDS + 5, raising=False)
    session, _ = session_for(peer(), Clock(), held=False)

    assert session.catalog().efforts("claude-haiku-5.5") == SAMPLE_LEVELS


def test_a_first_read_past_its_deadline_is_refused_and_retried_thirty_seconds_later(peer):
    clock = Clock()
    server = peer()
    session, catalogs = session_for(server, clock, held=False)

    started = time.monotonic()
    answer = session.catalog()
    elapsed = time.monotonic() - started

    assert server.requests == 1
    assert elapsed < DEADLINE + 1, f"the read took {elapsed:.2f} s against a {DEADLINE} s deadline"
    assert answer.efforts("claude-haiku-5.5") == ()
    clock.now += session_module.CATALOG_RETRY_SECONDS - 1
    assert not catalogs.due()
    clock.now += 1
    assert catalogs.due()


def test_a_renewal_past_its_deadline_is_stopped_and_keeps_the_old_catalog(peer):
    clock = Clock()
    server = peer()
    session, catalogs = session_for(server, clock, held=True)

    started = time.monotonic()
    assert session.catalog().efforts("claude-haiku-5.5") == SAMPLE_LEVELS
    thread = renewal(catalogs)
    thread.join(DEADLINE + 1)
    elapsed = time.monotonic() - started

    assert not thread.is_alive(), f"the renewal still ran {elapsed:.2f} s in, against a {DEADLINE} s deadline"
    assert server.requests == 1
    assert catalogs.latest().efforts("claude-haiku-5.5") == SAMPLE_LEVELS
    clock.now += session_module.CATALOG_RETRY_SECONDS - 1
    assert not catalogs.due()
    clock.now += 1
    assert catalogs.due()


@pytest.mark.parametrize("handshake", [True, False], ids=["reading", "handshaking"])
def test_closing_the_session_stops_its_renewal_at_once(peer, monkeypatch, handshake):
    monkeypatch.setattr(session_module, "CATALOG_DEADLINE_SECONDS", 30.0, raising=False)
    clock = Clock()
    server = peer(handshake=handshake)
    session, catalogs = session_for(server, clock, held=True)
    session.catalog()
    thread = renewal(catalogs)
    end = time.monotonic() + 5
    while (server.requests if handshake else server.connections) == 0 and time.monotonic() < end:
        time.sleep(0.02)
    time.sleep(0.2)

    session.close()
    thread.join(0.2)

    assert not thread.is_alive(), "the renewal kept reading 0.2 s after close()"
    assert catalogs.latest().efforts("claude-haiku-5.5") == SAMPLE_LEVELS
    assert catalogs.due()
