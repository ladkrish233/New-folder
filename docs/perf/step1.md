# Step 1: cheap wins on the single-file layout

Each change was applied on top of the previous one and re-measured with `bench/bench_storage.py`
(`--skip cleanup`, 100k and 1M spans; raw numbers in `bench/results-step1*.json`). Nothing was assumed.
Machine: Intel i5-14400 (16 threads), 64 GiB RAM, NVMe, Python 3.12.

### 100,000 spans

| step | ingest spans/s | list p50 ms | open trace p50 ms | sessions p50 ms | DB MiB | RSS after reads MiB |
|---|---|---|---|---|---|---|
| baseline | 8,934 | 98.8 | 83.7 | 13.2 | 919 | 67.5 |
| + summary table, keyset | 8,611 | 1.1 | 0.8 | 2.8 | 924 | 67.1 |
| + pragmas, coalescing | 9,922 | 1.1 | 0.9 | 2.9 | 924 | 115.4 |
| + zlib content | 6,367 | 1.1 | 0.8 | 2.8 | 550 | 124.6 |

### 1,000,000 spans

| step | ingest spans/s | list p50 ms | open trace p50 ms | sessions p50 ms | DB MiB | RSS after reads MiB |
|---|---|---|---|---|---|---|
| baseline | 8,508 | 1060.0 | 915.2 | 141.7 | 9,203 | 75.1 |
| + summary table, keyset | 8,053 | 1.1 | 0.9 | 30.6 | 9,249 | 69.4 |
| + pragmas, coalescing | 9,089 | 1.1 | 0.8 | 24.9 | 9,248 | 144.8 |
| + zlib content | 6,040 | 1.1 | 0.8 | 25.5 | 5,504 | 153.6 |

## What was kept and why

| change | verdict | evidence |
|---|---|---|
| `trace_summary` as a table recomputed per touched trace in the write transaction (replaces the view) | **kept** | open trace 84 ms -> 0.8 ms at 100k, 915 ms -> 0.9 ms at 1M; list 1060 ms -> 1.1 ms at 1M. Cost: ingest -5% (8508 -> 8053/s), +0.5% disk. |
| keyset pagination, `LIMIT` in SQL, no `COUNT(*)` unless `?count=1` | **kept** | the list no longer loads every trace; part of the same step above. `offset` still works for old callers (bounded to 10 000). |
| `cache_size=-65536`, `mmap_size=256 MiB`, `temp_store=MEMORY`, `wal_autocheckpoint=8000`, larger coalesced transactions (up to 4000 spans) | **kept** | ingest +15% (8611 -> 9922/s at 100k, 8053 -> 9089/s at 1M). Cost: RSS after reads 67 -> 115 MiB at 100k and 69 -> 145 MiB at 1M (page cache + mmap); idle RSS unchanged (53 MiB). |
| zlib (level 1) content blobs, packed on the ingest request thread | **kept, with a cost** | DB 924 -> 550 MiB at 100k and 9249 -> 5504 MiB at 1M (-40%). Ingest 9922 -> 6367/s when the writer compresses inside its transaction; moving the compression onto the submitting thread recovered part of it (7400/s at 100k in a single-threaded bench; HTTP requests are handled by a thread pool, so more of it overlaps there). Reads unchanged: decompression only happens when one span's content is opened. |
| `synchronous=NORMAL`, `journal_mode=WAL`, `busy_timeout` | already in place | not a change; WAL + NORMAL survives an application crash, a power cut can lose the last commits. |
| `executemany` + one transaction per batch | already in place | batches are now also coalesced (above). |

zlib level choice (300 chat payloads, 2-20 KB each): level 1 ratio 2.26 at 109 MB/s, level 3 2.30 at 103 MB/s,
level 6 2.46 at 61 MB/s, level 9 2.46 at 52 MB/s. Level 1 gives most of the ratio for half the CPU. The whole-DB
saving (1.68x) is lower than the content ratio because spans, attributes and indexes are not compressed.
Content shorter than 256 bytes is stored as plain text (the zlib header would cost more than it saves).
Rows written before compression existed stay readable: `typeof(content)` is `text` for those and `blob` for packed rows.

## EXPLAIN QUERY PLAN review (shard schema)

Every hot query was run through `EXPLAIN QUERY PLAN` on a shard built by the benchmark. All of them use an index or the
primary key; no index changes were needed beyond the ones below.

```
list newest        SCAN ts USING COVERING INDEX idx_ts_start
list keyset        SEARCH ts USING COVERING INDEX idx_ts_start (start_ns<?)
list service       SEARCH ts USING COVERING INDEX idx_ts_service (service_name=?)
list errors        SCAN ts USING INDEX idx_ts_errors           (partial index: error_count > 0)
list agent_only    SCAN ts USING COVERING INDEX idx_ts_agent   (partial index: is_agent = 1)
list time range    SEARCH ts USING COVERING INDEX idx_ts_start (start_ns>? AND start_ns<?)
open trace         SEARCH spans USING PRIMARY KEY (trace_id=?)
trace summary      SEARCH trace_summary USING PRIMARY KEY (trace_id=?)
content            SEARCH span_content USING INDEX ux_content (trace_id=? AND span_id=?)
sessions           SEARCH trace_summary USING INDEX idx_ts_session (session_id>?)   (view over trace_summary)
get_session        SEARCH trace_summary USING INDEX idx_ts_session (session_id=?)
service_spans      SEARCH spans USING INDEX idx_spans_service (service_name=?)
metrics            SEARCH rollup_hourly USING PRIMARY KEY (hour>? AND hour<?)
span-name search   SCAN ts USING COVERING INDEX idx_ts_start + SEARCH s EXISTS USING PRIMARY KEY   (LIKE '%x%' cannot use an index: slow by nature)
```

Indexes dropped from the old schema because the shard layout makes them redundant or unused: `idx_spans_trace_start`
(the primary key already clusters by trace), `idx_spans_session`, `idx_spans_start`, `idx_spans_received` (retention is now
by partition and by trace start). Fewer indexes means less write amplification. A keyset test with equal start times
(`test_keyset_pagination_with_equal_start_times`) guards the `(start_ns, trace_id)` tie-break.
