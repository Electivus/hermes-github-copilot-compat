"""Run by ``test_coexistence.py`` in a fresh process whose ``HERMES_HOME`` holds both plugins: which plugin
answers each host-keyed lookup Hermes makes for the built-in ``copilot`` provider and for this one."""

import json
import os
import sys

sys.path.insert(0, os.environ["HERMES_AGENT_SRC"])

from agent.codex_responses_adapter import responses_endpoint_quirks  # noqa: E402
from agent.provider_route_hooks import ask_profile, route_profiles  # noqa: E402
from agent.reasoning_carriers import _wire_route  # noqa: E402
from hermes_cli.runtime_provider import resolve_runtime_provider  # noqa: E402
from providers import get_provider_profile, profile_for_host  # noqa: E402


def answers(provider: str, base_url: str, model: str) -> dict:
    host = profile_for_host(base_url)
    return {
        "base_url": base_url,
        "host_profile": getattr(host, "name", None),
        "issuer": responses_endpoint_quirks(base_url).issuer_kind,
        "carriers_profile": getattr(_wire_route(model, base_url).profile, "name", None),
        "reasoning": host and ask_profile(host, "reasoning_payload", None, model, {"effort": "max"}, base_url=base_url),
        "header_profiles": [p.name for p in route_profiles("client_headers", provider, base_url)],
    }


compat = resolve_runtime_provider(requested="github-copilot-compat", target_model="gpt-6-luna-ws")
print(json.dumps({
    "registered": [getattr(get_provider_profile(name), "name", None) for name in ("copilot", "github-copilot-compat")],
    "copilot": answers("copilot", get_provider_profile("copilot").base_url, "gpt-6-luna"),
    "compat": answers("github-copilot-compat", compat["base_url"], "gpt-6-luna-ws"),
}))
