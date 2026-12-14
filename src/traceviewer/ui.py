"""Server-rendered UI pages over the Store (ticket #20)."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .api import _hex, get_store
from .models import TraceFilter
from .store import Store

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
static = StaticFiles(directory=HERE / "static")
router = APIRouter()


def _ms(ns: int | None) -> str:
    return "-" if ns is None else f"{ns / 1e6:.2f} ms"


templates.env.filters["ms"] = _ms
templates.env.filters["hexid"] = lambda b: b.hex()


def _int(v: str | None) -> int | None:
    return int(v) if v and v.strip().lstrip("-").isdigit() else None


@router.get("/", response_class=HTMLResponse)
def trace_list(request: Request, store: Store = Depends(get_store), service: str = "",
               q: str = "", error_only: str = "", start_ns: str = "", end_ns: str = ""):
    f = TraceFilter(_int(start_ns), _int(end_ns), service or None, bool(error_only), q or None)
    form = dict(service=service, q=q, error_only=error_only, start_ns=start_ns, end_ns=end_ns)
    return templates.TemplateResponse(request, "list.html",
                                      {"traces": store.list_traces(f), "form": form})


@router.get("/traces/{trace_id}", response_class=HTMLResponse)
def trace_detail(request: Request, trace_id: str, store: Store = Depends(get_store)):
    tid = _hex(trace_id)
    spans = store.get_trace(tid)
    if not spans:
        raise HTTPException(404, "trace not found")
    t0 = min((s.start_ns for s in spans if s.start_ns is not None), default=0)
    t1 = max((s.end_ns for s in spans if s.end_ns is not None), default=t0)
    total = max(t1 - t0, 1)
    by_id = {s.span_id: s for s in spans}
    depth: dict[bytes, int] = {}

    def d(s) -> int:
        if s.span_id not in depth:
            p = by_id.get(s.parent_span_id)
            depth[s.span_id] = 0 if p is None else d(p) + 1
        return depth[s.span_id]

    kids: dict[bytes | None, list] = {}
    for s in spans:  # store order is start_ns
        p = s.parent_span_id if s.parent_span_id in by_id else None
        kids.setdefault(p, []).append(s)
    rows: list[dict] = []

    def walk(parent):  # depth-first so children follow their parent
        for s in kids.get(parent, []):
            st = (s.start_ns if s.start_ns is not None else t0) - t0
            en = (s.end_ns if s.end_ns is not None else t0 + st) - t0
            rows.append(dict(span=s, depth=d(s), has_kids=s.span_id in kids,
                             parent=parent, left=100 * st / total,
                             width=max(100 * (en - st) / total, 0.5)))
            walk(s.span_id)

    walk(None)
    return templates.TemplateResponse(request, "trace.html", {
        "trace_id": trace_id, "rows": rows, "total_ns": total, "spans": spans})


def _loads(text: str | None):
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


@router.get("/traces/{trace_id}/spans/{span_id}", response_class=HTMLResponse)
def span_detail(request: Request, trace_id: str, span_id: str, store: Store = Depends(get_store)):
    sid = _hex(span_id)
    span = next((s for s in store.get_trace(_hex(trace_id)) if s.span_id == sid), None)
    if span is None:
        raise HTTPException(404, "span not found")
    raw = store.get_span_content(sid)  # fetched only for this span
    content = _loads(raw)
    if not isinstance(content, dict):  # shortcut: assumes {"messages","tool_calls"}; else show raw text
        content = {"raw": raw} if raw else {}
    attrs = _loads(span.attributes)
    attrs = attrs if isinstance(attrs, dict) else {}
    exc = {k: attrs.get(f"exception.{k}") for k in ("type", "message", "stacktrace")}
    return templates.TemplateResponse(request, "span.html", {
        "trace_id": trace_id, "span": span, "content": content,
        "exc": exc if any(exc.values()) else None,
        "attrs": json.dumps(attrs, indent=2, default=str) if attrs else (span.attributes or "")})
