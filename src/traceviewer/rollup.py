"""Hourly rollups (the pre-computed result tables of the storage design).

One row per (hour, service, model, user, tag) inside each shard. Rows are adjusted in the same
transaction that writes the spans, by the *difference* between a span's new and old contribution, so
re-sent spans never double count. ``rebuild`` recomputes everything from the span rows; a test keeps the
two paths equal. Dashboards read these tables only (never the span rows).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Iterable

from . import identity
from .agentrun import _PROTOCOL

HOUR_S = 3600
LATENCY_EDGES_MS = (10, 50, 100, 250, 500, 1000, 2500, 5000, 10_000, 30_000, 60_000)  # upper edges; one more open bucket
N_BUCKETS = len(LATENCY_EDGES_MS) + 1
GROUPS = ("service", "model", "user", "tag")
_COLS = ("spans", "traces", "errors", "tokens_in", "tokens_out", "cost") + tuple(f"h{i}" for i in range(N_BUCKETS))

DDL = f"""
CREATE TABLE IF NOT EXISTS rollup_hourly (
    hour INTEGER NOT NULL,
    service TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT '',
    tag TEXT NOT NULL DEFAULT '',
    spans INTEGER NOT NULL DEFAULT 0,
    traces INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    {", ".join(f"h{i} INTEGER NOT NULL DEFAULT 0" for i in range(N_BUCKETS))},
    PRIMARY KEY (hour, service, model, user_id, tag)
) WITHOUT ROWID;
"""

_UPSERT = (
    f"INSERT INTO rollup_hourly (hour, service, model, user_id, tag, {', '.join(_COLS)}) VALUES (?, ?, ?, ?, ?, {', '.join('?' * len(_COLS))}) "
    f"ON CONFLICT(hour, service, model, user_id, tag) DO UPDATE SET {', '.join(f'{c} = {c} + excluded.{c}' for c in _COLS)}"
)


def _bucket(duration_ms: float) -> int:
    for i, edge in enumerate(LATENCY_EDGES_MS):
        if duration_ms <= edge:
            return i
    return N_BUCKETS - 1


def contribution(start_ns, end_ns, received_at_ms, service, model, error, tokens_in, tokens_out, cost,
                 parent_span_id, attributes) -> tuple[tuple, list[float]]:
    """(key, vector) of one span. Latency histogram counts root spans only (= end-to-end request latency)."""
    ns = start_ns if start_ns is not None else (received_at_ms or 0) * 1_000_000
    user = tag = ""
    if attributes and any(n in attributes for n in identity.NEEDLES):  # parse JSON only when a key can be there
        try:
            attrs = json.loads(attributes)
        except ValueError:
            attrs = {}
        if isinstance(attrs, dict):
            user, tag = identity.user_of(attrs) or "", (identity.tags_of(attrs) or [""])[0]
    vec = [0.0] * len(_COLS)
    vec[0] = 1
    root = parent_span_id is None
    vec[1] = 1 if root else 0
    vec[2] = 1 if error else 0
    vec[3], vec[4], vec[5] = tokens_in or 0, tokens_out or 0, cost or 0.0
    if root and start_ns is not None and end_ns is not None and end_ns >= start_ns:
        vec[6 + _bucket((end_ns - start_ns) / 1e6)] = 1
    return ((ns // 10**9 // HOUR_S * HOUR_S, service or "", model or "", user, tag), vec)


def span_contribution(s) -> tuple[tuple, list[float]]:
    return contribution(s.start_ns, s.end_ns, s.received_at, s.service_name, s.model, s.error, s.tokens_in, s.tokens_out,
                        s.cost, s.parent_span_id, s.attributes)


def apply_delta(conn: sqlite3.Connection, new: Iterable, old: Iterable) -> None:
    """Add the new contributions and subtract the old ones for the same span keys, in the caller's transaction."""
    acc: dict[tuple, list[float]] = {}
    for sign, items in ((1, new), (-1, old)):
        for key, vec in items:
            a = acc.setdefault(key, [0.0] * len(_COLS))
            for i, v in enumerate(vec):
                a[i] += sign * v
    rows = [(*k, *[int(v) if i != 5 else v for i, v in enumerate(vec)]) for k, vec in acc.items() if any(vec)]
    if rows:
        conn.executemany(_UPSERT, rows)
        hours = sorted({k[0] for k in acc})
        conn.execute(f"DELETE FROM rollup_hourly WHERE spans <= 0 AND hour IN ({','.join('?' * len(hours))})", hours)


TOOL_DDL = """
CREATE TABLE IF NOT EXISTS rollup_tool (
    hour INTEGER NOT NULL,
    tool TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, tool)
) WITHOUT ROWID;
"""


