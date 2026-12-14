# Baseline (before any storage change)

Measured on commit d4b6a3a (0.2.1 code with the tenancy schema, single SQLite file) by
`bench/bench_storage.py`; raw numbers in `bench/results-baseline.json`.

What the benchmark does: synthetic agent traces (`invoke_agent -> chat -> execute_tool -> chat`, 4-12
spans per trace, 2-20 KB of message text per chat span from a Zipf-like vocabulary, 4 projects, 3 services,
3% error traces, ~60% of traces in a session) spread chronologically over 180 days. Ingest goes
through `Ingestor.submit` (protobuf already decoded, so decode + normalize + write are timed) and through
HTTP `POST /v1/traces` (protobuf, 4 client threads, a real `python -m traceviewer serve` process; `429`
is retried). Reads are HTTP GETs against a real viewer started on the finished DB (60 samples or 45 s,
at least 3). Cleanup is `traceviewer cleanup` with `MAX_BYTES` = 70% of the DB (the old `RETENTION_DAYS`
works on ingest time, so a synthetic backfill cannot exercise it), 600 s timeout. Generated DBs lived under
`/tmp/claude-1003/bench` and were deleted.

Machine: Intel(R) Core(TM) i5-14400, 16 threads, 64069 MiB RAM, kernel 7.0.0-44-generic, Python 3.12.14.

| metric | 100,000 spans | 1,000,000 spans | 5,000,000 spans |
|---|---|---|---|
| ingest via Ingestor (spans/s) | 8,934 | 8,508 | 6,928 |
| ingest via HTTP POST (spans/s) | 9,699 | 4,304 | - |
| list traces, first page p50 / p95 (ms) | 98.8 / 121.2 | 1,060.0 / 1,322.2 | 5,966.9 / 16,438.9 |
| list traces, service filter p50 / p95 (ms) | 32.4 / 72.8 | 354.8 / 754.6 | 1,886.7 / 4,080.1 |
| list traces, errors only p50 / p95 (ms) | 89.2 / 97.5 | 973.0 / 1,056.0 | 5,233.3 / 5,606.4 |
| open one trace p50 / p95 (ms) | 83.7 / 86.9 | 915.2 / 933.0 | 4,930.7 / 4,998.6 |
| sessions list p50 / p95 (ms) | 13.2 / 26.0 | 141.7 / 315.1 | 847.9 / 1,788.8 |
| service-card / span page p50 / p95 (ms) | 32.8 / 42.0 | 34.7 / 46.8 | 34.9 / 47.8 |
| retention cleanup to 70% size (s) | 219.9 (ok) | 600.0 (TIMEOUT after 600s) | - |
| DB size on disk (MiB) | 919 | 9,203 | 46,059 |
| idle RSS (MiB) | 52.9 | 52.8 | 52.9 |
| RSS after reads (MiB) | 67.5 | 75.1 | 101.0 |

Notes

- 5M spans was feasible here (46 GB on disk, 12 min of ingest). HTTP ingest and cleanup were not run at
  5M (cleanup already timed out at 1M).
- Compressibility of the synthetic text is moderate (see results.md for the measured ratio); real LLM
  text usually compresses at least as well.
- The "service-card / span page" number is flat because that query already takes the newest 5000 spans
  of one service with a capped LIMIT; its cost is the Python stats, not the DB.

What the numbers say

- `get_trace_summary` and the list queries go through the `trace_summary` VIEW, which aggregates the whole
  project on every call: opening one trace takes 0.9 s at 1M spans and 4.9 s at 5M. That is the bottleneck.
- The trace list slices in Python after loading every trace of the project (`total`), so first page cost
  grows with the table (1 s at 1M, 6 s at 5M).
- `MAX_BYTES` cleanup deletes one span per transaction and re-measures size each time: 220 s for 100k
  spans, and it did not finish in 10 minutes at 1M.
- Ingest holds ~7-9k spans/s through the Ingestor; over HTTP at 1M the single writer falls behind four
  clients (7.5k `429` retries).
- Idle RSS ~53 MiB regardless of DB size.
