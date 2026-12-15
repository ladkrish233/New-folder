# LLM gateway

An OpenAI-compatible proxy built into the viewer. Point any OpenAI client at it and every call becomes a trace
(model, messages, tokens, cost, latency, errors, user), without instrumenting the app. The provider key stays on the
server; callers authenticate with the project's **write token**.

```python
from openai import OpenAI
client = OpenAI(base_url="https://traces.example.com/o/<org>/p/<project>/gateway/v1", api_key="olf_w_...")
client.chat.completions.create(model="fast", messages=[{"role": "user", "content": "hi"}])
```

In local mode (no login) no token is needed: `base_url="http://localhost:8765/gateway/v1"`.
Endpoints: `POST /gateway/v1/chat/completions` (streaming supported), `POST /gateway/v1/embeddings`, `GET /gateway/v1/models`.
Optional request headers: `traceparent` (the gateway span joins your trace), `x-openlogfire-user`, `x-openlogfire-session`.

## Credentials and models (from the UI)

On the project's **Gateway** page an admin works in two steps, like LiteLLM:

1. **Credentials**: save a provider once: a name, a provider (OpenAI, Groq, Together, Gemini, Mistral, DeepSeek, OpenRouter, Ollama or *custom*; the
   base URL is filled from the provider, check the presets against its documentation) and the API key. **The key is encrypted in the database**
   (HMAC-SHA256 counter-mode stream plus HMAC tag, bound to the project and credential name; see `src/traceviewer/crypto.py`) and is never shown again,
   only its last 4 characters. **Replace key** rotates it.
2. **Models**: a name callers put in `model=`, the credential to use, the provider's model id, optional prices and fallbacks. **Test** sends a one-token
   request; each model is also covered by the daily health check (failures go to that project's webhooks only).

Credentials and models belong to the project and replace a server-wide model of the same name; other projects never see them. The same actions exist as an
API: `GET/POST /api/gateway/credentials`, `POST /api/gateway/credentials/<id>/key`, `DELETE /api/gateway/credentials/<id>` (refused while a model uses it),
and `GET/POST /api/gateway/models`, `DELETE /api/gateway/models/<id>`, `POST /api/gateway/models/<id>/test`. Posting a model with an inline `url` and `key`
creates its credential for you.

**The master key.** Stored keys are protected by `OPENLOGFIRE_SECRET_KEY`, or by a random key generated once into `<data dir>/secret.key` (mode 0600).
Back that file up separately from the database (a database copy alone cannot decrypt the keys). If it is lost or changed, the stored keys cannot be read
and must be entered again (**Replace key**); until then no key is sent upstream. The cipher is built from the standard library and has not been
externally reviewed; swap in AES-GCM from `cryptography` if your policy requires it.

## Configure on the server

Simplest: one pass-through provider that receives any model name.

```sh
OPENLOGFIRE_GATEWAY_URL=https://api.openai.com/v1
OPENLOGFIRE_GATEWAY_KEY=sk-...          # or OPENLOGFIRE_JUDGE_URL / _KEY, which the gateway falls back to
```

A model list (like LiteLLM's `model_list`): `OPENLOGFIRE_GATEWAY_CONFIG=/path/gateway.json`

```json
{"models": [
   {"name": "fast",  "url": "https://api.openai.com/v1", "key_env": "OPENAI_API_KEY", "model": "gpt-4o-mini",
    "price": [0.15, 0.60], "fallbacks": ["smart"]},
   {"name": "smart", "url": "https://api.openai.com/v1", "key_env": "OPENAI_API_KEY", "model": "gpt-4o"},
   {"name": "smart", "url": "https://backup.example/v1", "key_file": "/run/secrets/backup"}],
 "retries": 1, "cooldown_s": 60, "rpm": 120, "daily_budget_usd": 25, "cache_ttl_s": 0}
```

| Field | Meaning |
|---|---|
| `name` | The model name callers use (an alias). `"*"` forwards any name. |
| `url`, `model` | Provider base URL and the real model id sent upstream (default: the requested name). |
| `key`, `key_env`, `key_file` | Provider key: literal (avoid), an environment variable name, or a file. |
| `price` | `[input, output]` USD per 1M tokens. Without it the built-in table is used (gpt-4o and gpt-4.1 families only), else cost is empty. |
| `fallbacks` | Other model names to try when every deployment of this one fails. |
| `health` | `false` skips it in the health check; `"embeddings"` probes `/embeddings`. |
| top level | `retries` (extra deployments tried), `cooldown_s`, `rpm` and `daily_budget_usd` (per project), `cache_ttl_s`. Each also reads `OPENLOGFIRE_GATEWAY_<NAME>` from the environment. |

Several entries with the same `name` are load-balanced round-robin. A deployment that fails (network error, 408, 429 or 5xx)
is skipped for `cooldown_s`; other 4xx answers are returned to the caller as they are. Budget and rate limit answer `429` with
`Retry-After`. The cache is exact-match, in memory, and never used for streams; a hit is traced with cost 0.

In Docker, mount the file (see the commented volume in `docker-compose.yml`) and set `OPENLOGFIRE_GATEWAY_CONFIG=/config/gateway.json`;
put provider keys in environment variables referenced by `key_env`.

## Limits (per project, in the UI)

The **Limits** tab of the Gateway area sets, per project: daily, weekly and total budgets (USD), requests per minute, and the cache lifetime. A blank
field inherits the server setting (`OPENLOGFIRE_GATEWAY_*` or the config file); `0` means no limit. It shows spend today, over 7 days and all time with a
meter against each cap. When a budget is used up the gateway answers `429` with `Retry-After`. Only calls with a known price count towards a budget (set
prices on the Models tab). API: `GET/POST /api/gateway/limits`. Rate limits and the cache are per server process.

## Health check and notifications

Once a day (`OPENLOGFIRE_GATEWAY_HEALTH_HOURS`, default 24, `0` = off) the server sends a one-token request to every deployment
and records the result on the project's **Gateway** page. A failure, and the later recovery, are queued to the webhooks of every
project that has used the gateway (Alerts page; Slack-compatible, signed, retried). `OPENLOGFIRE_GATEWAY_HEALTH_NOTIFY=always`
also sends a daily "healthy" message. Admins can run **Check now** from the page.

## What it is not (compared with LiteLLM)

- OpenAI-compatible providers only. Native Anthropic, Bedrock, Vertex and similar need an OpenAI-compatible endpoint in front.
- No per-user virtual keys, token-per-minute limits, guardrails, or per-key budgets: limits are per project.
- Cooldowns, rate windows and the cache are per process (one container is the supported shape).
- Not tested against a real provider: the tests use a local fake provider.
