"""SQLite store: schema, idempotent span upsert, and read queries.

Uses only the stdlib ``sqlite3`` module. One connection, WAL journal, and a
``busy_timeout`` so a single writer plus concurrent readers behave predictably.
Read summaries are SQL views because traces are never finalized.
"""

from __future__ import annotations

import logging
import sqlite3
import time
import zlib
from pathlib import Path

from .agentrun import AGENT_KINDS, AGENT_OPS
from .models import SessionSummary, Span, TraceFilter, TraceSummary

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2  # PRAGMA user_version; bump + add a step in migrate() to change the schema
DEFAULT_ORG_ID = DEFAULT_PROJECT_ID = 1  # the implicit organization `local` / project `default`

_TENANCY = """
CREATE TABLE IF NOT EXISTS organizations (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS memberships (
    user_id INTEGER NOT NULL REFERENCES users(id),
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    role TEXT NOT NULL CHECK (role IN ('owner', 'admin', 'member', 'viewer')),
    PRIMARY KEY (user_id, org_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    name TEXT NOT NULL,
    slug TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE (org_id, slug)
);
CREATE TABLE IF NOT EXISTS tokens (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    kind TEXT NOT NULL CHECK (kind IN ('write', 'read')),
    name TEXT NOT NULL,
    token_prefix TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    last_used_at INTEGER,
    revoked_at INTEGER
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS invites (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    email TEXT NOT NULL,
    role TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tokens_project ON tokens (project_id);
CREATE INDEX IF NOT EXISTS idx_projects_org ON projects (org_id);
"""

_SPANS = """
CREATE TABLE spans (
    project_id INTEGER NOT NULL,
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
    PRIMARY KEY (project_id, trace_id, span_id)
) WITHOUT ROWID;

CREATE TABLE span_content (
    project_id INTEGER NOT NULL,
    trace_id BLOB NOT NULL,
    span_id BLOB NOT NULL,
    content TEXT,
    content_bytes INTEGER,
    PRIMARY KEY (project_id, trace_id, span_id)
) WITHOUT ROWID;
"""

_INDEXES_VIEWS = """
CREATE INDEX IF NOT EXISTS idx_spans_trace_start ON spans (project_id, trace_id, start_ns);
CREATE INDEX IF NOT EXISTS idx_spans_session ON spans (project_id, session_id, start_ns)
    WHERE session_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_spans_start ON spans (project_id, start_ns);
CREATE INDEX IF NOT EXISTS idx_spans_service ON spans (project_id, service_name, start_ns);
CREATE INDEX IF NOT EXISTS idx_spans_received ON spans (received_at);

CREATE TABLE IF NOT EXISTS trace_summary (
    project_id INTEGER NOT NULL,
    trace_id BLOB NOT NULL,
    root_name TEXT,
    service_name TEXT,
    session_id TEXT,
    root_semantic_kind TEXT,
    start_ns INTEGER,
    end_ns INTEGER,
    duration_ns INTEGER,
    span_count INTEGER NOT NULL,
    error_count INTEGER NOT NULL,
    tokens_in INTEGER,
    tokens_out INTEGER,
    cost REAL,
    is_agent INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project_id, trace_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_ts_start ON trace_summary (project_id, start_ns DESC, trace_id);
CREATE INDEX IF NOT EXISTS idx_ts_service ON trace_summary (project_id, service_name, start_ns DESC, trace_id);
CREATE INDEX IF NOT EXISTS idx_ts_errors ON trace_summary (project_id, start_ns DESC, trace_id) WHERE error_count > 0;
CREATE INDEX IF NOT EXISTS idx_ts_agent ON trace_summary (project_id, start_ns DESC, trace_id) WHERE is_agent = 1;
CREATE INDEX IF NOT EXISTS idx_ts_session ON trace_summary (project_id, session_id) WHERE session_id IS NOT NULL;

CREATE VIEW session_summary AS
SELECT
    project_id,
    session_id,
    COUNT(*) AS trace_count,
    SUM(span_count) AS span_count,
    MIN(start_ns) AS start_ns,
    MAX(end_ns) AS end_ns,
    SUM(error_count) AS error_count
FROM trace_summary
WHERE session_id IS NOT NULL
GROUP BY project_id, session_id;
"""

