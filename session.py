"""One client's view of Copilot: the endpoint, the API token and the catalog.

The catalog is read from ``/models`` and kept in a process-wide store, because Hermes asks about a model
(its transport, its levels, its context size) from hooks that hold no client.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from dataclasses import dataclass
from collections.abc import Callable
from urllib.parse import urlsplit

import httpx

from .catalog import Catalog, parse_catalog
from .credentials import ApiToken, TokenExchange, editor_headers

DEFAULT_BASE_URL = "https://api.githubcopilot.com"
MODELS_API_VERSION = "2026-06-01"
CATALOG_TTL_SECONDS = 300.0
CATALOG_RETRY_SECONDS = 30.0
# The whole /models read, not each of its operations: a read still running then is stopped.
CATALOG_DEADLINE_SECONDS = 5.0
# Copilot's public endpoint and the per-plan ones the token exchange names (``endpoints.api``).
COPILOT_API_HOSTS = frozenset(
    {
        "api.githubcopilot.com",
        "api.individual.githubcopilot.com",
        "api.business.githubcopilot.com",
        "api.enterprise.githubcopilot.com",
    }
)
# Hosts the tests serve a fake Copilot on. Empty outside the tests: no setting widens it.
TEST_HOSTS: frozenset[str] = frozenset()

logger = logging.getLogger(__name__)


class CatalogError(Exception):
    pass


class UntrustedEndpoint(ValueError):
    """A Copilot endpoint outside ``COPILOT_API_HOSTS``. Nothing is sent to it, the GitHub token least of all."""


@dataclass(frozen=True)
class Origin:
    """An API origin: HTTPS on one of Copilot's API hosts."""

    scheme: str
    host: str
    port: int | None

    @property
    def http_base(self) -> str:
        return f"{self.scheme}://{self._netloc}"

    @property
    def ws_base(self) -> str:
        return f"{'wss' if self.scheme == 'https' else 'ws'}://{self._netloc}"

    @property
    def _netloc(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}" if self.port else host


def parse_origin(url: str) -> Origin:
    """The origin of ``url`` when it is one of Copilot's API hosts over HTTPS. Raises ``UntrustedEndpoint``."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().rstrip(".")
    try:
        port = parts.port
    except ValueError:
        raise UntrustedEndpoint("The Copilot endpoint has an invalid port") from None
    if host in TEST_HOSTS and parts.scheme in ("http", "https"):
        return Origin(parts.scheme, host, port)
    if parts.scheme != "https" or host not in COPILOT_API_HOSTS:
        raise UntrustedEndpoint(
            f"The Copilot token is sent only to {', '.join(sorted(COPILOT_API_HOSTS))} over HTTPS, "
            f"so {host or 'an address without a host'} is refused"
        )
    return Origin(parts.scheme, host, port)


class CatalogStore:
    """The latest catalog read in this process, and the one read that renews it in the background."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._catalog = Catalog()
        self._read_at: float | None = None
        self._failed_at: float | None = None
        self._renewal: threading.Thread | None = None

    def latest(self) -> Catalog:
        with self._lock:
            return self._catalog

    def has_catalog(self) -> bool:
        with self._lock:
            return self._read_at is not None

    def put(self, catalog: Catalog) -> None:
        with self._lock:
            self._catalog, self._read_at, self._failed_at = catalog, self._clock(), None

    def failed(self) -> None:
        with self._lock:
            self._failed_at = self._clock()

    def due(self) -> bool:
        with self._lock:
            now = self._clock()
            if self._failed_at is not None and now - self._failed_at < CATALOG_RETRY_SECONDS:
                return False
            return self._read_at is None or now - self._read_at >= CATALOG_TTL_SECONDS

    def renew_in_background(self, read: Callable[[], object]) -> None:
        """Run ``read`` on a daemon thread unless one already runs, so a renewal never keeps the process alive."""
        with self._lock:
            if self._renewal is not None and self._renewal.is_alive():
                return
            self._renewal = threading.Thread(target=read, name="copilot-compat-catalog", daemon=True)
            self._renewal.start()

    def wait_for_renewal(self, timeout: float | None = None) -> None:
        with self._lock:
            renewal = self._renewal
        if renewal is not None:
            renewal.join(timeout)

    def clear(self) -> None:
        with self._lock:
            self._catalog, self._read_at, self._failed_at = Catalog(), None, None


CATALOGS = CatalogStore()
EXCHANGE = TokenExchange()


