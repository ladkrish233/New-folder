"""Datasets: named collections of (input, expected output) items, usually captured from a trace or span.

Small, long-lived and project-wide, so they live in the catalog (not in a month shard that retention drops): an item
*copies* the input/output it was made from and only keeps the trace/span ids as a reference. Every function takes the
caller's ``project_id`` and answers None / False for anything that belongs to another project.
"""

from __future__ import annotations

import csv
import json
import time
from typing import Any, Callable, TextIO

from .store import Store

MAX_NAME, MAX_VALUE, MAX_ITEMS_PER_DATASET = 100, 200_000, 100_000
CSV_COLUMNS = ["id", "trace_id", "span_id", "input", "expected_output", "created_at"]
PAGE = 500


class DatasetError(ValueError):
    status = 422


class NotFound(DatasetError):
    status = 404


def _enc(v: Any) -> str | None:
    if v is None:
        return None
    s = json.dumps(v)
    if len(s) > MAX_VALUE:
        raise DatasetError(f"a value is limited to {MAX_VALUE} characters")
    return s


def _dec(s: str | None) -> Any:
    return None if s is None else json.loads(s)


def _item(r) -> dict:
    return {"id": r["id"], "dataset_id": r["dataset_id"], "trace_id": r["trace_id"].hex() if r["trace_id"] else None,
            "span_id": r["span_id"].hex() if r["span_id"] else None, "input": _dec(r["input"]),
            "expected_output": _dec(r["expected_output"]), "metadata": _dec(r["metadata"]), "created_at": r["created_at"]}


def create(store: Store, project_id: int, name, description="") -> dict:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME:
        raise DatasetError(f"name must be 1-{MAX_NAME} characters")
    if not isinstance(description, str) or len(description) > 1000:
        raise DatasetError("description must be a string of at most 1000 characters")
    with store.catalog() as c:
        if c.execute("SELECT 1 FROM datasets WHERE project_id = ? AND name = ?", (project_id, name.strip())).fetchone():
            raise DatasetError("a dataset with that name already exists")
        cur = c.execute("INSERT INTO datasets (project_id, name, description, created_at) VALUES (?, ?, ?, ?)",
                        (project_id, name.strip(), description, int(time.time())))
    return get(store, project_id, cur.lastrowid)


def get(store: Store, project_id: int, dataset_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT d.id, d.name, d.description, d.created_at, (SELECT COUNT(*) FROM dataset_items i WHERE i.dataset_id = d.id) AS item_count "
                      "FROM datasets d WHERE d.id = ? AND d.project_id = ?", (dataset_id, project_id)).fetchone()
    return dict(r) if r else None