_OLD_COLS = (
    "trace_id, span_id, parent_span_id, name, kind, start_ns, end_ns, status, "
    "service_name, scope_name, session_id, semantic_kind, operation_name, model, "
    "tokens_in, tokens_out, cost, error, attributes, resource, received_at"
)


def _run(conn: sqlite3.Connection, script: str) -> None:
    """Execute a multi-statement script statement by statement (executescript would COMMIT)."""
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            conn.execute(buf)
            buf = ""


def _has_col(conn: sqlite3.Connection, table: str, col: str) -> bool:
    return any(r[1] == col for r in conn.execute(f"PRAGMA table_info({table})"))


def migrate(conn: sqlite3.Connection) -> None:
    """Bring any database (new, 0.1 or 0.2.x) to SCHEMA_VERSION in one transaction, keeping spans.

    Existing spans land in organization `local` / project `default`. BEGIN IMMEDIATE + a version
    re-check inside makes concurrent first opens (viewer + ingest writer) safe.
    """
    if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
            conn.execute("COMMIT")
            return
        _run(conn, "DROP VIEW IF EXISTS trace_summary;\nDROP VIEW IF EXISTS session_summary;\n")
        if _has_col(conn, "span_content", "span_id") and not _has_col(conn, "span_content", "trace_id"):
            # shortcut: pre-0.1 span_id-only table cannot be re-keyed (no trace_id); content is dropped
            conn.execute("DROP TABLE span_content")
        _run(conn, _TENANCY)
        now = int(time.time())
        conn.execute("INSERT OR IGNORE INTO organizations (id, name, slug) VALUES (?, 'local', 'local')",
                     (DEFAULT_ORG_ID,))
        conn.execute("INSERT OR IGNORE INTO projects (id, org_id, name, slug, created_at) "
                     "VALUES (?, ?, 'default', 'default', ?)", (DEFAULT_PROJECT_ID, DEFAULT_ORG_ID, now))
        old_spans = _has_col(conn, "spans", "trace_id") and not _has_col(conn, "spans", "project_id")
        old_content = _has_col(conn, "span_content", "trace_id") and not _has_col(conn, "span_content", "project_id")
        if old_spans:
            conn.execute("ALTER TABLE spans RENAME TO spans_old")
        if old_content:
            conn.execute("ALTER TABLE span_content RENAME TO span_content_old")
        if old_spans or old_content or not _has_col(conn, "spans", "project_id"):
            _run(conn, _SPANS)
        if old_spans:
            conn.execute(f"INSERT INTO spans (project_id, {_OLD_COLS}) "
                         f"SELECT ?, {_OLD_COLS} FROM spans_old", (DEFAULT_PROJECT_ID,))
            conn.execute("DROP TABLE spans_old")
        if old_content:
            conn.execute("INSERT INTO span_content (project_id, trace_id, span_id, content, content_bytes) "
                         "SELECT ?, trace_id, span_id, content, content_bytes FROM span_content_old",
                         (DEFAULT_PROJECT_ID,))
            conn.execute("DROP TABLE span_content_old")
        _run(conn, _INDEXES_VIEWS)
        conn.execute(_BACKFILL_SUMMARY)  # empty table on every path that reaches here; spans never finalize
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


_SPAN_COLUMNS = (
    "trace_id, span_id, parent_span_id, name, kind, start_ns, end_ns, status, "
    "service_name, scope_name, session_id, semantic_kind, operation_name, model, "
    "tokens_in, tokens_out, cost, error, attributes, resource, received_at"
)

_UPSERT_SPAN = f"""
INSERT INTO spans (project_id, {_SPAN_COLUMNS})
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(project_id, trace_id, span_id) DO UPDATE SET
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
INSERT INTO span_content (project_id, trace_id, span_id, content, content_bytes)
VALUES (?, ?, ?, ?, ?)
ON CONFLICT(project_id, trace_id, span_id) DO UPDATE SET
    content = excluded.content,
    content_bytes = excluded.content_bytes
"""

_TRACE_SUMMARY_COLUMNS = (
    "trace_id, root_name, service_name, session_id, root_semantic_kind, "
    "start_ns, end_ns, duration_ns, span_count, error_count, tokens_in, "
    "tokens_out, cost"
)


