# hermes-github-copilot-compat

A [Hermes](https://github.com/NousResearch/hermes-agent) model provider plugin that registers `github-copilot-compat`. It reaches GitHub Copilot models over two transports:

- **Chat Completions**: every model of the Copilot catalog that advertises `/chat/completions` and not `/responses`, called on `/chat/completions`.
- **Responses over WebSocket**: for each model that advertises `ws:/responses`, a second model with the suffix `-ws`. It uses the WebSocket only and never falls back to HTTP.

It exists for networks where the transports of Hermes' own Copilot provider are blocked or disabled and these two still work. It follows [pi-github-copilot-compat](https://github.com/Electivus/pi-github-copilot-compat), the same idea for Pi.

This is an independent project. It is not affiliated with, endorsed by, or supported by GitHub or the Hermes maintainers. It calls the same Copilot endpoints the built-in provider calls, with your own Copilot subscription, and your use of Copilot stays under GitHub's terms.

## Install

Requires a Hermes with model provider plugins (`kind: model-provider`) whose `ProviderProfile` (`providers/base.py`) has the `classify_api_error` field, which the plugin uses to keep Hermes from resending a request that Copilot refused with `not_found` or `extension_blocked` (see Errors below). A Hermes without that field cannot load the plugin. The plugin is tested against the Hermes commit that the `hermes` CI job pins, `081854ff2bb658b366834aa245550d8841b097bd`, and was loaded on the `v0.23.6` tag. No older Hermes was tested, so neither is a minimum version.

```bash
hermes plugins install Electivus/hermes-github-copilot-compat --enable
```

Then pick the provider and a model:

```bash
hermes chat --provider github-copilot-compat -m claude-haiku-4.5
hermes chat --provider github-copilot-compat -m gpt-5.4-nano-ws
```

## Credentials

The plugin has no login of its own. It uses the GitHub token Hermes already holds, taken the way Hermes takes the key of any API-key provider:

1. this provider's credential pool. It holds the rows added with `hermes auth add github-copilot-compat` and the tokens of `COPILOT_GITHUB_TOKEN`, `GH_TOKEN` and `GITHUB_TOKEN`, which Hermes copies into it when it first sees them. The pool uses its rows in the order they entered it (`hermes auth list github-copilot-compat`), so a row added before a variable was set wins over that variable;
2. when that pool's row is not a supported token: `COPILOT_GITHUB_TOKEN`, `GH_TOKEN`, `GITHUB_TOKEN` (in this order);
3. then a row of the built-in provider's pool (`hermes auth add copilot`).

A `gho_`, `ghu_` or fine-grained `github_pat_` token works. A classic `ghp_` token does not: Copilot refuses it. When Hermes picks a classic token (from `GH_TOKEN`, say) and holds a supported one further down the list, the plugin sends the supported one. When Hermes holds no supported token, the provider refuses to start, before any request, with a message that names the token to set.

Each request presents the identity Copilot expects for the token it carries, whatever key Hermes built its headers from: a fine-grained token goes out as the Copilot CLI (`copilot-developer-cli`), every other token as VS Code (`vscode-chat`).

`GH_TOKEN` and `GITHUB_TOKEN` serve other tools, so on their own they do not make Hermes read the Copilot catalog for model pickers. Choose the provider (`model.provider: github-copilot-compat` in `config.yaml`), set `COPILOT_GITHUB_TOKEN`, or sign in with one of the `hermes auth add` commands above. A request on the provider always uses the token.

Copilot's token exchange (`api.github.com/copilot_internal/v2/token`) turns the GitHub token into a short-lived API token, kept in memory only. When GitHub refuses the exchange, as it does for a `gh auth token` token, the GitHub token itself is the bearer, as Hermes does.

## How it works

Hermes asks the plugin about a model from places that hold no client, so the plugin keeps the latest `/models` catalog of the process. A process that has none reads it before its first request. After five minutes it is read again on a background thread, and the old one keeps answering until the new one arrives, so no turn waits for it. A read of `/models` gets five seconds in all and is stopped when the client that started it closes; the background thread never keeps Hermes from exiting. From it the plugin takes:

- which models advertise `/chat/completions` and which `ws:/responses`;
- which `reasoning_effort` levels each model declares;
- each model's context sizes.

A model that a policy disables, or that does not support tool calls, is left out. If the catalog cannot be read, no model is offered until it is read again.

**Models.** A Chat Completions model keeps its Copilot id, such as `claude-haiku-4.5`. A model that also lists `/responses` gets no Chat Completions entry, as in the Pi extension: VS Code calls such a model on Responses only, and Copilot answers `mai-code-2` and `mai-code-2-flash` on Chat Completions with a 400. A Responses model has the suffix `-ws`, such as `gpt-5.4-nano-ws`, and runs on the WebSocket and nowhere else. A `-ws` request that cannot open its socket is an error, never an HTTP request.

**Auxiliary tasks.** Hermes' auxiliary tasks (the session title and context compression among them) default to the main model and ask its client for Chat Completions. For a `-ws` model the client sends such a request over the WebSocket, through the adapter Hermes itself puts around a Responses-only model of a built-in provider, so these tasks need no setting of their own. A failure Copilot reports there reaches Hermes as an error with Copilot's code and message, which Hermes logs (`Title generation failed: ...`).

That adapter is `CodexAuxiliaryClient` in Hermes' `agent/auxiliary_client.py`, a class internal to Hermes, not a plugin API. The plugin is tested against the Hermes commit that the `hermes` CI job pins, `081854ff2bb658b366834aa245550d8841b097bd`. In a Hermes where that class is missing or takes other arguments, only the auxiliary tasks of a `-ws` model fail, with an import error or a type error. The main turn and the Chat Completions models keep working.

The adapter sends no output limit, no temperature and no `response_format`. The title request asks for JSON through `response_format`, so the title comes from whatever the model writes, which Hermes' title parser also reads as plain text.

Two optional Hermes settings do not work with this path yet:

- `auxiliary.stream_only_base_urls` with an entry that matches this provider's endpoint, `github-copilot-compat.invalid`. Every async auxiliary call of a `-ws` model, vision among them, then fails with a `TypeError`. Hermes asks the async client for a stream, the adapter answers with a finished response, and the async client cannot read that response as chunks. Sync calls still work.
- `auxiliary.<task>.no_progress_timeout`, such as `auxiliary.compression.no_progress_timeout`. Hermes passes it only to an adapter it built itself, so this adapter keeps Hermes' default no-progress window. The request timeout still reaches the socket.

To keep the auxiliary tasks off the WebSocket, pin each one to this provider and a model without `-ws`. Use a model that takes images for vision:

```bash
hermes config set auxiliary.title_generation.provider github-copilot-compat
hermes config set auxiliary.title_generation.model claude-haiku-4.5
hermes config set auxiliary.compression.provider github-copilot-compat
hermes config set auxiliary.compression.model claude-haiku-4.5
hermes config set auxiliary.vision.provider github-copilot-compat
hermes config set auxiliary.vision.model claude-haiku-4.5
```

**Errors.** Copilot refuses a WebSocket request with an `error` frame. Before or after the first response event, the plugin turns that frame into the error the OpenAI SDK raises for an HTTP answer with the same status, `code`, `type` and `message`. In the error it hands the SDK, the plugin cuts the message to its first 500 characters and otherwise passes it on as Copilot sent it, without any sanitizing. The status is the frame's `status` field, or else its `status_code` field, when that is an integer from 400 to 599. A frame without either gets it from its `code` up to any `:`, or from its `type` when the code is not one of these:

- 429 for a rate limit: `rate_limited`, `user_model_rate_limited`, `user_global_rate_limited`, `integration_rate_limited`, `model_overloaded`, `agent_mode_limit_exceeded`, and OpenAI's `rate_limit_exceeded`.
- 429 also for `extension_blocked`, which is not a rate limit: it is handled as a refusal, below.
- 402 for a quota: `quota_exceeded`, `free_quota_exceeded`, `overage_limit_reached`, `billing_not_configured`, `additional_spend_limit_reached`.
- 422 for `content_filter`, 404 for `not_found`, 413 for `request_too_large`, and 503 for `service_unavailable`.
- 400 for `bad_request`, `model_not_supported`, `unsupported_api_for_model`, and the type `invalid_request_error`.

The codes are those VS Code's Copilot Chat client names a kind of failure by, plus the ones Copilot or OpenAI send with that HTTP status. Any other code, `internal_error` included, is 500: a transient error Copilot gives no known code is retried instead of ending the turn, and a permanent one costs the retries Hermes gives a 500. Hermes then classifies the error as it classifies the same answer from an HTTP endpoint: with the Hermes commit above, a 429 or 5xx is retried, and a 400 with an invalid-request code is not. Two codes without a status are the exception. VS Code's client ends the turn on `not_found` and `extension_blocked` instead of sending the request again, while Hermes retries a 404 whose message names no model and a 429, so the provider tells Hermes, through the `classify_api_error` field, that the error is of no kind it knows and that retrying will not help; the error keeps its 404 or 429. A socket that closes before a terminal event, or a frame that is not an event, is a network failure, and Hermes retries it as one.

When Hermes gives up, the chat shows the status and Copilot's message, which Hermes may shorten further. Hermes leaves out the error's separate `code` field there, though the message itself may contain the same text; the code is in Hermes' logs of each attempt.

**Reasoning effort.** A level goes out only when the catalog declares it for the model. Any other level is dropped, not rounded to a declared one, because Copilot answers a level outside the declared ones with a 400.

**Context size.** A model defaults to the size Copilot recommends for it. When that is smaller than the whole prompt budget, the same model also has an entry with the suffix `-long` (`claude-haiku-5.5-long`, `gpt-6-luna-ws-long`) whose context window is the whole budget, computed as VS Code computes it.

**Transport.** One OpenAI client carries both. Its httpx transport signs each request with a current API token, rewrites the model id to Copilot's, and sends a Responses request as a `response.create` frame on a new WebSocket, returning the frames as the server-sent events the SDK reads.

**Next to the built-in `copilot` provider.** Hermes picks some answers by the host of a request's endpoint, not by the provider's name: the Responses quirks, the issuer stamped on encrypted reasoning, the reasoning payload and the reasoning carriers. So Hermes knows this provider by an endpoint only it claims, `https://github-copilot-compat.invalid`, and the transport sends every request to Copilot. Installing both plugins changes neither one, whichever loads first. The `.invalid` name never resolves, so a request that went around the transport would reach nobody.

That name is what Hermes shows as the provider's endpoint: in its logs, and as "Endpoint" in a verbose error. The request itself went to Copilot's API host.

For the same reason the provider takes no `base_url` from Hermes' config: use `COPILOT_COMPAT_BASE_URL`. When Hermes takes the token from its credential pool, the usual case, it does not pass a `model.base_url` saved for this provider to the plugin, so that setting is ignored without a message. When a base URL does reach the plugin, the provider refuses it with an error that names `COPILOT_COMPAT_BASE_URL`.

## Settings

| Variable | Meaning |
| --- | --- |
| `COPILOT_COMPAT_BASE_URL` | Overrides `https://api.githubcopilot.com` with another of Copilot's API hosts: `api.individual.githubcopilot.com`, `api.business.githubcopilot.com` or `api.enterprise.githubcopilot.com`, over HTTPS. Any other address is refused with an error and gets no request. |

The token goes to Copilot's API hosts above and to `api.github.com` (the token exchange), never elsewhere. An account endpoint the exchange names outside that list is refused the same way. A GitHub Enterprise Cloud account with data residency (a `ghe.com` host) is not supported: its Copilot endpoint is outside the list.

## Not in this version

- **Copilot Fusion** (the routed model of the Pi extension).
- **One-hour prompt cache** for Claude (`copilot_cache_control`).
- A WebSocket reused across requests. Every request opens its own socket.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest
```

The offline tests run a fake Copilot (HTTP and WebSocket on a loopback port) and fake credentials, and need no Hermes. `tests/test_hermes.py` loads the plugin into a real Hermes checkout and skips itself without one. To run it:

```bash
HERMES_AGENT_SRC=<hermes-agent checkout> PYTEST_SITE=<site-packages that holds pytest> \
  <the Python Hermes runs on> -I tests/run_with_hermes.py
```

Use a throwaway `HERMES_HOME` and `HOME` for that run.

CI runs the offline tests on every pull request and on every push to `main`. The `hermes` job of the same workflow runs every test, the Hermes ones included, against a pinned Hermes commit; it runs only by hand (Actions, CI, Run workflow), with fake credentials and no request to Copilot.

| File | Contents |
| --- | --- |
| `catalog.py` | The `/models` payload as routes, levels and context sizes |
| `payload.py` | The request bodies Copilot takes, from the ones the SDK builds |
| `credentials.py` | The token ladder, the token exchange and Copilot's headers |
| `session.py` | One client's endpoint, API token and the process-wide catalog |
| `websocket.py` | One Responses request over a WebSocket, answered as server-sent events |
| `wire.py` | The httpx transport that carries both transports |
| `client.py` | The OpenAI client class and its async twin for Hermes' auxiliary tasks |
| `provider.py` | The Hermes provider profile |

## Security

Report a vulnerability privately, as [SECURITY.md](SECURITY.md) describes. Never share a token, or a request or response body, in an issue or a pull request.

## License

[MIT](LICENSE)
