"""Load the plugin as a package, and give every test a fake Copilot and an environment with no real credentials.

``copilot_compat`` is the plugin without its ``__init__`` (which registers the provider in Hermes), so the
offline tests need no Hermes. The Hermes tests load the whole plugin and run only when ``HERMES_AGENT_SRC``
points at a Hermes checkout.
"""

from __future__ import annotations

import importlib
import os
import socket
import sys
import types
from pathlib import Path

import httpx
import openai
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() not in (ROOT, ROOT.parent)]
sys.path.insert(0, str(Path(__file__).resolve().parent))

PACKAGE = "copilot_compat"
FAKE_RAW_TOKEN = "gho_fake-github-token-for-tests"
FAKE_PAT = "github_pat_fake-token-for-tests"

HERMES_SRC = os.environ.get("HERMES_AGENT_SRC", "")


def load_package() -> types.ModuleType:
    if PACKAGE in sys.modules:
        return sys.modules[PACKAGE]
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(ROOT)]
    sys.modules[PACKAGE] = package
    return package


load_package()

from fake_copilot import FakeCopilot  # noqa: E402

credentials = importlib.import_module(f"{PACKAGE}.credentials")
session_module = importlib.import_module(f"{PACKAGE}.session")
wire = importlib.import_module(f"{PACKAGE}.wire")


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    for name in (*credentials.ENV_VARS, "COPILOT_COMPAT_BASE_URL", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                 "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    # Not ~/.hermes of that HOME: Hermes refuses, under pytest, to write the auth store found there.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    monkeypatch.setattr(session_module, "TEST_HOSTS", LOOPBACK, raising=False)


LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    """A test reaches the fake Copilot and nothing else: a name or address off the loopback fails at once."""
    real_connect, real_getaddrinfo = socket.socket.connect, socket.getaddrinfo

    def connect(sock, address):
        if isinstance(address, tuple) and address[0] not in LOOPBACK:
            raise OSError(f"a test tried to reach {address[0]}")
        return real_connect(sock, address)

    def getaddrinfo(host, *args, **kwargs):
        if host not in LOOPBACK and host is not None:
            raise socket.gaierror(f"a test tried to resolve {host}")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.fixture
def fake():
    server = FakeCopilot().start()
    yield server
    server.stop()


class Harness:
    """A session, its transport and an OpenAI client that all talk to one fake Copilot."""

    def __init__(self, fake: FakeCopilot, raw_token: str = FAKE_RAW_TOKEN, clock=None, hermes_key: str | None = None):
        self.fake = fake
        self.exchange = credentials.TokenExchange(f"{fake.base_url}/copilot_internal/v2/token")
        self.catalogs = session_module.CatalogStore(clock) if clock else session_module.CatalogStore()
        self.session = session_module.CompatSession(
            fake.base_url, lambda: raw_token, exchange=self.exchange, catalogs=self.catalogs
        )
        self.transport = wire.CompatTransport(self.session)
        self.http = httpx.Client(transport=self.transport, timeout=httpx.Timeout(10.0, connect=5.0))
        # Hermes builds the client's headers from the key it picked, which may not be the token the session sends.
        self.client = openai.OpenAI(
            api_key=raw_token,
            base_url=fake.base_url,
            http_client=self.http,
            max_retries=0,
            default_headers=credentials.editor_headers(hermes_key or raw_token),
        )

    def close(self) -> None:
        self.client.close()


@pytest.fixture
def harness(fake):
    built: list[Harness] = []

    def build(catalog=None, **kwargs) -> Harness:
        if catalog is not None:
            fake.scenario.catalog = catalog
        item = Harness(fake, **kwargs)
        built.append(item)
        return item

    yield build
    for item in built:
        item.close()