def list_all(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        return [dict(r) for r in c.execute(
            "SELECT d.id, d.name, d.description, d.created_at, (SELECT COUNT(*) FROM dataset_items i WHERE i.dataset_id = d.id) AS item_count "
            "FROM datasets d WHERE d.project_id = ? ORDER BY d.name", (project_id,))]


def delete(store: Store, project_id: int, dataset_id: int) -> bool:
    with store.catalog() as c:
        if not c.execute("SELECT 1 FROM datasets WHERE id = ? AND project_id = ?", (dataset_id, project_id)).fetchone():
            return False
        c.execute("BEGIN IMMEDIATE")
        try:
            c.execute("DELETE FROM dataset_items WHERE dataset_id = ?", (dataset_id,))
            c.execute("DELETE FROM datasets WHERE id = ?", (dataset_id,))
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")
    return True


def capture(store: Store, project_id: int, trace_id: bytes, span_id: bytes | None) -> tuple[Any, Any]:
    """(input, output) recorded on a span (default: the trace's agent run, else its first span); DatasetError if not found."""
    spans = store.get_trace(project_id, trace_id)
    if not spans:
        raise NotFound("trace not found")
    if span_id is not None:
        span = next((s for s in spans if s.span_id == span_id), None)
        if span is None:
            raise NotFound("span not found")
    else:
        span = next((s for s in spans if s.operation_name == "invoke_agent"), spans[0])
    raw = store.get_span_content(project_id, trace_id, span.span_id)
    try:
        content = json.loads(raw) if raw else {}
    except ValueError:
        content = {}
    if not isinstance(content, dict):
        return None, None

    def val(v):
        if isinstance(v, str) and v[:1] in "[{":
            try:
                return json.loads(v)
            except ValueError:
                pass
        return v

    return val(content.get("input", content.get("all_messages"))), val(content.get("output"))


def add_item(store: Store, project_id: int, dataset_id: int, trace_id: bytes | None = None, span_id: bytes | None = None,
             input=None, expected_output=None, metadata=None) -> dict | None:
    """Add an item. With a trace id, missing input/expected_output are copied from the trace. None: no such dataset here."""
    if get(store, project_id, dataset_id) is None:
        return None
    if span_id is not None and trace_id is None:
        raise DatasetError("span_id needs trace_id")
    if trace_id is not None:
        cin, cout = capture(store, project_id, trace_id, span_id)
        input = cin if input is None else input
        expected_output = cout if expected_output is None else expected_output
    row = (dataset_id, trace_id, span_id, _enc(input), _enc(expected_output), _enc(metadata), int(time.time()))
    with store.catalog() as c:
        if c.execute("SELECT COUNT(*) FROM dataset_items WHERE dataset_id = ?", (dataset_id,)).fetchone()[0] >= MAX_ITEMS_PER_DATASET:
            raise DatasetError("dataset is full")
        cur = c.execute("INSERT INTO dataset_items (dataset_id, trace_id, span_id, input, expected_output, metadata, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)", row)
    return get_item(store, project_id, dataset_id, cur.lastrowid)


def get_item(store: Store, project_id: int, dataset_id: int, item_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT i.* FROM dataset_items i JOIN datasets d ON d.id = i.dataset_id "
                      "WHERE i.id = ? AND i.dataset_id = ? AND d.project_id = ?", (item_id, dataset_id, project_id)).fetchone()
    return _item(r) if r else None


def list_items(store: Store, project_id: int, dataset_id: int, limit: int = PAGE, after: int = 0) -> list[dict]:
    with store.catalog() as c:
        return [_item(r) for r in c.execute(
            "SELECT i.* FROM dataset_items i JOIN datasets d ON d.id = i.dataset_id WHERE i.dataset_id = ? AND d.project_id = ? AND i.id > ? "
            "ORDER BY i.id LIMIT ?", (dataset_id, project_id, after, limit))]


_UNSET = object()


def update_item(store: Store, project_id: int, dataset_id: int, item_id: int, input=_UNSET, expected_output=_UNSET) -> dict | None:
    """Edit an item's input and/or expected output (pass only what changes)."""
    if get_item(store, project_id, dataset_id, item_id) is None:
        return None
    sets = {k: _enc(v) for k, v in (("input", input), ("expected_output", expected_output)) if v is not _UNSET}
    if sets:
        with store.catalog() as c:
            c.execute(f"UPDATE dataset_items SET {', '.join(k + ' = ?' for k in sets)} WHERE id = ? AND dataset_id = ?",
                      (*sets.values(), item_id, dataset_id))
    return get_item(store, project_id, dataset_id, item_id)


def delete_item(store: Store, project_id: int, dataset_id: int, item_id: int) -> bool:
    if get_item(store, project_id, dataset_id, item_id) is None:
        return False
    with store.catalog() as c:
        c.execute("DELETE FROM dataset_items WHERE id = ? AND dataset_id = ?", (item_id, dataset_id))
    return True


def _cell(v) -> str:
    s = v if isinstance(v, str) else "" if v is None else json.dumps(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s  # spreadsheet formula injection


def export(store: Store, project_id: int, dataset_id: int, fmt: str, fh: TextIO, progress: Callable[[int], None] | None = None) -> int:
    """Stream a dataset as ``json`` ({"dataset": ..., "items": [...]}) or ``csv`` page by page; returns the item count."""
    ds = get(store, project_id, dataset_id)
    if ds is None:
        raise NotFound("dataset not found")
    if fmt not in ("json", "csv"):
        raise DatasetError("format must be json or csv")
    w = csv.writer(fh) if fmt == "csv" else None
    if w:
        w.writerow(CSV_COLUMNS)
    else:
        fh.write('{"dataset": ' + json.dumps({k: ds[k] for k in ("id", "name", "description", "created_at")}) + ', "items": [')
    n, after = 0, 0
    while True:
        page = list_items(store, project_id, dataset_id, PAGE, after)
        if not page:
            break
        for it in page:
            if w:
                w.writerow([_cell(it["id"]), it["trace_id"] or "", it["span_id"] or "", _cell(it["input"]), _cell(it["expected_output"]), it["created_at"]])
            else:
                fh.write(("," if n else "") + json.dumps(it))
            n += 1
        after = page[-1]["id"]
        if progress:
            progress(n)
    if not w:
        fh.write("]}\n")
    return n
