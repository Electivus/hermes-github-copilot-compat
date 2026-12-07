"""The Hermes side: the ``github-copilot-compat`` provider profile.

The profile answers Hermes' per-model questions from the catalog the session reads (which wire, which
reasoning level, how large a context) and hands Hermes an OpenAI client whose transport is ``wire.py``.
"""

from __future__ import annotations

import logging
from typing import Any
from collections.abc import Mapping
from urllib.parse import urlsplit

import httpx
from providers.base import ProviderProfile

from .client import CompatClient
from .credentials import (
    ENV_VARS,
    POOL_NAMES,
    PROVIDER_NAME,
    UnusableToken,
    copilot_token,
    editor_headers,
    read_secret,
    resolve_token,
)
from .session import CATALOGS, DEFAULT_BASE_URL, CatalogError, CompatSession
from .websocket import FINAL_REFUSAL
from .wire import build_http_client

logger = logging.getLogger(__name__)

ALIASES = ("copilot-compat",)
BASE_URL_ENV_VAR = "COPILOT_COMPAT_BASE_URL"
# The endpoint Hermes knows this provider by. Hermes picks the Responses quirks, the reasoning payload and the
# reasoning carriers of a request by its host (``providers.profile_for_host``), so a host only this provider
# claims keeps those answers apart from the built-in ``copilot`` provider's, in any order the two load. The
# transport sends every request to Copilot (``session.py``); ``.invalid`` never resolves, so a request that
# went around the transport would reach nobody.
COMPAT_HOST = "github-copilot-compat.invalid"
COMPAT_BASE_URL = f"https://{COMPAT_HOST}"
EXPLICIT_POOL_SOURCES = frozenset({"manual", "device_code"})
OPAQUE_CARRIER = "reasoning_opaque"
TEXT_CARRIER = "reasoning_text"
OPENAI_CLIENT_KWARGS = ("api_key", "base_url", "timeout", "max_retries", "default_headers", "default_query")


def _host_of(url: str) -> str:
    return (urlsplit(url.strip() if "://" in url else f"//{url.strip()}").hostname or "").lower().rstrip(".")


def copilot_base_url() -> str:
    """The Copilot endpoint requests go to: ``COPILOT_COMPAT_BASE_URL`` or Copilot's public one."""
    return read_secret(BASE_URL_ENV_VAR) or DEFAULT_BASE_URL


def _config_selects_provider(node: Any) -> bool:
    if isinstance(node, Mapping):
        provider = node.get("provider")
        if isinstance(provider, str) and provider.strip().lower() in (PROVIDER_NAME, *ALIASES):
            return True
        return any(_config_selects_provider(value) for value in node.values())
    if isinstance(node, list):
        return any(_config_selects_provider(value) for value in node)
    return False


def explicitly_configured() -> bool:
    """True when this home chose Copilot: a Copilot-only token, a config slot that names this provider, or a
    login Hermes' pool holds for it. ``GH_TOKEN`` and ``GITHUB_TOKEN`` serve other tools, so they alone are not a
    choice, and the catalog is not read for a home that only has them."""
    if read_secret("COPILOT_GITHUB_TOKEN"):
        return True
    try:
        from hermes_cli.config import load_config

        if _config_selects_provider(load_config() or {}):
            return True
    except Exception:
        logger.debug("Reading the config for the Copilot compat provider failed", exc_info=True)
    try:
        from agent.credential_pool import read_credential_pool

        for name in POOL_NAMES:
            for entry in read_credential_pool(name) or ():
                source = str(entry.get("source") or "").strip().lower() if isinstance(entry, dict) else ""
                if source in EXPLICIT_POOL_SOURCES or source.startswith("manual:"):
                    return True
    except Exception:
        logger.debug("Reading the credential pool for the Copilot compat provider failed", exc_info=True)
    return False


def _chosen_effort(model: str | None, reasoning_config: Mapping[str, Any] | None) -> str | None:
    """The level to send, or None. A level the catalog does not declare for the model is dropped, not rounded."""
    efforts = CATALOGS.latest().efforts(model or "")
    if not efforts or not isinstance(reasoning_config, Mapping) or not reasoning_config:
        return None
    if reasoning_config.get("enabled") is False:
        return "none" if "none" in efforts else None
    effort = reasoning_config.get("effort")
    return effort if isinstance(effort, str) and effort in efforts else None


