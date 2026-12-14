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
    spans = store.get_trace(_hex(trace_id))
    if not spans:
        raise HTTPException(404, "trace not found")
    rows, total = _rows(spans)
    return templates.TemplateResponse(request, "trace.html", {
        "trace_id": trace_id, "rows": rows, "total_ns": total, "spans": spans,
        "turns": _turns(rows)})


@router.get("/sessions/{session_id}/embed", response_class=HTMLResponse)
def session_embed(request: Request, session_id: str, theme: str = "",
                  store: Store = Depends(get_store)):
    """Trajectory of every trace of one session, for an iframe: no chrome, polled by the page."""
    rows: list[dict] = []
    for t in store.get_session(session_id):  # start order, so turns read oldest first
        rows += _rows(store.get_trace(t.trace_id))[0]
    origins = request.app.state.config.embed_origins
    resp = templates.TemplateResponse(request, "embed.html", {
        "session_id": session_id, "turns": _turns(rows), "n": len(rows),
        "theme": theme if theme in ("dark", "light") else ""})
    resp.headers["Content-Security-Policy"] = "frame-ancestors " + (" ".join(origins) or "'none'")
    return resp


def _rows(spans) -> tuple[list[dict], int]:
    t0 = min((s.start_ns for s in spans if s.start_ns is not None), default=0)
    t1 = max((s.end_ns for s in spans if s.end_ns is not None), default=t0)
    total = max(t1 - t0, 1)
    by_id = {s.span_id for s in spans}
    kids: dict[bytes | None, list] = {}
    for s in spans:  # store order is start_ns
        p = s.parent_span_id if s.parent_span_id in by_id else None
        kids.setdefault(p, []).append(s)
    rows: list[dict] = []
    done: set[bytes] = set()

    def walk(items, parent, depth):  # depth-first so children follow their parent
        for s in items:
            if s.span_id in done:  # cycle guard
                continue
            done.add(s.span_id)
            st = (s.start_ns if s.start_ns is not None else t0) - t0
            en = (s.end_ns if s.end_ns is not None else t0 + st) - t0
            rows.append(dict(span=s, depth=depth, has_kids=s.span_id in kids,
                             parent=parent, left=100 * st / total,
                             width=max(100 * (en - st) / total, 0.5)))
            walk(kids.get(s.span_id, []), s.span_id, depth + 1)

    walk(kids.get(None, []), None, 0)
    for s in spans:  # self-parent / cycles are unreachable from roots: show them as roots
        walk([s], None, 0)
    return rows, total


def _dur(s) -> int | None:
    return s.end_ns - s.start_ns if s.end_ns is not None and s.start_ns is not None else None


def _cell(s, kind: str, text: str, **kw) -> dict:
    return dict(span=s, kind=kind, text=text, error=bool(s.error), dur=_dur(s),
                tin=s.tokens_in, tout=s.tokens_out, cost=s.cost, **kw)


def _turns(rows: list[dict]) -> list[dict]:
    """Trajectory model: a turn per agent span (plus one for agent-less spans), a step per llm
    call, assistant/tool/span cells inside. Metadata only: content stays behind the side panel."""
    turns: list[dict] = []
    turn_of: dict[bytes, dict] = {}
    loose: dict | None = None

    def new(head):
        turns.append(dict(n=len(turns) + 1, head=head, steps=[]))
        return turns[-1]

    for r in rows:
        s = r["span"]
        if s.semantic_kind == "agent":
            turn_of[s.span_id] = new(s)
            continue
        t = turn_of.get(r["parent"])
        if t is None:
            loose = loose or new(None)
            t = loose
        turn_of[s.span_id] = t
        if s.semantic_kind == "llm" or not t["steps"]:
            n = sum(1 for x in t["steps"] if x["llm"]) + 1
            t["steps"].append(dict(title=f"Step {n}" if s.semantic_kind == "llm" else "Calls",
                                   llm=s.semantic_kind == "llm", cells=[], tin=0, tout=0, dur=0))
        st = t["steps"][-1]
        st["tin"] += s.tokens_in or 0
        st["tout"] += s.tokens_out or 0
        st["dur"] += _dur(s) or 0
        if s.semantic_kind == "llm":
            st["cells"].append(_cell(s, "assistant", s.name or "llm", model=s.model))
        elif s.semantic_kind == "tool":
            st["cells"].append(_cell(s, "tool", s.name or "tool"))
        else:
            st["cells"].append(_cell(s, "span", s.name or "(unnamed)"))
    return turns


def _loads(text: str | None):
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def _text(parts) -> str:
    if not isinstance(parts, list):
        return parts if isinstance(parts, str) else json.dumps(parts)
    return "\n".join(p["content"] if isinstance(p, dict) and p.get("type") == "text"
                     and isinstance(p.get("content"), str) else json.dumps(p) for p in parts)


def _msgs(raw, role: str) -> list[dict]:
    """Normalizer content value (text or JSON string) -> [{role, content}]."""
    v = _loads(raw) if isinstance(raw, str) else raw
    if not isinstance(v, list):
        return [{"role": role, "content": raw if isinstance(raw, str) else json.dumps(raw)}]
    if all(isinstance(m, dict) and "role" in m for m in v):
        return [{"role": m["role"], "content": _text(m.get("parts", m.get("content")))} for m in v]
    return [{"role": role, "content": _text(v)}]  # a bare list of parts


def _view(content: dict, name: str | None, attrs: dict) -> dict:
    """Map the normalizer's content record (input/output/system/tool_*) to the page's shape."""
    if "messages" in content or "tool_calls" in content or "raw" in content:
        return content
    msgs = [m for k, r in (("system", "system"), ("input", "user"), ("output", "assistant"))
            if k in content for m in _msgs(content[k], r)]
    out: dict = {"messages": msgs}
    if "tool_arguments" in content or "tool_result" in content:
        a = content.get("tool_arguments")
        out["tool_calls"] = [{"name": attrs.get("gen_ai.tool.name") or name or "tool",
                              "args": _loads(a) if isinstance(a, str) and _loads(a) is not None else a,
                              "result": content.get("tool_result")}]
    return out


def _span_ctx(trace_id: str, span_id: str, store: Store) -> dict:
    sid = _hex(span_id)
    tid = _hex(trace_id)
    span = next((s for s in store.get_trace(tid) if s.span_id == sid), None)
    if span is None:
        raise HTTPException(404, "span not found")
    raw = store.get_span_content(tid, sid)  # fetched only for this span
    attrs = _loads(span.attributes)
    attrs = attrs if isinstance(attrs, dict) else {}
    content = _loads(raw)
    content = _view(content, span.name, attrs) if isinstance(content, dict) else ({"raw": raw} if raw else {})
    exc = {k: attrs.get(f"exception.{k}") for k in ("type", "message", "stacktrace")}
    return {
        "trace_id": trace_id, "span": span, "content": content,
        "exc": exc if any(exc.values()) else None,
        "attrs": json.dumps(attrs, indent=2, default=str) if attrs else (span.attributes or "")}


@router.get("/traces/{trace_id}/spans/{span_id}", response_class=HTMLResponse)
def span_detail(request: Request, trace_id: str, span_id: str, store: Store = Depends(get_store)):
    return templates.TemplateResponse(request, "span.html", _span_ctx(trace_id, span_id, store))


@router.get("/traces/{trace_id}/spans/{span_id}/fragment", response_class=HTMLResponse)
def span_fragment(request: Request, trace_id: str, span_id: str, store: Store = Depends(get_store)):
    return templates.TemplateResponse(request, "span_fragment.html", _span_ctx(trace_id, span_id, store))