class StoppableRead:
    """One HTTP read that ``stop`` ends at once from any thread by shutting its socket down. httpx bounds each
    operation of a request, not the request, and closing a client leaves a read it is running waiting.

    It shuts down a duplicate of each connected socket's descriptor: TLS detaches the socket httpcore connected
    and reads through a new one, and ``shutdown`` reaches the connection through any descriptor of it, in
    the handshake too. ``finish`` closes the duplicates so the connection can close once httpx closes it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self._stopped = False
        self.closed = False

    def trace(self, event: str, info: dict) -> None:
        """httpx's ``trace`` request extension: it hands over each socket the request connects."""
        if event != "connection.connect_tcp.complete":
            return
        sock = info["return_value"].get_extra_info("socket")
        if sock is None:
            return
        duplicate = sock.dup()
        with self._lock:
            self._sockets.append(duplicate)
            if self._stopped:
                _shut(duplicate)

    def stop(self, *, closed: bool = False) -> None:
        with self._lock:
            self._stopped = True
            self.closed = self.closed or closed
            for sock in self._sockets:
                _shut(sock)

    def finish(self) -> None:
        with self._lock:
            sockets, self._sockets = self._sockets, []
        for sock in sockets:
            sock.close()


def _shut(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class CompatSession:
    def __init__(
        self,
        base_url: str,
        raw_token: Callable[[], str],
        *,
        exchange: TokenExchange | None = None,
        catalogs: CatalogStore | None = None,
    ):
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.default_endpoint = self.base_url == DEFAULT_BASE_URL
        self._raw_token = raw_token
        self.exchange = exchange or EXCHANGE
        self.catalogs = catalogs or CATALOGS
        self._http: httpx.Client | None = None
        self._http_lock = threading.Lock()
        self._reads: set[StoppableRead] = set()
        parse_origin(self.base_url)

    @property
    def http(self) -> httpx.Client:
        """The client that reaches Copilot over HTTP. It reads proxy and CA settings from the environment."""
        with self._http_lock:
            if self._http is None:
                self._http = httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0), follow_redirects=False)
            return self._http

    def raw_token(self) -> str:
        return self._raw_token()

    def api_token(self, *, force: bool = False) -> ApiToken:
        return self.exchange.api_token(self.raw_token(), force=force)

    def origin(self, token: ApiToken | None = None) -> Origin:
        """The account's own endpoint when the exchange names one and no other base URL was configured.
        Raises ``UntrustedEndpoint`` when that endpoint is not one of Copilot's API hosts."""
        token = token or self.api_token()
        if self.default_endpoint and token.base_url:
            return parse_origin(token.base_url)
        return parse_origin(self.base_url)

    def read_catalog(self) -> Catalog:
        """Read ``/models`` now, within ``CATALOG_DEADLINE_SECONDS``, and keep the result. Raises ``CatalogError``
        when it cannot be read. Closing the session stops the read, which then does not count as a failure."""
        token = self.api_token()
        url = f"{self.origin(token).http_base}/models"
        headers = {
            **editor_headers(token.value),
            "Authorization": f"Bearer {token.value}",
            "Accept": "application/json",
            "X-GitHub-Api-Version": MODELS_API_VERSION,
        }
        read = StoppableRead()
        with self._http_lock:
            self._reads.add(read)
        deadline = threading.Timer(CATALOG_DEADLINE_SECONDS, read.stop)
        deadline.daemon = True
        deadline.start()
        try:
            catalog = self._fetch_catalog(url, headers, read)
        except CatalogError:
            if not read.closed:
                self.catalogs.failed()
            raise
        finally:
            deadline.cancel()
            with self._http_lock:
                self._reads.discard(read)
            read.finish()
        self.catalogs.put(catalog)
        return catalog

    @staticmethod
    def _fetch_catalog(url: str, headers: dict[str, str], read: StoppableRead) -> Catalog:
        # A client of its own, so the read connects a socket ``read`` can stop, and Hermes closing the session's
        # client to interrupt a turn does not cut it.
        try:
            with httpx.Client(timeout=CATALOG_DEADLINE_SECONDS, follow_redirects=False) as http:
                response = http.get(url, headers=headers, extensions={"trace": read.trace})
            if response.status_code != 200:
                raise CatalogError(f"Copilot /models answered HTTP {response.status_code}")
            return parse_catalog(response.json())
        except httpx.HTTPError as error:
            raise CatalogError(f"Copilot /models could not be read: {type(error).__name__}") from None
        except ValueError:
            raise CatalogError("Copilot /models answered a body that is not JSON") from None

    def catalog(self) -> Catalog:
        """The latest catalog. Only a process that has none yet waits for ``/models``; an old one is renewed
        in the background and answers meanwhile. A failure keeps the old one."""
        if not self.catalogs.has_catalog():
            if self.catalogs.due():
                try:
                    return self.read_catalog()
                except CatalogError:
                    pass
        elif self.catalogs.due():
            self.catalogs.renew_in_background(self._renew)
        return self.catalogs.latest()

    def _renew(self) -> None:
        try:
            self.read_catalog()
        except CatalogError:
            logger.debug("Renewing the Copilot catalog failed", exc_info=True)
        except Exception:
            self.catalogs.failed()
            logger.debug("Renewing the Copilot catalog failed", exc_info=True)

    def close(self) -> None:
        """Close the client and stop the catalog reads it started, without waiting for them."""
        with self._http_lock:
            http, self._http = self._http, None
            reads = list(self._reads)
        for read in reads:
            read.stop(closed=True)
        if http is not None:
            http.close()
