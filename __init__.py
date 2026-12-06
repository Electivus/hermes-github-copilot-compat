"""GitHub Copilot over Chat Completions and Responses WebSocket, as a Hermes model provider.

Hermes imports this file through provider discovery (``kind: model-provider``), never through
``register(ctx)``.
"""

# pytest imports this file bare, with no parent package, while it collects the tests; registering
# would then fail on the relative import below, and the Hermes tests load the package themselves.
if __package__:
    from providers import register_provider

    from .provider import profile

    register_provider(profile)
