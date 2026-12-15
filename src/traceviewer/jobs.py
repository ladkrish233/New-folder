"""In-process job runner for heavy reads (the async-job pattern): POST creates a job row, a small thread pool
runs it, clients poll ``GET .../jobs/<id>`` and download the result file. Jobs live in the catalog; results are
files under ``<data dir>/jobs`` and are removed after a TTL. Every lookup is scoped by project id."""

from __future__ import annotations

import csv
import json
import logging
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from . import datasets
from .models import TraceFilter

logger = logging.getLogger(__name__)
PAGE = 500
CSV_COLS = ["trace_id", "root_name", "service_name", "session_id", "start_ns", "end_ns", "duration_ns",
            "span_count", "error_count", "tokens_in", "tokens_out", "cost"]


class BadJob(ValueError):
    pass


MAX_ACTIVE = 10  # queued + running jobs per project


def _summary(t) -> dict:
    return {**{c: getattr(t, c) for c in CSV_COLS if c != "trace_id"}, "trace_id": t.trace_id.hex()}


def _span(s) -> dict:
    return {"span_id": s.span_id.hex(), "parent_span_id": s.parent_span_id.hex() if s.parent_span_id else None,
            "name": s.name, "start_ns": s.start_ns, "end_ns": s.end_ns, "error": bool(s.error), "model": s.model,
            "operation_name": s.operation_name, "tokens_in": s.tokens_in, "tokens_out": s.tokens_out, "cost": s.cost}


def validate_export(params: dict) -> dict:
    fmt = params.get("format", "jsonl")
    if fmt not in ("jsonl", "csv"):
        raise BadJob("format must be jsonl or csv")
    if fmt == "csv" and params.get("include_spans"):
        raise BadJob("include_spans needs format jsonl")
    out = {"format": fmt, "include_spans": bool(params.get("include_spans")), "error_only": bool(params.get("error_only"))}
    for k in ("start_ns", "end_ns", "max_rows"):
        if params.get(k) is not None:
            if not isinstance(params[k], int) or isinstance(params[k], bool) or params[k] < 0:
                raise BadJob(f"{k} must be a non-negative integer")
            out[k] = params[k]
    for k in ("service", "q"):
        if params.get(k) is not None:
            if not isinstance(params[k], str):
                raise BadJob(f"{k} must be a string")
            out[k] = params[k]
    return out


def export_traces(store, project_id: int, params: dict, out_path: str, progress: Callable[[int], None]) -> None:
    """Stream filtered traces page by page into a file: memory stays at one page whatever the result size."""
    f = TraceFilter(params.get("start_ns"), params.get("end_ns"), params.get("service"), params["error_only"], params.get("q"))
    limit, n, after = params.get("max_rows"), 0, None
    with open(out_path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, CSV_COLS) if params["format"] == "csv" else None
        if w:
            w.writeheader()
        while limit is None or n < limit:
            page = store.list_traces(project_id, f, min(PAGE, (limit - n) if limit is not None else PAGE), after)
            if not page:
                break
            for t in page:
                row = _summary(t)
                if w:
                    w.writerow({k: datasets._cell(v) if isinstance(v, str) else v for k, v in row.items()})
                else:
                    if params["include_spans"]:
                        row["spans"] = [_span(s) for s in store.get_trace(project_id, t.trace_id)]
                    fh.write(json.dumps(row) + "\n")
            n += len(page)
            after = (page[-1].start_ns if page[-1].start_ns is not None else 0, page[-1].trace_id)
            progress(n)


def validate_dataset_export(params: dict) -> dict:
    fmt = params.get("format", "json")
    if fmt not in ("json", "csv"):
        raise BadJob("format must be json or csv")
    did = params.get("dataset_id")
    if not isinstance(did, int) or isinstance(did, bool) or did < 1:
        raise BadJob("dataset_id must be a positive integer")
    return {"format": fmt, "dataset_id": did}


def export_dataset(store, project_id: int, params: dict, out_path: str, progress: Callable[[int], None]) -> None:
    """Stream a dataset of this project to a file (a dataset of another project fails as 'not found')."""
    from . import datasets

    with open(out_path, "w", encoding="utf-8", newline="") as fh:
        datasets.export(store, project_id, params["dataset_id"], params["format"], fh, progress)


def purge_jobs(store, ttl_s: int, now: float | None = None) -> int:
    """Delete finished jobs older than the TTL together with their result files."""
    cutoff = int((now if now is not None else time.time()) - ttl_s)
    with store.catalog() as c:
        rows = c.execute("SELECT id, result_path FROM jobs WHERE finished_at IS NOT NULL AND finished_at < ?", (cutoff,)).fetchall()
        c.executemany("DELETE FROM jobs WHERE id = ?", [(r[0],) for r in rows])
    for r in rows:
        if r[1] and os.path.exists(r[1]):
            os.remove(r[1])
    return len(rows)