def _agent_sql(alias: str) -> str:
    """SQL twin of agentrun.is_agent_span (a test keeps them in step)."""
    ops, kinds = ",".join(f"'{o}'" for o in AGENT_OPS), ",".join(f"'{k}'" for k in AGENT_KINDS)
    return f"({alias}.operation_name IN ({ops}) OR {alias}.semantic_kind IN ({kinds}))"


_AGG = (
    "MIN(start_ns) AS start_ns, MAX(end_ns) AS end_ns, COUNT(*) AS span_count, "
    "COALESCE(SUM(CASE WHEN error THEN 1 ELSE 0 END), 0) AS error_count, SUM(tokens_in) AS tokens_in, "
    f"SUM(tokens_out) AS tokens_out, SUM(cost) AS cost, MAX(CASE WHEN {_agent_sql('spans')} THEN 1 ELSE 0 END) AS is_agent"
)
_SUMMARY_COLS = (
    "project_id, trace_id, root_name, service_name, session_id, root_semantic_kind, start_ns, end_ns, "
    "duration_ns, span_count, error_count, tokens_in, tokens_out, cost, is_agent"
)
_ROOT_PICK = (
    "SELECT s.name, s.service_name, s.session_id, s.semantic_kind FROM spans s WHERE s.project_id = ? AND s.trace_id = ? "
    "AND NOT EXISTS (SELECT 1 FROM spans p WHERE p.project_id = s.project_id AND p.trace_id = s.trace_id "
    "AND p.span_id = s.parent_span_id) ORDER BY s.start_ns, s.span_id LIMIT 1"
)
# Recompute one trace's summary row from its spans (idempotent, so re-ingested spans never double count).
_REFRESH_SUMMARY = (
    f"INSERT OR REPLACE INTO trace_summary ({_SUMMARY_COLS}) "
    f"SELECT ?, ?, r.name, r.service_name, r.session_id, r.semantic_kind, a.start_ns, a.end_ns, a.end_ns - a.start_ns, "
    f"a.span_count, a.error_count, a.tokens_in, a.tokens_out, a.cost, a.is_agent "
    f"FROM (SELECT {_AGG} FROM spans WHERE project_id = ? AND trace_id = ?) a LEFT JOIN ({_ROOT_PICK}) r"
)
_BACKFILL_SUMMARY = (
    f"INSERT OR REPLACE INTO trace_summary ({_SUMMARY_COLS}) "
    "SELECT a.project_id, a.trace_id, r.name, r.service_name, r.session_id, r.semantic_kind, a.start_ns, a.end_ns, "
    "a.end_ns - a.start_ns, a.span_count, a.error_count, a.tokens_in, a.tokens_out, a.cost, a.is_agent FROM "
    f"(SELECT project_id, trace_id, {_AGG} FROM spans GROUP BY project_id, trace_id) a "
    "LEFT JOIN (SELECT project_id, trace_id, name, service_name, session_id, semantic_kind, ROW_NUMBER() OVER ("
    "PARTITION BY project_id, trace_id ORDER BY start_ns, span_id) AS rn FROM spans s WHERE NOT EXISTS ("
    "SELECT 1 FROM spans p WHERE p.project_id = s.project_id AND p.trace_id = s.trace_id AND p.span_id = s.parent_span_id)) r "
    "ON r.project_id = a.project_id AND r.trace_id = a.trace_id AND r.rn = 1"
)


COMPRESS_MIN = 256  # below this the zlib header costs more than it saves
ZLIB_LEVEL = 1


def pack_content(text: str) -> str | bytes:
    """New rows: zlib BLOB. Short text and every row written before compression stay TEXT; typeof() tells them apart."""
    raw = text.encode("utf-8")
    return zlib.compress(raw, ZLIB_LEVEL) if len(raw) >= COMPRESS_MIN else text


def pack_span(span: Span) -> Span:
    """Pack ``span.content`` in place (idempotent). The ingest request thread does this so compression runs in
    parallel with the writer instead of inside its transaction."""
    if isinstance(span.content, str):
        span.content_size = len(span.content.encode("utf-8"))
        span.content = pack_content(span.content)
    return span


