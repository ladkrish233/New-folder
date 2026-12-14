"""Read API: JSON endpoints over the store read queries (ticket #19)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from .auth import Scope, resolve_scope
from .models import SessionSummary, Span, TraceFilter, TraceSummary
from .store import Store

router = APIRouter(prefix="/api")


def get_store(request: Request) -> Store:
    # Lazy so importing/creating the app never touches the DB file.
    state = request.app.state
    if getattr(state, "store", None) is None:
        state.store = Store(state.config.db_path)
    return state.store


def _hex(value: str) -> bytes:
    try:
        return bytes.fromhex(value)
    except ValueError:
        raise HTTPException(422, f"invalid hex id: {value!r}") from None


class TraceSummaryOut(BaseModel):
    trace_id: str
    root_name: str | None
    service_name: str | None
    session_id: str | None
    root_semantic_kind: str | None
    start_ns: int | None
    end_ns: int | None
    duration_ns: int | None
    span_count: int
    error_count: int
    tokens_in: int | None
    tokens_out: int | None
    cost: float | None

    @classmethod
    def of(cls, t: TraceSummary) -> TraceSummaryOut:
        return cls(**{**_fields(t), "trace_id": t.trace_id.hex()})


def _fields(obj) -> dict:
    return {s: getattr(obj, s) for s in obj.__slots__}


class TracePage(BaseModel):
    items: list[TraceSummaryOut]
    total: int | None  # only with ?count=1: counting is a scan, so it is opt-in
    limit: int
    offset: int
    next_cursor: str | None = None  # pass as ?cursor= for the next page (keyset, no OFFSET)


class SpanNode(BaseModel):
    span_id: str
    name: str | None
    semantic_kind: str | None
    operation_name: str | None
    model: str | None
    start_ns: int | None
    end_ns: int | None
    duration_ns: int | None
    error: bool
    tokens_in: int | None
    tokens_out: int | None
    cost: float | None
    children: list[SpanNode] = []


class TraceDetail(BaseModel):
    summary: TraceSummaryOut
    roots: list[SpanNode]


class SessionOut(BaseModel):
    session_id: str
    trace_count: int
    span_count: int
    start_ns: int | None
    end_ns: int | None
    error_count: int


class SessionDetail(BaseModel):
    session: SessionOut
    traces: list[TraceSummaryOut]


class SpanContent(BaseModel):
    span_id: str
    content: str


def _node(s: Span) -> SpanNode:
    dur = None if s.start_ns is None or s.end_ns is None else s.end_ns - s.start_ns
    return SpanNode(
        span_id=s.span_id.hex(), name=s.name, semantic_kind=s.semantic_kind,
        operation_name=s.operation_name, model=s.model, start_ns=s.start_ns,
        end_ns=s.end_ns, duration_ns=dur, error=bool(s.error),
        tokens_in=s.tokens_in, tokens_out=s.tokens_out, cost=s.cost,
    )


def build_tree(spans: list[Span]) -> list[SpanNode]:
    """Nest spans by parent; spans whose parent is absent become roots."""
    nodes = {s.span_id: _node(s) for s in spans}
    roots: list[SpanNode] = []
    for s in spans:  # store order is start_ns, so children stay ordered
        parent = nodes.get(s.parent_span_id) if s.parent_span_id else None
        (parent.children if parent else roots).append(nodes[s.span_id])
    return roots


def _cursor(t: TraceSummary) -> str:
    return f"{t.start_ns}.{t.trace_id.hex()}"


def _parse_cursor(c: str) -> tuple[int, bytes]:
    try:
        ns, tid = c.split(".")
        return int(ns), bytes.fromhex(tid)
    except ValueError:
        raise HTTPException(422, "invalid cursor") from None


@router.get("/traces", response_model=TracePage)
def list_traces(
    store: Store = Depends(get_store),
    scope: Scope = Depends(resolve_scope),
    start_ns: int | None = None,
    end_ns: int | None = None,
    service: str | None = None,
    error_only: bool = False,
    q: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    cursor: str | None = None,
    count: bool = False,
) -> TracePage:
    f = TraceFilter(start_ns, end_ns, service, error_only, q)
    after = _parse_cursor(cursor) if cursor else None
    # one extra row tells us whether another page exists, without counting
    rows = store.list_traces(scope.project_id, f, limit + 1 + (0 if after else offset), after)
    page = rows if after else rows[offset:]
    more = len(page) > limit
    page = page[:limit]
    return TracePage(items=[TraceSummaryOut.of(t) for t in page], total=store.count_traces(scope.project_id, f) if count else None,
                     limit=limit, offset=offset, next_cursor=_cursor(page[-1]) if more and page else None)


@router.get("/traces/{trace_id}", response_model=TraceDetail)
def get_trace(trace_id: str, store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> TraceDetail:
    tid = _hex(trace_id)
    spans = store.get_trace(scope.project_id, tid)
    if not spans:
        raise HTTPException(404, "trace not found")
    summary = store.get_trace_summary(scope.project_id, tid)
    if summary is None:
        raise HTTPException(404, "trace not found")
    return TraceDetail(summary=TraceSummaryOut.of(summary), roots=build_tree(spans))


@router.get("/traces/{trace_id}/spans/{span_id}/content", response_model=SpanContent)
def get_span_content(trace_id: str, span_id: str, store: Store = Depends(get_store),
                     scope: Scope = Depends(resolve_scope)) -> SpanContent:
    sid = _hex(span_id)
    content = store.get_span_content(scope.project_id, _hex(trace_id), sid)
    if content is None:
        raise HTTPException(404, "no content for span")
    return SpanContent(span_id=sid.hex(), content=content)


@router.get("/sessions", response_model=list[SessionOut])
def list_sessions(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[SessionOut]:
    return [SessionOut(**_fields(s)) for s in store.list_sessions(scope.project_id)]


@router.get("/sessions/{session_id}", response_model=SessionDetail)
def get_session(session_id: str, store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> SessionDetail:
    traces = store.get_session(scope.project_id, session_id)
    summary = next((s for s in store.list_sessions(scope.project_id) if s.session_id == session_id), None)
    if not traces or summary is None:
        raise HTTPException(404, "session not found")
    return SessionDetail(session=SessionOut(**_fields(summary)),
                         traces=[TraceSummaryOut.of(t) for t in traces])
