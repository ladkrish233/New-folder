# traceviewer

Lightweight, self-hosted, Logfire-style **traces-only** viewer. It receives
**OTLP/HTTP** traces from any OpenTelemetry-instrumented agent framework,
stores them in SQLite, and serves a simple UI for browsing traces and spans.

- **Framework-agnostic**: works with any library that emits OpenTelemetry
  spans (Pydantic AI, LangChain, OpenAI Agents, plain `opentelemetry-sdk`, …).
- **Traces only**: traces carry text, timings and attributes. **Audio is never
  recorded** — no STT/TTS payloads end up in your trace data.

## Quickstart

Run the single image with a persistent volume:

```sh
docker run --rm \
  -p 127.0.0.1:8080:8080 \
  -p 127.0.0.1:4318:4318 \
  -v traceviewer-data:/data \
  ghcr.io/ladkrish233/new-folder:latest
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

Then open the UI at <http://localhost:8080> and trigger an agent run — your
traces appear in the list. Any OTel-instrumented framework works unchanged:
just set the endpoint and its existing spans flow in.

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

## Attribution

The trajectory timeline on the trace page (turn bar, step groups, 38px cells, tag
colours, collapse toolbar) follows the structure and visual design of the
`ui-trajectory` package in [deepseek-harness](https://github.com/deepseek-ai) (MIT,
Copyright (c) 2026 DeepSeek). No source was copied; it is a from-scratch
Jinja2/vanilla JS/CSS reimplementation. The upstream MIT notice, kept as a courtesy:
"Permission is hereby granted, free of charge, ... provided that the above copyright
notice and this permission notice are included in all copies or substantial portions
of the Software."
