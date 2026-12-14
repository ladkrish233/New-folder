# Results: before and after

Same machine, same generator, same parameters (`bench/bench_storage.py`, seed 7, 180 days, 4 projects). "Before" is
commit d4b6a3a (`docs/perf/baseline.md`), "after" is this branch. Raw numbers: `bench/results-baseline.json`,
`bench/results-after.json`. Machine: Intel i5-14400 (16 threads), 64 GiB RAM, NVMe, Linux 7.0, Python 3.12.

| metric | 100k spans | 1M spans | 5M spans |
|---|---|---|---|
| ingest via `Ingestor` (spans/s) | 8,934 -> 7,218 (**-19%**) | 8,508 -> 7,111 (**-16%**) | 6,928 -> 7,060 (+2%) |
| ingest via HTTP POST, 4 clients (spans/s) | 9,699 -> 10,177 (+5%) | 4,304 -> 7,798 (+81%) | not run |
| list traces, first page p50 / p95 (ms) | 98.8 / 121 -> 1.3 / 2.4 | 1,060 / 1,322 -> 1.2 / 1.7 | 5,967 / 16,439 -> 1.4 / 2.5 |
| list traces, service filter p50 / p95 (ms) | 32.4 / 72.8 -> 1.2 / 1.3 | 355 / 755 -> 1.2 / 1.3 | 1,887 / 4,080 -> 1.3 / 1.9 |
| list traces, errors only p50 / p95 (ms) | 89.2 / 97.5 -> 2.3 / 2.6 | 973 / 1,056 -> 1.4 / 2.2 | 5,233 / 5,606 -> 1.5 / 2.3 |
| open one trace p50 / p95 (ms) | 83.7 / 86.9 -> 1.3 / 2.1 | 915 / 933 -> 1.3 / 2.3 | 4,931 / 4,999 -> 1.0 / 1.7 |
| sessions list p50 / p95 (ms) | 13.2 / 26.0 -> 3.3 / 4.0 | 141.7 / 315 -> 3.1 / 3.7 | 848 / 1,789 -> 7.0 / 13.6 |
| service-card / span page p50 / p95 (ms) | 32.8 / 42.0 -> 32.8 / 46.8 | 34.7 / 46.8 -> 33.5 / 45.6 | 34.9 / 47.8 -> 34.6 / 47.3 |
| `MAX_BYTES` cleanup to 70% (s) | 220 -> 0.3 | 600 (timed out, unfinished) -> 0.3 | not run -> 0.4 |
| DB size on disk (MiB) | 919 -> 555 (**-40%**) | 9,203 -> 4,422 (**-52%**) | 46,059 -> 21,206 (**-54%**) |
| idle RSS (MiB) | 52.9 -> 54.6 | 52.8 -> 54.4 | 52.9 -> 54.6 |
| RSS after the read run (MiB) | 67.5 -> 81.3 | 75.1 -> 110.4 | 101.0 -> 190.7 |

Docker image (`docker build -t openlogfire-viewer:test .`, both tags removed afterwards): **210 MB -> 213 MB**
(+3 MB: the new modules; no new dependency).

## Where nothing improved, or it got worse

- **Single-threaded ingest through `Ingestor` is 16-19% slower** at 100k and 1M. The writer now does more per span:
  zlib-compress content (packed on the submitting thread), recompute the trace summary row, update the hourly rollups,
  and route to a month shard. Over HTTP the same work overlaps across the request thread pool, and that path got faster
  (up to +81% at 1M, where the old single queue was shedding load with 7.5k `429` retries versus ~0.9k now).
  Run-to-run noise on this box is about +-8% (two HTTP 1M runs: 8,468 and 7,798 spans/s).
- **Service-card / span page: unchanged** (~33 ms). Its cost is the Python stats over up to 5000 spans, not the database.
- **Memory after reads is higher** (65-190 MiB more RSS): 64 MiB page cache per connection plus mmap'd shard pages count
  as resident. Idle RSS is the same (~54 MiB). The mapped pages are file-backed and reclaimable.
- **`MAX_BYTES` "70% in 0.3 s" is not a like-for-like win**: before, the loop deleted one span at a time and never finished
  at 1M; now it drops whole monthly files. The result is coarser (the oldest months go as a unit), not a different
  amount of work for the same outcome.
- 5M "after" numbers come from the first full run (code identical except the WAL size limit and the `MAX_BYTES` fix
  that were made after it, which affect disk size by under a few percent and the cleanup row). 100k and 1M were re-run
  on the final code. HTTP ingest at 5M was not run.

## Measured ceiling on this machine

- **Ingest: ~7,100-7,200 spans/s sustained** through the `Ingestor` (flat from 100k to 5M spans, ~9 KB of content
  per span on average), **~7,800-10,200 spans/s over HTTP** with four clients. That is ~600M spans/day if it never
  stopped; a realistic agent workload (~8 spans per trace) is ~900 traces/s.
- **List latency never exceeded 200 ms in any run, up to 5M spans in one DB**: first page p50 1.4 ms, p95 2.5 ms at 5M.
  A trace list reads the newest shard and stops when the page is full, so its cost does not grow with history.
  The number to give is therefore "not found up to 5M spans / 21 GB". What does grow with data:
  - a span-name text search that matches nothing scans every trace of the project: 70-73 ms p50 / 139-172 ms p95 at
    1M spans (~62k traces in the biggest project), linear, so ~200 ms p50 at roughly 170k traces (~1.4M spans) in one
    project. (extrapolated, not measured);
  - `?count=1` is a scan of every shard's `trace_summary` (6-10 ms at 1M);
  - the sessions list reads shards until it has 200 sessions (7 ms at 5M).
- **Many months**: the same 1M spans spread over 36 months (144 shard files): open-one-trace p50 2.0 ms, p95 7.6 ms
  (it probes shards newest first when the month is not hinted); first page p50 1.1 ms.
- **Disk**: ~4.4 KB per span on this data (21 GB for 5M spans), with content compressed 2.3x.
- Not measured: concurrent readers under write load, more than 4 projects writing at once, spans/s above 5M rows per
  project on a smaller disk, Windows.

## Scenarios that were run only on the final code

| scenario (1M spans) | result |
|---|---|
| 6 months, worst-case reads (`BENCH_EXTRA=1`) | text search no-match 73 / 172 ms (p50 / p95), `count=1` 6.4 / 10.4 ms |
| 36 months (`BENCH_SPREAD_DAYS=1080`) | open trace 2.0 / 7.6 ms, list 1.1 / 7.4 ms, text no-match 70 / 139 ms, `count=1` 10.2 / 13.1 ms |