class CompatProfile(ProviderProfile):
    def api_mode_for_model(self, model: str, *, api_key: str | None = None) -> str | None:
        return "codex_responses" if CATALOGS.latest().route(model).transport == "ws" else "chat_completions"

    def client_headers(self, *, base_url: str, api_key: str = "", has_images: bool = False) -> dict[str, str] | None:
        return editor_headers(copilot_token(api_key) or api_key, vision=has_images)

    def request_headers(self, *, base_url: str, model: str = "", user_initiated: bool = False) -> dict[str, str]:
        return {"x-initiator": "user"} if user_initiated else {}

    def max_tokens_param(self, *, base_url: str, model: str = "") -> str | None:
        return "max_completion_tokens"

    def build_api_kwargs_extras(
        self, *, model: str | None = None, reasoning_config: dict | None = None, **context: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        effort = _chosen_effort(model, reasoning_config)
        return {}, ({"reasoning_effort": effort} if effort else {})

    def reasoning_payload(self, model: str | None, reasoning_config: dict | None, *, base_url: str) -> dict | None:
        effort = _chosen_effort(model, reasoning_config)
        return {"effort": effort} if effort else None

    def get_model_context_length(self, model: str) -> int | None:
        return CATALOGS.latest().context_length(model)

    def replay_message_carriers(self, values: dict[str, Any], *, model: str | None, base_url: str) -> dict[str, Any]:
        """The reasoning a Claude reply carried, sent back with that reply, as VS Code does: the opaque blob,
        and its readable text only next to it."""
        if not values.get(OPAQUE_CARRIER):
            return {}
        replay = {OPAQUE_CARRIER: values[OPAQUE_CARRIER]}
        if values.get(TEXT_CARRIER):
            replay[TEXT_CARRIER] = values[TEXT_CARRIER]
        return replay

    def resolve_api_key_secret(self) -> tuple[str, str]:
        return resolve_token()

    def missing_credentials_hint(self) -> str | None:
        return "Set COPILOT_GITHUB_TOKEN, or run `hermes auth add copilot` or `hermes auth add github-copilot-compat`."

    def fetch_models(self, *, api_key: str | None = None, base_url: str | None = None, timeout: float = 8.0) -> list[str] | None:
        token = copilot_token(api_key or "")
        if not token or not explicitly_configured():
            return None
        try:
            session = CompatSession(copilot_base_url(), lambda: token)
        except ValueError as error:
            logger.warning("Not reading the Copilot catalog: %s", error)
            return None
        try:
            return session.read_catalog().picker_ids or None
        except (CatalogError, ValueError):
            logger.debug("Reading the Copilot catalog failed", exc_info=True)
            return None
        finally:
            session.close()

    def create_client(self, **client_kwargs: Any) -> Any:
        options = {key: value for key, value in client_kwargs.items() if key in OPENAI_CLIENT_KWARGS}
        given = str(options.get("api_key") or "").strip()
        token = copilot_token(given)
        if not token:
            raise UnusableToken(given)
        options["api_key"] = token
        options.setdefault("max_retries", 0)
        options["base_url"] = options.get("base_url") or COMPAT_BASE_URL
        if _host_of(str(options["base_url"])) != COMPAT_HOST:
            raise ValueError(
                f"{PROVIDER_NAME} picks Copilot's endpoint itself, so it takes no base URL. Remove the one "
                f"configured for it and set {BASE_URL_ENV_VAR} to use an account endpoint."
            )
        session = CompatSession(copilot_base_url(), lambda: token)
        session.catalog()  # warms the store the per-model hooks answer from; a failure leaves it as it was
        return CompatClient(**options, http_client=build_http_client(session))


def classify_api_error(error: Exception, **_: Any) -> dict[str, Any] | None:
    """Hermes' verdict on a Copilot refusal the WebSocket marked final: an error of no known kind that retrying
    cannot fix, so the turn ends on Copilot's status and message. Any other error is left to Hermes."""
    response = getattr(error, "response", None)
    if isinstance(response, httpx.Response) and response.extensions.get(FINAL_REFUSAL):
        return {"reason": "unknown", "retryable": False, "should_fallback": True}
    return None


profile = CompatProfile(
    name=PROVIDER_NAME,
    aliases=ALIASES,
    display_name="GitHub Copilot (Chat Completions / WebSocket)",
    description="GitHub Copilot over Chat Completions and Responses WebSocket (uses COPILOT_GITHUB_TOKEN or hermes auth add copilot)",
    signup_url="https://github.com/features/copilot",
    env_vars=ENV_VARS,
    base_url=COMPAT_BASE_URL,
    auth_type="api_key",
    ambient_credentials=True,
    strict_client=True,
    supports_health_check=False,
    hostnames=(COMPAT_HOST,),
    responses_replay_item_ids=False,
    responses_prompt_cache_key=False,
    responses_issuer_kind="github_copilot_compat_ws",
    responses_trusts_completed_status=False,
    responses_native_compaction=False,
    responses_profile_reasoning=True,
    message_carrier_opaque=OPAQUE_CARRIER,
    message_carrier_text=TEXT_CARRIER,
    replays_tool_call_signatures=True,
    classify_api_error=classify_api_error,
)