def _validate_eval(params: dict) -> dict:
    from . import evals

    return evals.validate_run(params)


def _run_eval(*a) -> None:
    from . import evals

    evals.run(*a)


KINDS: dict[str, tuple[Callable, Callable]] = {"export_traces": (validate_export, export_traces),
                                               "export_dataset": (validate_dataset_export, export_dataset),
                                               "run_eval": (_validate_eval, _run_eval)}


class JobRunner:
    def __init__(self, store, workers: int = 2, ttl_s: int = 86_400):
        self.store, self.ttl_s = store, ttl_s
        self.dir = store.data_dir / "jobs"
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="job")
        with store.catalog() as c:  # whatever was running when the process stopped will never finish
            c.execute("UPDATE jobs SET status = 'error', error = 'interrupted by restart', finished_at = ? "
                      "WHERE status IN ('queued', 'running')", (int(time.time()),))

    def submit(self, kind: str, project_id: int, params: dict) -> dict:
        if kind not in KINDS:
            raise BadJob(f"unknown job kind {kind!r}; known: {', '.join(KINDS)}")
        clean = KINDS[kind][0](params or {})
        self.purge_expired()
        with self.store.catalog() as c:
            active = c.execute("SELECT COUNT(*) FROM jobs WHERE project_id = ? AND status IN ('queued', 'running')", (project_id,)).fetchone()[0]
        if active >= MAX_ACTIVE:
            raise BadJob("too many active jobs for this project; wait for one to finish")
        jid = secrets.token_hex(12)
        with self.store.catalog() as c:
            c.execute("INSERT INTO jobs (id, kind, project_id, status, params, created_at) VALUES (?, ?, ?, 'queued', ?, ?)",
                      (jid, kind, project_id, json.dumps(clean), int(time.time())))
        self._pool.submit(self._run, jid, kind, project_id, clean)
        return self.get(project_id, jid)

    def _set(self, jid: str, **cols) -> None:
        with self.store.catalog() as c:
            c.execute(f"UPDATE jobs SET {', '.join(k + ' = ?' for k in cols)} WHERE id = ?", (*cols.values(), jid))

    def _run(self, jid: str, kind: str, project_id: int, params: dict) -> None:
        self._set(jid, status="running", started_at=int(time.time()))
        self.dir.mkdir(parents=True, exist_ok=True)
        path = str(self.dir / f"{jid}.{params.get('format', 'out')}")
        try:
            KINDS[kind][1](self.store, project_id, params, path, lambda n: self._set(jid, progress=n))
            self._set(jid, status="done", result_path=path, result_name=f"{kind}-{jid[:8]}.{params.get('format', 'out')}",
                      finished_at=int(time.time()))
        except Exception as e:
            logger.exception("job %s failed", jid)
            self._set(jid, status="error", error=str(e)[:500], finished_at=int(time.time()))
            if os.path.exists(path):
                os.remove(path)

    def get(self, project_id: int, job_id: str) -> dict | None:
        """The job if it belongs to this project, else None (a foreign id looks the same as a missing one)."""
        with self.store.catalog() as c:
            r = c.execute("SELECT id, kind, status, progress, error, created_at, started_at, finished_at, result_path "
                          "FROM jobs WHERE id = ? AND project_id = ?", (job_id, project_id)).fetchone()
        if r is None:
            return None
        d = {k: r[k] for k in r.keys() if k != "result_path"}
        d["result_ready"] = r["status"] == "done" and bool(r["result_path"]) and os.path.exists(r["result_path"])
        return d

    def result(self, project_id: int, job_id: str) -> tuple[str, str] | None:
        with self.store.catalog() as c:
            r = c.execute("SELECT result_path, result_name FROM jobs WHERE id = ? AND project_id = ? AND status = 'done'",
                          (job_id, project_id)).fetchone()
        return (r[0], r[1]) if r and r[0] and os.path.exists(r[0]) else None

    def list(self, project_id: int, limit: int = 50) -> list[dict]:
        with self.store.catalog() as c:
            ids = [r[0] for r in c.execute("SELECT id FROM jobs WHERE project_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                                           (project_id, limit))]
        return [j for j in (self.get(project_id, i) for i in ids) if j]

    def purge_expired(self, now: float | None = None) -> int:
        return purge_jobs(self.store, self.ttl_s, now)

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
