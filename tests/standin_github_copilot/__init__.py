"""A stand-in for the ``copilot`` profile of NousResearch/hermes-labs-plugins (``github-copilot``).

It carries what decides which plugin answers a host lookup: the name, the hosts and the Responses fields the
labs plugin declares (``copilot/responses.py``), so a test can install both plugins in one Hermes home without
running third-party code. Its reasoning payload is a marker, so a test sees whose hook answered.
"""

from providers import register_provider
from providers.base import ProviderProfile

ROUNDED = "rounded-by-the-copilot-stand-in"


class StandInCopilot(ProviderProfile):
    def reasoning_payload(self, model, reasoning_config, *, base_url):
        return {"effort": ROUNDED}

    def replay_message_carriers(self, values, *, model, base_url):
        return {"reasoning_opaque": values["reasoning_opaque"]} if values.get("reasoning_opaque") else {}


register_provider(
    StandInCopilot(
        name="copilot",
        aliases=("github-copilot",),
        display_name="GitHub Copilot (test stand-in)",
        base_url="https://api.githubcopilot.com",
        hostnames=("githubcopilot.com", "models.github.ai"),
        responses_replay_item_ids=False,
        responses_prompt_cache_key=False,
        responses_issuer_kind="github_responses",
        responses_trusts_completed_status=False,
        responses_native_compaction=False,
        responses_profile_reasoning=True,
        message_carrier_opaque="reasoning_opaque",
        message_carrier_text="reasoning_text",
        replays_tool_call_signatures=True,
    )
)
