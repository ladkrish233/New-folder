"""Server-rendered UI pages over the Store (ticket #20)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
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


def _human(ns: int | None) -> str:
    """Logfire-style duration: 840us, 12.4ms, 1.52s, 2m 5s."""
    if ns is None:
        return "-"
    if ns < 1_000:
        return f"{ns}ns"
    if ns < 1_000_000:
        return f"{ns / 1e3:.0f}\u00b5s"
    if ns < 1_000_000_000:
        return f"{ns / 1e6:.1f}ms" if ns < 100_000_000 else f"{ns / 1e6:.0f}ms"
    if ns < 60_000_000_000:
        return f"{ns / 1e9:.2f}s"
    return f"{ns // 60_000_000_000}m {ns // 1_000_000_000 % 60}s"


def _when(ns: int | None) -> str:
    return "-" if ns is None else datetime.fromtimestamp(ns / 1e9, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


templates.env.filters["ms"] = _ms
templates.env.filters["dur"] = _human
templates.env.filters["when"] = _when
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
        "trace_id": trace_id, "groups": [_group(rows, total, spans)], "n": len(rows), "total_ns": total,
        "hidden": sum(r["noise"] for r in rows)})


@router.get("/sessions/{session_id}/embed", response_class=HTMLResponse)
def session_embed(request: Request, session_id: str, theme: str = "",
                  store: Store = Depends(get_store)):
    """Trajectory of every trace of one session, for an iframe: no chrome, polled by the page."""
    groups: list[dict] = []
    for t in store.get_session(session_id):  # start order, so traces read oldest first
        spans = store.get_trace(t.trace_id)
        rows, total = _rows(spans)
        groups.append(_group(rows, total, spans))
    origins = request.app.state.config.embed_origins
    resp = templates.TemplateResponse(request, "embed.html", {
        "session_id": session_id, "groups": groups, "n": sum(len(g["rows"]) for g in groups),
        "hidden": sum(r["noise"] for g in groups for r in g["rows"]),
        "theme": theme if theme in ("dark", "light") else ""})
    resp.headers["Content-Security-Policy"] = "frame-ancestors " + (" ".join(origins) or "'none'")
    return resp


def _group(rows: list[dict], total: int, spans) -> dict:
    """One trace = one block of rows on its own time axis."""
    starts = [s.start_ns for s in spans if s.start_ns is not None]
    return dict(rows=rows, total=total, start_ns=min(starts, default=None))


def _sub(s) -> str | None:
    """Muted text after the span name: the model for llm spans, the tool name for tool spans."""
    if s.semantic_kind == "llm":
        return s.model
    if s.semantic_kind == "tool" and s.attributes and "gen_ai.tool.name" in s.attributes:
        a = _loads(s.attributes)
        n = a.get("gen_ai.tool.name") if isinstance(a, dict) else None
        return n if isinstance(n, str) and n != s.name else None
    return None


_PROTOCOL = re.compile(r"^(MCP |initialize\b|notifications/|tools/|resources/|prompts/|server/|completion/|"
                       r"logging/|sampling/|roots/|ping$)")
_HTTP = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b")
_KEEP = ("agent", "llm", "tool", "retriever", "embedding")


def is_noise(s, leaf: bool) -> bool:
    """Plumbing a Logfire-style tree would not show: JSON-RPC/MCP protocol, bare HTTP client leaves,
    zero-duration spans with no attributes. Never errors, never spans carrying gen_ai attributes."""
    if s.error or "gen_ai." in (s.attributes or ""):
        return False
    name = s.name or ""
    if _PROTOCOL.search(name):
        return True
    if s.semantic_kind in _KEEP:
        return False
    if leaf and (_HTTP.search(name) or s.scope_name and "httpx" in s.scope_name):
        return True
    return leaf and _dur(s) in (0, None) and not s.attributes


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

    def walk(items, parent, depth, vparent=None, vdepth=0):  # depth-first so children follow their parent
        for s in items:
            if s.span_id in done:  # cycle guard
                continue
            done.add(s.span_id)
            st = (s.start_ns if s.start_ns is not None else t0) - t0
            en = (s.end_ns if s.end_ns is not None else t0 + st) - t0
            noise = is_noise(s, s.span_id not in kids)
            # vparent/vdepth place the row in the noise-free tree: kept children are promoted past hidden spans.
            rows.append(dict(span=s, depth=depth, sub=_sub(s), dur=_dur(s), has_kids=s.span_id in kids,
                             parent=parent, left=100 * st / total, noise=noise, vparent=vparent, vdepth=vdepth,
                             width=max(100 * (en - st) / total, 0.5)))
            walk(kids.get(s.span_id, []), s.span_id, depth + 1,
                 vparent if noise else s.span_id, vdepth if noise else vdepth + 1)

    walk(kids.get(None, []), None, 0)
    for s in spans:  # self-parent / cycles are unreachable from roots: show them as roots
        walk([s], None, 0)
    return rows, total


def _dur(s) -> int | None:
    return s.end_ns - s.start_ns if s.end_ns is not None and s.start_ns is not None else None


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
