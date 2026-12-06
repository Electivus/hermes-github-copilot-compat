# Security policy

The channel is GitHub's private vulnerability reporting: the **Report a vulnerability** action on the repository's Security tab, <https://github.com/Electivus/hermes-github-copilot-compat/security/advisories/new>. It is switched on right after the repository becomes public (see [docs/going-public.md](docs/going-public.md)), so while the repository is private it does not exist yet. Do not open a public issue for it, and keep Copilot tokens, GitHub tokens, and request or response bodies out of every issue and pull request.

## What the plugin handles

- It has no login of its own. It reads the GitHub token that Hermes already holds, and keeps the short-lived Copilot API token in memory only.
- It sends a token only to Copilot's API hosts and to `api.github.com` (the token exchange). Any other address is refused before a request goes out.
- It writes no credential to disk.

## Scope

In scope: the code in this repository and its CI workflow. Out of scope: GitHub Copilot, Hermes, and the other projects this plugin talks to. Report those to their own maintainers.

Only the latest commit on `main` receives fixes.
