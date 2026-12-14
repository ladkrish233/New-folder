# openlogfire

Lightweight, self-hosted, Logfire-style **traces-only** viewer for AI agents.
Not affiliated with Pydantic or Logfire.

It receives **OTLP/HTTP** traces from any OpenTelemetry-instrumented agent
framework, stores them in one SQLite file, and shows each agent run as a
conversation: user message, thinking, tool calls with their arguments and
results, tokens and cost.

- **Simple to attach**: three lines of code, no account, no token, no project.
- **Framework-agnostic**: anything that emits OpenTelemetry GenAI spans works
  (Pydantic AI, LangChain / LangGraph, OpenAI, plain `opentelemetry-sdk`, …).
  See [Framework support](#framework-support) for what is actually tested.
- **Agent-only by default**: HTTP, MCP and other plumbing spans are hidden.
  One Filter option shows everything.
- **Light**: one container (~45 MiB RAM idle in our dev stack), one SQLite file.
- **Traces only**: text, timings and attributes. **Audio is never recorded.**

> **Status:** v0.1. The client is on PyPI: `pip install openlogfire`. The viewer
> Docker image `ghcr.io/ladkrish233/openlogfire` is not published yet (the workflow
> runs on version tags and no tag exists), so build the viewer from a checkout, see below.

## Quickstart

### 1. Run the viewer

From a checkout:

```sh
docker compose up
```

Or build and run the image yourself (a published image will use
`ghcr.io/ladkrish233/openlogfire:latest`):

```sh
docker build -t openlogfire-viewer .
docker run --rm \
  -p 127.0.0.1:8080:8080 \
  -p 127.0.0.1:4318:4318 \
  -v openlogfire-data:/data \
  openlogfire-viewer
```

Open <http://localhost:8080>. Ports bind to `127.0.0.1` by default and the UI has
**no auth**, so it is only reachable from your machine. If 8080 is taken, change
the host side of the mapping (for example `-p 127.0.0.1:8090:8080`).

### 2. Install the client

```sh
pip install openlogfire                   # the client
pip install "openlogfire[langchain]"      # + OpenInference for LangChain / LangGraph
pip install "openlogfire[openai]"         # + OpenInference for the OpenAI SDK
```

If `pip` is not found (common on Windows or in a venv without pip), run it
through Python: `python -m pip install openlogfire`. With uv:
`uv pip install openlogfire` or `uv add openlogfire`. Python 3.10 or newer.

The base install pulls only the OpenTelemetry SDK and the OTLP/HTTP exporter.
It does not pull the viewer's dependencies (FastAPI, uvicorn, Jinja2), and it
does not install pydantic-ai: `instrument_pydantic_ai()` uses the one you already
have.

### 3. Add three lines to your agent

Run your app as usual.

```python
import openlogfire
openlogfire.configure()                 # like logfire.configure()
openlogfire.instrument_pydantic_ai()    # like logfire.instrument_pydantic_ai()
```

For LangChain / LangGraph use `openlogfire.instrument_langchain()`, for the OpenAI
SDK `openlogfire.instrument_openai()`.

Run the agent, then refresh the viewer. Your runs appear in the list.

### Client API

| Call | What it does |
|---|---|
| `configure(endpoint=None, service_name=None, send_content=True)` | Sets up the OTLP exporter. Idempotent. |
| `instrument_pydantic_ai()` | Turns on pydantic-ai instrumentation for all agents. |
| `instrument_langchain()` | LangChain / LangGraph via OpenInference. |
| `instrument_openai()` | OpenAI SDK via OpenInference. |
| `with session("id"):` | Spans started inside carry `gen_ai.conversation.id` and `session.id`, so a chat groups into one session. |

- **Endpoint**: the argument, else `OPENLOGFIRE_ENDPOINT`, else
  `OTEL_EXPORTER_OTLP_ENDPOINT`, else `http://localhost:4318`. `/v1/traces` is
  appended.
- **Service name**: the argument, else `OTEL_SERVICE_NAME`, else the script name.
- **Never breaks your app**: if the viewer is down, export times out after 3 s,
  one warning is logged, and your agent carries on.
- **`send_content=False`** drops prompts, completions and tool data.
- A missing optional package raises a clear `ImportError` that names what to
  install.

Without the client you can point any OpenTelemetry exporter at the viewer:

```sh
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
```

**Logfire vs openlogfire:** the same three-line shape, but no account, token or
project. It is plain OTLP/HTTP to a viewer you host.

## What the UI shows

- **Live view**: search (press `/`), time range, filters, a span-count histogram,
  and one monospace row per span. Traces start collapsed to their root row with a
  `+N` child count. Rows carry a service pill, `LLM` and token badges (`∑` sums
  the children), a scope pill, and a red `exception` pill on errors.
- **Details panel** (click a row; the divider is draggable):
  - **Agent Run**: the conversation. System prompt and Thinking are collapsed.
    Each tool call is a card titled by tool name with its arguments and result.
  - **Details**: arguments and attributes as JSON trees (Pretty / JSON toggle).
  - **Metrics**: input and output tokens, cache and thinking tokens, cost.
  - **Raw Data**: the full flattened record, searchable.
- **Tool spans** show as the plain tool name (for example `list_reminders`) with
  a Tool panel for arguments, result and any traceback.
- **Embeddable**: `/sessions/<session-id>/embed?theme=dark|light` is a chrome-free
  page for one conversation. Allowed parent sites come from `EMBED_ORIGINS`.
- Light and dark themes follow the OS setting.

Only agent, LLM, tool, retriever and embedding spans are shown by default. Error
spans are never hidden.

## Framework support

Tested with a fake chat model (no API keys) driving a LangGraph `create_agent`
that calls two tools (`list_reminders` ok, `list_checkins` failing), langchain
1.6 / langgraph 1.3, Dec 2026. Fixtures are real captured spans
(`tests/langchain_fixtures.json`). Pydantic AI is tested with the `TestModel` and
with the OneRock harness in a dev stack.

| Route (package) | Ran | Works | Does not |
|---|---|---|---|
| Pydantic AI (`instrument_pydantic_ai()`) | yes | Agent run conversation, tool args and results, tokens, session id | Not run against real model providers or streaming in this repo's tests |
| OpenInference (`openinference-instrumentation-langchain` 0.1.93) | yes | Kinds, session (`session.id`), tokens (`llm.token_count.*`), LLM messages with tool calls, agent-run conversation on the root span, tool args paired from the LLM call, errors | Tool span `input.value` is a bare string, so args come from the conversation; no system prompt card on the agent run; no exception message |
| Traceloop / OpenLLMetry (`opentelemetry-instrumentation-langchain` 0.64.0) | yes | `gen_ai.*` kinds, session (`gen_ai.conversation.id`), tokens, tool args/result (`traceloop.entity.*`), agent-run conversation, errors | Chat spans carry no messages and the model is `unknown` (no content emitted for the fake model); `create_agent` is its own trace; older `gen_ai.prompt.N.*` flat keys not tested |
| LangSmith OTel export (`langsmith[otel]` 0.16.12, `LANGSMITH_OTEL_ENABLED`) | yes | Kinds, session (`langsmith.metadata.session_id` / `thread_id`), tokens, LLM messages, tool args/result, agent-run conversation | Failed tool spans carry no exception message |
| OpenAI SDK (`instrument_openai()`) | partly | LLM span with tokens and cost, checked against a mock transport through the API | Not checked in the UI or with a real key |
| Any route, failed run | yes | Error flags and badges | A run that raises has no output, so its root shows no conversation |
| LangChain's own OTel callback | no | | Nothing official found on PyPI today; not tested |

Real model providers, streaming, and agents not built on LangGraph were not
tested. Model name and cost come from `gen_ai.*` / `llm.model_name`; cost uses a
small built-in price table, so unknown models show no cost (an `operation.cost`
attribute is used when present).

## Viewer configuration

All configuration is by environment variable (no config file).

| Variable | Default | Description |
|---|---|---|
| `OTLP_LISTEN_ADDR` | `0.0.0.0:4318` | OTLP/HTTP ingest server (`POST /v1/traces`). |
| `UI_LISTEN_ADDR` | `0.0.0.0:8080` | UI and read API (`/healthz` for health checks). The UI port also accepts `POST /v1/traces`. |
| `DB_PATH` | `/data/traces.db` | SQLite database path; mount `/data` to persist. Falls back to `traces.db` in the working directory when `/data` is not writable. |
| `RETENTION_DAYS` | unset (keep all) | Delete spans older than this; applied hourly by `serve` and by `traceviewer cleanup`. |
| `MAX_BYTES` | unset (keep all) | Delete the oldest spans until the database is under this size. Same schedule. |
| `EMBED_ORIGINS` | unset | Sites allowed to frame the `/sessions/<id>/embed` page (CSP `frame-ancestors`). |
| `MAX_REQUEST_BYTES` | 64 MiB | Largest accepted ingest request (`413` above it). |
| `INGEST_QUEUE_SIZE` | 1000 | Bounded ingest queue; when full the sender gets `429` and retries. |

By default **nothing is deleted**. Heavy payloads (messages, tool arguments and
results) are stored separately from spans and are only loaded when you open a
span.

`GET /healthz` on the UI port returns `{"status": "ok"}`. The image ships a
`HEALTHCHECK` (Python, no `curl`) that polls it.

## Layout

```
.                 the viewer (package traceviewer; dist openlogfire-viewer, shipped as a Docker image)
client/           the client library (dist and import name: openlogfire)
tests/            viewer tests (client tests are in client/tests)
docs/specs/v1.md  the v1 spec
```

## Development

```sh
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt      # Windows: .venv\Scripts\pip.exe
.venv/bin/python -m pytest                         # viewer + client tests
```

Tests that need pydantic-ai or the OpenInference instrumentors skip when those
packages are not installed.

Run the viewer without Docker: `traceviewer serve` (or `traceviewer cleanup`).

## Publishing

- **Image**: built and pushed to GHCR on version tags
  (`.github/workflows/publish.yml`), starting with `linux/amd64`.
- **Client**: published to PyPI as `openlogfire` (0.1.0). A fix needs a new version,
  because PyPI does not allow re-uploading a version.

## License

MIT, see [LICENSE](LICENSE).
