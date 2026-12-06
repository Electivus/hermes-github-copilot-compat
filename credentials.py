"""The GitHub credential behind Copilot: which token to use, and how it becomes an API token.

The token comes from what Hermes already holds, in the order Hermes' runtime resolver takes it: this
provider's credential pool (``hermes auth add github-copilot-compat``, plus the token variables Hermes copies
into it), then ``COPILOT_GITHUB_TOKEN``, ``GH_TOKEN``, ``GITHUB_TOKEN``, then a row of the built-in provider's
pool (``hermes auth add copilot``). There is no login of its own.

A token is never logged or put in an error. Every message here names the token's source, not its value.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Optional
from collections.abc import Callable, Iterator

import httpx

PROVIDER_NAME = "github-copilot-compat"
COPILOT_POOL = "copilot"
ENV_VARS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
POOL_NAMES = (PROVIDER_NAME, COPILOT_POOL)
SUPPORTED_PREFIXES = ("gho_", "ghu_", "github_pat_")
FINE_GRAINED_PREFIX = "github_pat_"
CLASSIC_PREFIX = "ghp_"
EXCHANGE_URL = "https://api.github.com/copilot_internal/v2/token"
REFRESH_MARGIN_SECONDS = 120
TRANSIENT_FAILURE_SECONDS = 60.0
PERMANENT_FAILURE_SECONDS = 1800.0
PERMANENT_STATUSES = frozenset({401, 403, 404})
DEFAULT_LIFETIME_SECONDS = 1800

EDITOR_VERSION = "vscode/1.104.1"
PAT_EDITOR_VERSION = "copilot/1.0.99"
EXCHANGE_USER_AGENT = "GitHubCopilotChat/0.26.7"


def is_supported_token(token: str) -> bool:
    return token.strip().startswith(SUPPORTED_PREFIXES)


def is_fine_grained(token: str) -> bool:
    return token.strip().startswith(FINE_GRAINED_PREFIX)


def fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def read_secret(name: str) -> str:
    """Hermes' scoped secret when running inside Hermes, else the process environment."""
    try:
        from agent.secret_scope import get_secret

        return (get_secret(name) or "").strip()
    except Exception:
        return (os.environ.get(name) or "").strip()


def pool_token(pool_name: str) -> str:
    try:
        from agent.credential_pool import load_pool

        entry = load_pool(pool_name).peek()
        return str(getattr(entry, "access_token", "") or "").strip() if entry is not None else ""
    except Exception:
        return ""


class UnusableToken(ValueError):
    """Hermes holds no GitHub token Copilot takes. Nothing is sent: Copilot refuses a classic token, and the
    token opens the rest of the user's GitHub account."""

    def __init__(self, token: str):
        held = (
            "Copilot does not accept a classic personal access token (ghp_), and Hermes holds no other GitHub token"
            if token.strip().startswith(CLASSIC_PREFIX)
            else "Hermes holds no GitHub token Copilot accepts (gho_, ghu_ or github_pat_)"
        )
        super().__init__(
            f"{held}. Set COPILOT_GITHUB_TOKEN to a fine-grained personal access token (github_pat_) with the "
            "Copilot Requests permission, or sign in with `hermes auth add copilot`."
        )


def copilot_token(given: str) -> str:
    """The GitHub token to send: ``given`` when Copilot takes it, else the first one Hermes holds; ``""`` when none."""
    given = given.strip()
    return given if is_supported_token(given) else resolve_token()[0]


def resolve_token() -> tuple[str, str]:
    """The first supported GitHub token Hermes holds, as ``(token, source)``; ``("", "")`` when none.

    The order is the one Hermes' runtime resolver follows for this provider: its own credential pool first
    (rows from ``hermes auth add github-copilot-compat`` and the token variables Hermes copies into it),
    then the token variables, then the built-in provider's pool.
    """
    for token, source in _token_sources():
        if token and is_supported_token(token):
            return token, source
    return "", ""


def _token_sources() -> Iterator[tuple[str, str]]:
    yield pool_token(PROVIDER_NAME), f"credential_pool:{PROVIDER_NAME}"
    for name in ENV_VARS:
        yield read_secret(name), name
    yield pool_token(COPILOT_POOL), f"credential_pool:{COPILOT_POOL}"