def unpack_content(value: str | bytes | None) -> str | None:
    return zlib.decompress(value).decode("utf-8") if isinstance(value, bytes) else value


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
        migrate(self._conn)

    def _connect(self) -> sqlite3.Connection:
        parent = Path(self.db_path).parent
        if str(parent):
            parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None,
                               check_same_thread=False)  # FastAPI threadpool reads
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")  # WAL + NORMAL: durable across app crashes; a power cut may lose the last commits
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA cache_size=-65536")  # 64 MiB page cache per connection
        conn.execute("PRAGMA mmap_size=268435456")  # reads served from the OS page cache via mmap
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA wal_autocheckpoint=8000")  # ~32 MiB WAL: fewer checkpoints under blob-heavy ingest
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def journal_mode(self) -> str:
        return self._conn.execute("PRAGMA journal_mode").fetchone()[0]

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def upsert_spans(self, project_id: int, spans: list[Span]) -> int:
        """Write spans into one project; the same ids from another project stay separate rows."""
        if not spans:
            return 0
        rows = [(project_id, *_span_row(span)) for span in spans]
        content_rows = [
            (project_id, span.trace_id, span.span_id, pack_span(span).content, span.content_size)
            for span in spans
            if span.content is not None
        ]
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.executemany(_UPSERT_SPAN, rows)
            touched = {span.trace_id for span in spans}
            self._conn.executemany(_REFRESH_SUMMARY, [(project_id, t, project_id, t, project_id, t) for t in touched])
            if content_rows:
                self._conn.executemany(_UPSERT_CONTENT, content_rows)
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        return len(rows)

    def get_trace(self, project_id: int, trace_id: bytes) -> list[Span]:
        rows = self._conn.execute(
            f"SELECT {_SPAN_COLUMNS} FROM spans "
            "WHERE project_id = ? AND trace_id = ? ORDER BY start_ns, span_id",
            (project_id, trace_id),
        ).fetchall()
        return [_span_from_row(row) for row in rows]

    def service_spans(self, project_id: int, service: str | None, limit: int = 5000) -> list[Span]:
        """Newest agent spans of one service (stats window); shortcut: capped, not time-bounded."""
        rows = self._conn.execute(
            f"SELECT {_SPAN_COLUMNS} FROM spans WHERE project_id = ? AND service_name IS ? AND {_agent_sql('spans')} "
            "ORDER BY start_ns DESC LIMIT ?",
            (project_id, service, limit)).fetchall()
        return [_span_from_row(r) for r in rows]

    def get_span_content(self, project_id: int, trace_id: bytes, span_id: bytes) -> str | None:
        row = self._conn.execute(
            "SELECT content FROM span_content WHERE project_id = ? AND trace_id = ? AND span_id = ?",
            (project_id, trace_id, span_id),
        ).fetchone()
        return None if row is None else unpack_content(row["content"])

    def get_span_content_size(self, project_id: int, trace_id: bytes, span_id: bytes) -> int | None:
        row = self._conn.execute(
            "SELECT content_bytes FROM span_content WHERE project_id = ? AND trace_id = ? AND span_id = ?",
            (project_id, trace_id, span_id),
        ).fetchone()
        return None if row is None else row["content_bytes"]

    def get_trace_summary(self, project_id: int, trace_id: bytes) -> TraceSummary | None:
        row = self._conn.execute(
            f"SELECT {_TRACE_SUMMARY_COLUMNS} FROM trace_summary WHERE project_id = ? AND trace_id = ?",
            (project_id, trace_id)
        ).fetchone()
        return None if row is None else _trace_summary_from_row(row)

    def _trace_where(self, project_id: int, f: TraceFilter) -> tuple[str, list]:
        clauses: list[str] = ["ts.project_id = ?"]
        params: list[object] = [project_id]
        if f.start_ns is not None:
            clauses.append("ts.start_ns >= ?")
            params.append(f.start_ns)
        if f.end_ns is not None:
            clauses.append("ts.start_ns <= ?")
            params.append(f.end_ns)
        if f.service_name is not None:
            clauses.append("ts.service_name = ?")
            params.append(f.service_name)
        if f.agent_only:
            clauses.append("ts.is_agent = 1")
        if f.error_only:
            clauses.append("ts.error_count > 0")
        if f.span_name_text:
            clauses.append("EXISTS (SELECT 1 FROM spans s WHERE s.project_id = ts.project_id "
                           "AND s.trace_id = ts.trace_id AND s.name LIKE ?)")
            params.append(f"%{f.span_name_text}%")
        return " AND ".join(clauses), params

    def list_traces(self, project_id: int, trace_filter: TraceFilter | None = None, limit: int | None = None,
                    after: tuple[int, bytes] | None = None) -> list[TraceSummary]:
        """Newest first. ``after`` = (start_ns, trace_id) of the last row seen: keyset pagination, no OFFSET."""
        where, params = self._trace_where(project_id, trace_filter or TraceFilter())
        if after is not None:
            where += " AND (ts.start_ns < ? OR (ts.start_ns = ? AND ts.trace_id > ?))"
            params += [after[0], after[0], after[1]]
        sql = f"SELECT {_TRACE_SUMMARY_COLUMNS} FROM trace_summary ts WHERE {where} ORDER BY ts.start_ns DESC, ts.trace_id ASC"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        return [_trace_summary_from_row(row) for row in self._conn.execute(sql, params)]

    def count_traces(self, project_id: int, trace_filter: TraceFilter | None = None) -> int:
        where, params = self._trace_where(project_id, trace_filter or TraceFilter())
        return self._conn.execute(f"SELECT COUNT(*) FROM trace_summary ts WHERE {where}", params).fetchone()[0]

    def list_sessions(self, project_id: int) -> list[SessionSummary]:
        rows = self._conn.execute(
            "SELECT session_id, trace_count, span_count, start_ns, end_ns, "
            "error_count FROM session_summary WHERE project_id = ? ORDER BY start_ns DESC",
            (project_id,),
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

    def get_session(self, project_id: int, session_id: str) -> list[TraceSummary]:
        rows = self._conn.execute(
            f"SELECT {_TRACE_SUMMARY_COLUMNS} FROM trace_summary ts "
            "WHERE ts.project_id = ? AND ts.session_id = ? ORDER BY ts.start_ns ASC, ts.trace_id ASC",
            (project_id, session_id),
        ).fetchall()
        return [_trace_summary_from_row(row) for row in rows]

    def cleanup(
        self,
        retention_days: int | None = None,
        max_bytes: int | None = None,
        now_ms: int | None = None,
    ) -> int:
        """Apply retention; returns spans deleted. No limits set deletes nothing.
        Retries a few times if another writer holds the lock."""
        for attempt in range(4):
            try:
                return self._cleanup(retention_days, max_bytes, now_ms)
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or attempt == 3:
                    raise
                time.sleep(0.5 * (attempt + 1))
        return 0  # unreachable

    def _cleanup(self, retention_days, max_bytes, now_ms) -> int:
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
            try:  # space reclaim is best effort; the deletes already committed
                self._conn.execute("VACUUM")
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                logger.warning("cleanup: vacuum skipped (database busy)")
        return deleted

    def _used_bytes(self) -> int:
        q = lambda p: self._conn.execute(f"PRAGMA {p}").fetchone()[0]  # noqa: E731
        return (q("page_count") - q("freelist_count")) * q("page_size")

    def _delete_oldest(self, where: str, params: tuple, limit: int | None) -> int:
        pick = (
            f"SELECT project_id, trace_id, span_id FROM spans WHERE {where} "
            f"ORDER BY start_ns, span_id{f' LIMIT {limit}' if limit else ''}"
        )
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            touched = self._conn.execute(f"SELECT DISTINCT project_id, trace_id FROM ({pick})", params).fetchall()
            self._conn.execute(
                f"DELETE FROM span_content WHERE (project_id, trace_id, span_id) IN ({pick})", params
            )
            cur = self._conn.execute(
                f"DELETE FROM spans WHERE (project_id, trace_id, span_id) IN ({pick})", params
            )
            for p, t in touched:  # summaries follow their spans: gone with the last span, recomputed otherwise
                if self._conn.execute("SELECT 1 FROM spans WHERE project_id = ? AND trace_id = ? LIMIT 1", (p, t)).fetchone():
                    self._conn.execute(_REFRESH_SUMMARY, (p, t, p, t, p, t))
                else:
                    self._conn.execute("DELETE FROM trace_summary WHERE project_id = ? AND trace_id = ?", (p, t))
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        return cur.rowcount
