"""SQLite store: schema, idempotent span upsert, and read queries.

Uses only the stdlib ``sqlite3`` module. One connection, WAL journal, and a
``busy_timeout`` so a single writer plus concurrent readers behave predictably.
Read summaries are SQL views because traces are never finalized.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .models import SessionSummary, Span, TraceFilter, TraceSummary

_SCHEMA = """
CREATE TABLE IF NOT EXISTS spans (
    trace_id BLOB NOT NULL,
    span_id BLOB NOT NULL,
    parent_span_id BLOB,
    name TEXT,
    kind INTEGER,
    start_ns INTEGER,
    end_ns INTEGER,
    status INTEGER,
    service_name TEXT,
    scope_name TEXT,
    session_id TEXT,
    semantic_kind TEXT,
    operation_name TEXT,
    model TEXT,
    tokens_in INTEGER,
    tokens_out INTEGER,
    cost REAL,
    error INTEGER,
    attributes TEXT,
    resource TEXT,
    received_at INTEGER,
    PRIMARY KEY (trace_id, span_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS span_content (
    span_id BLOB PRIMARY KEY,
    content TEXT,
    content_bytes INTEGER
);

CREATE INDEX IF NOT EXISTS idx_spans_trace_start ON spans (trace_id, start_ns);
CREATE INDEX IF NOT EXISTS idx_spans_session ON spans (session_id, start_ns)
    WHERE session_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_spans_start ON spans (start_ns);
CREATE INDEX IF NOT EXISTS idx_spans_service ON spans (service_name, start_ns);

CREATE VIEW IF NOT EXISTS trace_summary AS
WITH trace_agg AS (
    SELECT
        trace_id,
        MIN(start_ns) AS start_ns,
        MAX(end_ns) AS end_ns,
        COUNT(*) AS span_count,
        COALESCE(SUM(CASE WHEN error THEN 1 ELSE 0 END), 0) AS error_count,
        SUM(tokens_in) AS tokens_in,
        SUM(tokens_out) AS tokens_out,
        SUM(cost) AS cost
    FROM spans
    GROUP BY trace_id
),
roots AS (
    SELECT
        s.trace_id,
        s.name,
        s.service_name,
        s.session_id,
        s.semantic_kind,
        ROW_NUMBER() OVER (
            PARTITION BY s.trace_id ORDER BY s.start_ns, s.span_id
        ) AS rn
    FROM spans s
    WHERE NOT EXISTS (
        SELECT 1 FROM spans p
        WHERE p.trace_id = s.trace_id AND p.span_id = s.parent_span_id
    )
)
SELECT
    a.trace_id,
    r.name AS root_name,
    r.service_name AS service_name,
    r.session_id AS session_id,
    r.semantic_kind AS root_semantic_kind,
    a.start_ns,
    a.end_ns,
    a.end_ns - a.start_ns AS duration_ns,
    a.span_count,
    a.error_count,
    a.tokens_in,
    a.tokens_out,
    a.cost
FROM trace_agg a
LEFT JOIN roots r ON r.trace_id = a.trace_id AND r.rn = 1;

CREATE VIEW IF NOT EXISTS session_summary AS
SELECT
    session_id,
    COUNT(DISTINCT trace_id) AS trace_count,
    COUNT(*) AS span_count,
    MIN(start_ns) AS start_ns,
    MAX(end_ns) AS end_ns,
    COALESCE(SUM(CASE WHEN error THEN 1 ELSE 0 END), 0) AS error_count
FROM spans
WHERE session_id IS NOT NULL
GROUP BY session_id;
"""

_SPAN_COLUMNS = (
    "trace_id, span_id, parent_span_id, name, kind, start_ns, end_ns, status, "
    "service_name, scope_name, session_id, semantic_kind, operation_name, model, "
    "tokens_in, tokens_out, cost, error, attributes, resource, received_at"
)

_UPSERT_SPAN = f"""
INSERT INTO spans ({_SPAN_COLUMNS})
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(trace_id, span_id) DO UPDATE SET
    parent_span_id = excluded.parent_span_id,
    name = excluded.name,
    kind = excluded.kind,
    start_ns = excluded.start_ns,
    end_ns = excluded.end_ns,
    status = excluded.status,
    service_name = excluded.service_name,
    scope_name = excluded.scope_name,
    session_id = excluded.session_id,
    semantic_kind = excluded.semantic_kind,
    operation_name = excluded.operation_name,
    model = excluded.model,
    tokens_in = excluded.tokens_in,
    tokens_out = excluded.tokens_out,
    cost = excluded.cost,
    error = excluded.error,
    attributes = excluded.attributes,
    resource = excluded.resource,
    received_at = excluded.received_at
"""

_UPSERT_CONTENT = """
INSERT INTO span_content (span_id, content, content_bytes)
VALUES (?, ?, ?)
ON CONFLICT(span_id) DO UPDATE SET
    content = excluded.content,
    content_bytes = excluded.content_bytes
"""

_TRACE_SUMMARY_COLUMNS = (
    "trace_id, root_name, service_name, session_id, root_semantic_kind, "
    "start_ns, end_ns, duration_ns, span_count, error_count, tokens_in, "
    "tokens_out, cost"
)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _span_row(span: Span) -> tuple:
    error = None if span.error is None else int(bool(span.error))
    received_at = span.received_at if span.received_at is not None else _now_ms()
    return (
        span.trace_id,
        span.span_id,
        span.parent_span_id,
        span.name,
        span.kind,
        span.start_ns,
        span.end_ns,
        span.status,
        span.service_name,
        span.scope_name,
        span.session_id,
        span.semantic_kind,
        span.operation_name,
        span.model,
        span.tokens_in,
        span.tokens_out,
        span.cost,
        error,
        span.attributes,
        span.resource,
        received_at,
    )


def _span_from_row(row: sqlite3.Row) -> Span:
    return Span(
        trace_id=row["trace_id"],
        span_id=row["span_id"],
        parent_span_id=row["parent_span_id"],
        name=row["name"],
        kind=row["kind"],
        start_ns=row["start_ns"],
        end_ns=row["end_ns"],
        status=row["status"],
        service_name=row["service_name"],
        scope_name=row["scope_name"],
        session_id=row["session_id"],
        semantic_kind=row["semantic_kind"],
        operation_name=row["operation_name"],
        model=row["model"],
        tokens_in=row["tokens_in"],
        tokens_out=row["tokens_out"],
        cost=row["cost"],
        error=None if row["error"] is None else bool(row["error"]),
        attributes=row["attributes"],
        resource=row["resource"],
        received_at=row["received_at"],
    )


def _trace_summary_from_row(row: sqlite3.Row) -> TraceSummary:
    return TraceSummary(
        trace_id=row["trace_id"],
        root_name=row["root_name"],
        service_name=row["service_name"],
        session_id=row["session_id"],
        root_semantic_kind=row["root_semantic_kind"],
        start_ns=row["start_ns"],
        end_ns=row["end_ns"],
        duration_ns=row["duration_ns"],
        span_count=row["span_count"],
        error_count=row["error_count"],
        tokens_in=row["tokens_in"],
        tokens_out=row["tokens_out"],
        cost=row["cost"],
    )


class Store:
    """Owns a single SQLite connection and exposes the storage seam."""

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._conn = self._connect()
        self._conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        parent = Path(self.db_path).parent
        if str(parent):
            parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None,
                               check_same_thread=False)  # FastAPI threadpool reads
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def journal_mode(self) -> str:
        return self._conn.execute("PRAGMA journal_mode").fetchone()[0]

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def upsert_spans(self, spans: list[Span]) -> int:
        if not spans:
            return 0
        rows = [_span_row(span) for span in spans]
        content_rows = [
            (span.span_id, span.content, len(span.content.encode("utf-8")))
            for span in spans
            if span.content is not None
        ]
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.executemany(_UPSERT_SPAN, rows)
            if content_rows:
                self._conn.executemany(_UPSERT_CONTENT, content_rows)
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        return len(rows)

    def get_trace(self, trace_id: bytes) -> list[Span]:
        rows = self._conn.execute(
            f"SELECT {_SPAN_COLUMNS} FROM spans "
            "WHERE trace_id = ? ORDER BY start_ns, span_id",
            (trace_id,),
        ).fetchall()
        return [_span_from_row(row) for row in rows]

    def get_span_content(self, span_id: bytes) -> str | None:
        row = self._conn.execute(
            "SELECT content FROM span_content WHERE span_id = ?", (span_id,)
        ).fetchone()
        return None if row is None else row["content"]

    def get_span_content_size(self, span_id: bytes) -> int | None:
        row = self._conn.execute(
            "SELECT content_bytes FROM span_content WHERE span_id = ?", (span_id,)
        ).fetchone()
        return None if row is None else row["content_bytes"]

    def list_traces(self, trace_filter: TraceFilter | None = None) -> list[TraceSummary]:
        trace_filter = trace_filter or TraceFilter()
        clauses: list[str] = []
        params: list[object] = []
        if trace_filter.start_ns is not None:
            clauses.append("ts.start_ns >= ?")
            params.append(trace_filter.start_ns)
        if trace_filter.end_ns is not None:
            clauses.append("ts.start_ns <= ?")
            params.append(trace_filter.end_ns)
        if trace_filter.service_name is not None:
            clauses.append("ts.service_name = ?")
            params.append(trace_filter.service_name)
        if trace_filter.error_only:
            clauses.append("ts.error_count > 0")
        if trace_filter.span_name_text:
            clauses.append(
                "EXISTS (SELECT 1 FROM spans s "
                "WHERE s.trace_id = ts.trace_id AND s.name LIKE ?)"
            )
            params.append(f"%{trace_filter.span_name_text}%")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT {_TRACE_SUMMARY_COLUMNS} FROM trace_summary ts {where} "
            "ORDER BY ts.start_ns DESC, ts.trace_id ASC"
        )
        rows = self._conn.execute(sql, params).fetchall()
        return [_trace_summary_from_row(row) for row in rows]

    def list_sessions(self) -> list[SessionSummary]:
        rows = self._conn.execute(
            "SELECT session_id, trace_count, span_count, start_ns, end_ns, "
            "error_count FROM session_summary ORDER BY start_ns DESC"
        ).fetchall()
        return [
            SessionSummary(
                session_id=row["session_id"],
                trace_count=row["trace_count"],
                span_count=row["span_count"],
                start_ns=row["start_ns"],
                end_ns=row["end_ns"],
                error_count=row["error_count"],
            )
            for row in rows
        ]

    def get_session(self, session_id: str) -> list[TraceSummary]:
        rows = self._conn.execute(
            f"SELECT {_TRACE_SUMMARY_COLUMNS} FROM trace_summary ts "
            "WHERE ts.session_id = ? ORDER BY ts.start_ns ASC, ts.trace_id ASC",
            (session_id,),
        ).fetchall()
        return [_trace_summary_from_row(row) for row in rows]

    def cleanup(
        self,
        retention_days: int | None = None,
        max_bytes: int | None = None,
        now_ms: int | None = None,
    ) -> int:
        """Apply retention; returns spans deleted. No limits set deletes nothing."""
        deleted = 0
        if retention_days is not None:
            cutoff = (now_ms if now_ms is not None else _now_ms()) - retention_days * 86_400_000
            deleted += self._delete_oldest("received_at < ?", (cutoff,), None)
        if max_bytes is not None:
            # shortcut: size = used pages (excludes free pages), one span per step (slow for huge DBs, batch then); VACUUM at the end shrinks the file
            while self._used_bytes() > max_bytes:
                n = self._delete_oldest("1", (), 1)
                if n == 0:
                    break
                deleted += n
        if deleted:
            self._conn.execute("VACUUM")
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return deleted

    def _used_bytes(self) -> int:
        q = lambda p: self._conn.execute(f"PRAGMA {p}").fetchone()[0]  # noqa: E731
        return (q("page_count") - q("freelist_count")) * q("page_size")

    def _delete_oldest(self, where: str, params: tuple, limit: int | None) -> int:
        pick = (
            f"SELECT trace_id, span_id FROM spans WHERE {where} "
            f"ORDER BY start_ns, span_id{f' LIMIT {limit}' if limit else ''}"
        )
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                f"DELETE FROM span_content WHERE span_id IN (SELECT span_id FROM ({pick}))", params
            )
            cur = self._conn.execute(
                f"DELETE FROM spans WHERE (trace_id, span_id) IN ({pick})", params
            )
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        return cur.rowcount
