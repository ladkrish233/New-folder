# openlogfire

Not affiliated with Pydantic or Logfire.

Lightweight, self-hosted, Logfire-style **traces-only** viewer. It receives
**OTLP/HTTP** traces from any OpenTelemetry-instrumented agent framework,
stores them in SQLite, and serves a simple UI for browsing traces and spans.

- **Framework-agnostic**: works with any library that emits OpenTelemetry
  spans (Pydantic AI, LangChain, OpenAI Agents, plain `opentelemetry-sdk`, …).
- **Traces only**: traces carry text, timings and attributes. **Audio is never
  recorded** — no STT/TTS payloads end up in your trace data.

## Quickstart

Start the viewer (below), then add three lines to your app, the way you would with Logfire. No wrapper
command, run your app as usual:

```python
import openlogfire
openlogfire.configure()                 # like logfire.configure()
openlogfire.instrument_pydantic_ai()    # like logfire.instrument_pydantic_ai()
```

```sh
pip install openlogfire                  # only the OpenTelemetry SDK + OTLP/HTTP exporter
pip install "openlogfire[langchain]"     # + OpenInference for LangChain / LangGraph (instrument_langchain())
pip install "openlogfire[openai]"        # + OpenInference for the OpenAI SDK (instrument_openai())
```

pydantic-ai is not a dependency: `instrument_pydantic_ai()` uses the one you already have installed and
raises a clear ImportError if it is missing. Until the first PyPI release, install from a checkout:
`pip install ./client`.

`configure(endpoint=None, service_name=None, send_content=True)`: endpoint is the argument, else
`OPENLOGFIRE_ENDPOINT`, else `OTEL_EXPORTER_OTLP_ENDPOINT`, else `http://localhost:4318` (`/v1/traces` is
appended). Service name is the argument, else `OTEL_SERVICE_NAME`, else the script name. It is idempotent and
never raises or blocks your app if the viewer is down (export times out after 3 s, one warning is logged).
`send_content=False` drops prompts/completions. Also: `openlogfire.instrument_openai()` and
`with openlogfire.session("id"):` (spans started inside carry `gen_ai.conversation.id` and `session.id`).

**Logfire vs openlogfire:** same three-line shape, but openlogfire has no account, token or project: it is plain
OTLP/HTTP to a self-hosted viewer on your machine.

### Run the viewer

Run the single image with a persistent volume:

```sh
docker run --rm \
  -p 127.0.0.1:8080:8080 \
  -p 127.0.0.1:4318:4318 \
  -v traceviewer-data:/data \
  ghcr.io/ladkrish233/openlogfire:latest
```

Or with Docker Compose (bundled `docker-compose.yml`, `build: .` so you can run
from a checkout too):

```sh
docker compose up
```

Both bind the host ports to `127.0.0.1` by default, so the UI has **no auth and
is only reachable from the local machine**. Point your app's exporter at the
ingest port:

```sh
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
```

Without the client you can also point any OTel exporter at it. Then open the UI at <http://localhost:8080> and trigger an agent run — your
traces appear in the list. Any OTel-instrumented framework works unchanged:
just set the endpoint and its existing spans flow in.

## Framework support

Tested with a fake chat model (no API keys) driving a LangGraph `create_agent` that calls two tools
(`list_reminders` ok, `list_checkins` failing), langchain 1.6 / langgraph 1.3, Dec 2026. Fixtures are real captured spans
(`tests/langchain_fixtures.json`).

| Route (package) | Ran | Works | Does not |
|---|---|---|---|
| OpenInference (`openinference-instrumentation-langchain` 0.1.93) | yes | Kinds, session (`session.id`), tokens (`llm.token_count.*`), LLM messages with tool calls, agent-run conversation on the root span, tool args paired from the LLM call, errors | Tool span `input.value` is a bare string (`ana`), so args come from the conversation; no system prompt card on the agent run; no exception message |
| Traceloop / OpenLLMetry (`opentelemetry-instrumentation-langchain` 0.64.0) | yes | `gen_ai.*` kinds, session (`gen_ai.conversation.id`), tokens, tool args/result (`traceloop.entity.*`), agent-run conversation, errors | Chat spans carry no messages and model is `unknown` (no content emitted for the fake model); `create_agent` is its own trace; older `gen_ai.prompt.N.*` flat keys not tested |
| LangSmith OTel export (`langsmith[otel]` 0.16.12, `LANGSMITH_OTEL_ENABLED`) | yes | Kinds, session (`langsmith.metadata.session_id`/`thread_id`), tokens, LLM messages, tool args/result, agent-run conversation | Failed tool spans carry no exception message |
| Any route, failed run | yes | Error flags and badges | A run that raises has no output, so its root shows no conversation |
| LangChain's own OTel callback | no | | Nothing official found on PyPI today; not tested |

Real model providers, streaming, and Python agents not built on LangGraph were not tested (model name/cost come from `gen_ai.*`/`llm.model_name`; cost uses the built-in price table only).

## Configuration

All configuration is via environment variables (no config file).

| Variable           | Default            | Description                                             |
| ------------------ | ------------------ | ------------------------------------------------------- |
| `OTLP_LISTEN_ADDR` | `0.0.0.0:4318`     | OTLP/HTTP ingest server (`POST /v1/traces`, ingest only). |
| `UI_LISTEN_ADDR`   | `0.0.0.0:8080`     | UI and read API server (`/healthz` for health checks).  |
| `DB_PATH`          | `/data/traces.db`  | SQLite database path; mount `/data` to persist.         |
| `RETENTION_DAYS`   | _(unset / keep)_   | Optional retention window; applied hourly by `serve` and by `traceviewer cleanup`. |
| `MAX_BYTES`        | _(unset / keep)_   | Optional size cap; applied hourly by `serve` and by `traceviewer cleanup`. |

For local (non-Docker) development, `DB_PATH` falls back to `traces.db` in the
working directory when `/data` is not writable.

## Health

`GET /healthz` on the UI port returns `{"status": "ok"}`. The image ships a
`HEALTHCHECK` (implemented in Python, no `curl`) that polls it.

## Development

```sh
python -m venv .venv
.venv\Scripts\pip.exe install -r requirements-dev.txt   # Windows
# .venv/bin/pip install -r requirements-dev.txt      # macOS/Linux
.venv\Scripts\python.exe -m pytest
```

`serve` runs two servers (OTLP on `OTLP_LISTEN_ADDR`, UI on `UI_LISTEN_ADDR`); the
UI port also still accepts `POST /v1/traces`.

Run the CLI directly: `traceviewer serve` or `traceviewer cleanup`.

## Publishing

Images are built and pushed to GHCR on version tags (`.github/workflows/publish.yml`),
starting with `linux/amd64`.