def identity_headers(bearer: str) -> dict[str, str]:
    """The client a request says it comes from, chosen by the bearer it carries: Copilot takes a fine-grained PAT
    only under the Copilot CLI's identity (it answers 400 to VS Code's), and every other bearer under VS Code's."""
    pat = is_fine_grained(bearer)
    return {
        "Editor-Version": PAT_EDITOR_VERSION if pat else EDITOR_VERSION,
        "Copilot-Integration-Id": "copilot-developer-cli" if pat else "vscode-chat",
    }


def editor_headers(token: str, *, initiator: str = "agent", vision: bool = False) -> dict[str, str]:
    """Headers every Copilot request carries."""
    headers = {
        **identity_headers(token),
        "User-Agent": "HermesAgent/1.0",
        "Openai-Intent": "conversation-edits",
        "x-initiator": initiator,
    }
    if vision:
        headers["Copilot-Vision-Request"] = "true"
    return headers


@dataclass(frozen=True)
class ApiToken:
    """The bearer Copilot's API takes. ``exchanged`` is False when the raw GitHub token is the bearer."""

    value: str = field(repr=False)
    expires_at: float
    base_url: Optional[str] = None
    exchanged: bool = False

    def fresh(self, now: float) -> bool:
        return now < self.expires_at - REFRESH_MARGIN_SECONDS


class ExchangeError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class TokenExchange:
    """Trades a GitHub token for a Copilot API token and keeps the answer in memory until it nears expiry.

    Nothing is written to disk. A token the exchange refuses (a ``gh`` token answers 403) is used as the
    bearer itself, as Hermes does, and the refusal is remembered so the exchange is not asked again at once.
    """

    def __init__(self, url: str = EXCHANGE_URL, *, clock: Callable[[], float] = time.time, timeout: float = 10.0):
        self.url = url
        self.timeout = timeout
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[str, ApiToken] = {}
        self._failed_until: dict[str, float] = {}

    def api_token(self, raw: str, *, force: bool = False) -> ApiToken:
        """Raises ``UnusableToken`` for a token Copilot does not take, before any request."""
        raw = raw.strip()
        if not is_supported_token(raw):
            raise UnusableToken(raw)
        if is_fine_grained(raw):
            return ApiToken(raw, float("inf"))
        key = fingerprint(raw)
        with self._lock:
            now = self._clock()
            cached = self._cache.get(key)
            if cached and cached.fresh(now) and not force:
                return cached
            if self._failed_until.get(key, 0.0) > now and not force:
                return ApiToken(raw, now + DEFAULT_LIFETIME_SECONDS)
            try:
                token = self._exchange(raw)
            except ExchangeError as error:
                wait = PERMANENT_FAILURE_SECONDS if error.status in PERMANENT_STATUSES else TRANSIENT_FAILURE_SECONDS
                self._failed_until[key] = now + wait
                self._cache.pop(key, None)
                return ApiToken(raw, now + DEFAULT_LIFETIME_SECONDS)
            self._failed_until.pop(key, None)
            self._cache[key] = token
            return token

    def evict(self, raw: str) -> None:
        with self._lock:
            self._cache.pop(fingerprint(raw), None)

    def _exchange(self, raw: str) -> ApiToken:
        headers = {
            "Authorization": f"token {raw}",
            "User-Agent": EXCHANGE_USER_AGENT,
            "Accept": "application/json",
            "Editor-Version": EDITOR_VERSION,
        }
        try:
            response = httpx.get(self.url, headers=headers, timeout=self.timeout, follow_redirects=False)
        except httpx.HTTPError as error:
            raise ExchangeError(f"Copilot token exchange failed: {type(error).__name__}") from None
        if response.status_code != 200:
            raise ExchangeError(f"Copilot token exchange answered HTTP {response.status_code}", response.status_code)
        try:
            data = response.json()
        except ValueError:
            raise ExchangeError("Copilot token exchange answered a body that is not JSON") from None
        value = data.get("token") if isinstance(data, dict) else None
        if not isinstance(value, str) or not value:
            raise ExchangeError("Copilot token exchange returned no token")
        expires = data.get("expires_at")
        expires_at = float(expires) if isinstance(expires, (int, float)) and expires > 0 else self._clock() + DEFAULT_LIFETIME_SECONDS
        endpoints = data.get("endpoints")
        api = endpoints.get("api") if isinstance(endpoints, dict) else None
        base_url = api.strip().rstrip("/") if isinstance(api, str) and api.strip() else None
        return ApiToken(value, expires_at, base_url, exchanged=True)