def tool_contribution(s) -> tuple[tuple, tuple[int, int]] | None:
    """((hour, tool), (calls, errors)) of a tool-call span, else None (protocol plumbing such as `tools/call` is not a tool)."""
    if s.operation_name != "execute_tool" and (s.semantic_kind != "tool" or _PROTOCOL.search(s.name or "")):
        return None
    ns = s.start_ns if s.start_ns is not None else (s.received_at or 0) * 1_000_000
    return (ns // 10**9 // HOUR_S * HOUR_S, (s.name or "").removeprefix("execute_tool ").strip()[:200] or "(unnamed)"), (1, 1 if s.error else 0)


def apply_tool_delta(conn: sqlite3.Connection, new: Iterable, old: Iterable) -> None:
    acc: dict[tuple, list[int]] = {}
    for sign, spans in ((1, new), (-1, old)):
        for s in spans:
            c = tool_contribution(s)
            if c:
                a = acc.setdefault(c[0], [0, 0])
                a[0] += sign * c[1][0]
                a[1] += sign * c[1][1]
    rows = [(*k, *v) for k, v in acc.items() if any(v)]
    if rows:
        conn.executemany("INSERT INTO rollup_tool (hour, tool, calls, errors) VALUES (?, ?, ?, ?) ON CONFLICT(hour, tool) DO UPDATE "
                         "SET calls = calls + excluded.calls, errors = errors + excluded.errors", rows)
        conn.execute("DELETE FROM rollup_tool WHERE calls <= 0")


def rebuild_tools(conn: sqlite3.Connection) -> None:
    """Recompute rollup_tool from the span rows, in the caller's transaction."""
    from .models import Span

    conn.execute("DELETE FROM rollup_tool")
    cur = conn.execute("SELECT name, operation_name, semantic_kind, error, start_ns, received_at FROM spans "
                       "WHERE operation_name = 'execute_tool' OR semantic_kind = 'tool'")
    while True:
        rows = cur.fetchmany(5000)
        if not rows:
            break
        apply_tool_delta(conn, (Span(b"", b"", name=r[0], operation_name=r[1], semantic_kind=r[2], error=bool(r[3]), start_ns=r[4],
                                     received_at=r[5]) for r in rows), ())


def backfill_identity(conn: sqlite3.Connection) -> None:
    """Fill trace_summary.user_id and trace_tag for traces stored before those existed (shard upgrade, caller's transaction)."""
    from .models import Span

    like = " OR ".join("attributes LIKE ?" for _ in identity.NEEDLES)
    by: dict[bytes, list] = {}
    for r in conn.execute(f"SELECT trace_id, start_ns, attributes FROM spans WHERE {like}", tuple(f"%{n}%" for n in identity.NEEDLES)):
        by.setdefault(r[0], []).append(Span(r[0], b"", start_ns=r[1], attributes=r[2]))
    for tid, spans in by.items():
        user, tags = identity.of_spans(spans)
        conn.execute("UPDATE trace_summary SET user_id = ? WHERE trace_id = ?", (user, tid))
        conn.executemany("INSERT OR IGNORE INTO trace_tag (tag, trace_id) VALUES (?, ?)", [(t, tid) for t in tags])


def rebuild(conn: sqlite3.Connection) -> int:
    """Recompute this shard's rollups from its span rows. Returns the number of rollup rows."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        rebuild_tools(conn)
        conn.execute("DELETE FROM rollup_hourly")
        cur = conn.execute("SELECT start_ns, end_ns, received_at, service_name, model, error, tokens_in, tokens_out, cost, "
                           "parent_span_id, attributes FROM spans")
        while True:
            rows = cur.fetchmany(5000)
            if not rows:
                break
            apply_delta(conn, (contribution(*r) for r in rows), ())
        n = conn.execute("SELECT COUNT(*) FROM rollup_hourly").fetchone()[0]
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return n


def _quantile(hist: list[int], q: float) -> float | None:
    """Upper edge (ms) of the bucket holding quantile q; None for the open last bucket or an empty histogram."""
    total = sum(hist)
    if not total:
        return None
    need, run = q * total, 0
    for i, c in enumerate(hist):
        run += c
        if run >= need:
            return float(LATENCY_EDGES_MS[i]) if i < len(LATENCY_EDGES_MS) else None
    return None


def query(conn: sqlite3.Connection, lo_s: int, hi_s: int, group_by: tuple[str, ...], interval_s: int) -> dict[tuple, list[float]]:
    """Sum of rollup rows with lo_s <= hour < hi_s, keyed by (bucket_start_s, *group values)."""
    cols = {"service": "service", "model": "model", "user": "user_id", "tag": "tag"}
    sel = "".join(f", {cols[g]}" for g in group_by)
    sql = (f"SELECT hour - hour % {interval_s} AS b{sel}, {', '.join(f'SUM({c})' for c in _COLS)} FROM rollup_hourly "
           f"WHERE hour >= ? AND hour < ? GROUP BY b{sel}")
    return {(r[0], *r[1:1 + len(group_by)]): list(r[1 + len(group_by):]) for r in conn.execute(sql, (lo_s, hi_s))}


def tools(conn: sqlite3.Connection, lo_s: int, hi_s: int) -> dict[str, list[int]]:
    return {r[0]: [r[1], r[2]] for r in conn.execute(
        "SELECT tool, SUM(calls), SUM(errors) FROM rollup_tool WHERE hour >= ? AND hour < ? GROUP BY tool", (lo_s, hi_s))}


def merge(into: dict[tuple, list[float]], part: dict[tuple, list[float]]) -> None:
    for k, v in part.items():
        cur = into.get(k)
        into[k] = list(v) if cur is None else [a + b for a, b in zip(cur, v)]


def render(rows: dict[tuple, list[float]], group_by: tuple[str, ...]) -> list[dict]:
    out = []
    for key in sorted(rows):
        v = rows[key]
        hist = [int(x) for x in v[6:]]
        out.append({"t": key[0], "group": dict(zip(group_by, key[1:])), "spans": int(v[0]), "traces": int(v[1]),
                    "errors": int(v[2]), "tokens_in": int(v[3]), "tokens_out": int(v[4]), "cost": v[5],
                    "latency_hist": hist, "latency_p50_ms": _quantile(hist, 0.5), "latency_p95_ms": _quantile(hist, 0.95)})
    return out
