# Research: Minimal OTLP → SQLite receiver (R2)

> Distilled from a research subagent. Ticket: #3.

## Wire contract

`POST /v1/traces`; body is `ExportTraceServiceRequest`. Two encodings of the same protobuf schema:
- `Content-Type: application/x-protobuf` (binary)
- `Content-Type: application/json` (proto3 JSON, with OTLP deviations)

OTLP JSON gotchas: `traceId`/`spanId` are **hex strings**, 64-bit ints (incl. `timeUnixNano`) are **decimal strings**, enum values are integers. Response must echo the request `Content-Type`; handle `Content-Encoding: gzip`.

## Decoding options

| Option | Deps | JSON correctness | Weight |
|---|---|---|---|
| `opentelemetry-proto` (binary) | `protobuf` | binary yes; JSON needs custom hex handling | smallest (~72 kB wheel) |
| `opentelemetry-proto` + `opentelemetry-proto-json` | protobuf, typing_extensions | both encodings, spec-correct | ~2 small wheels |
| `google.protobuf.json_format` | protobuf | wrong for hex IDs unless patched | avoid |

Do **not** hand-roll OTLP JSON — hex IDs and string int64 are the failure mode. Use `opentelemetry-proto-json` (Python) or, in Go, `ptraceotlp.UnmarshalProto`/`UnmarshalJSON`.

## Collector vs small service

The Collector's `otlp` receiver trivially gives gRPC+HTTP+JSON, **but there is no built-in SQLite exporter**. Writing to SQLite means a custom Go exporter (ocb build) or a second container — both contradict a single lightweight image. The Collector core image is ~46 MB and still can't persist to SQLite. **Recommendation: a small single-process service that decodes OTLP directly and writes to SQLite. Do not run the Collector.**

## Batching design (no external broker)

- One writer thread/goroutine owns the single write connection.
- Bounded in-memory `queue.Queue(maxsize=N)` for backpressure; on saturation return 429/503 so SDKs retry.
- `BEGIN IMMEDIATE` + one transaction per batch + `executemany` (prepared statement reuse).
- `PRAGMA journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`.
- Batches of ~100–1000 rows capture nearly all throughput benefit.
- `INSERT OR IGNORE` keyed on `(trace_id, span_id)` makes retries idempotent.
- Ack-after-enqueue is fine for a dev tool; ack-after-commit is a stricter option.

Benchmarks: default journal + `synchronous=FULL` ≈ 500 rows/s; WAL+NORMAL autocommit ≈ 88k/s; one transaction ≈ 1.6M/s; reused prepared stmt ≈ 2.4M/s.

## Minimal schema

```sql
CREATE TABLE spans (
    trace_id        BLOB    NOT NULL,          -- 16 bytes
    span_id         BLOB    NOT NULL,          -- 8 bytes
    parent_span_id  BLOB,
    name            TEXT    NOT NULL,
    kind            INTEGER,
    start_ns        INTEGER NOT NULL,
    end_ns          INTEGER,
    status_code     INTEGER,
    status_message  TEXT,
    service_name    TEXT,
    scope_name      TEXT,
    session_id      TEXT,                      -- extracted at ingest
    attributes      TEXT,                      -- JSON
    resource        TEXT,                      -- JSON
    received_at     INTEGER NOT NULL,
    PRIMARY KEY (trace_id, span_id)
) WITHOUT ROWID;

CREATE INDEX idx_spans_session ON spans (session_id, start_ns) WHERE session_id IS NOT NULL;
CREATE INDEX idx_spans_start   ON spans (start_ns);
CREATE INDEX idx_spans_service ON spans (service_name, start_ns);
```

Store IDs as BLOB (16B trace / 8B span), freeform data as JSON text. Extract session identity at ingest (configured attr: `gen_ai.conversation.id` or `session.id`). Keep spans sparse-tolerant (no over-constraining).

## Image size / stack

- Go static binary + `pdata` + `modernc.org/sqlite` (pure-Go): ~15–30 MB, <100 ms start. Smallest.
- Python `python:3.12-slim` + FastAPI/uvicorn + `opentelemetry-proto(-json)` + stdlib `sqlite3`: ~55–75 MB, ~0.6 s start. Pragmatic fallback.

## Implications for our design

1. HTTP-only first (`/v1/traces`, protobuf + JSON, gzip); gRPC later.
2. Use `opentelemetry-proto-json` — never hand-roll JSON.
3. One writer, bounded queue, `INSERT OR IGNORE`, WAL+NORMAL; document durability trade-off.
4. Extract `session_id` at ingest with a partial index.
5. Single-stage small image; Go static preferred, Python slim acceptable.

## Sources

- OTLP spec: https://opentelemetry.io/docs/specs/otlp
- opentelemetry-proto: https://pypi.org/project/opentelemetry-proto/
- opentelemetry-proto-json codec: https://github.com/open-telemetry/opentelemetry-python/tree/main/opentelemetry-proto-json
- ptraceotlp: https://pkg.go.dev/go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp
- Collector otlp receiver: https://github.com/open-telemetry/opentelemetry-collector/blob/main/receiver/otlpreceiver/README.md
- SQLite WAL: https://sqlite.org/wal.html
- SQLite insert benchmark: https://zeroexp.dev/library/sqlite-insert-transactions-benchmark
