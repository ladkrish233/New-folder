"""SQL Workbench: the page (``/sql``) and its JSON API (``POST /api/query``). Reads only: a session or the project's read token is
enough, exactly like the trace API; the query itself is confined by ``sqlquery`` to one project's data."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from . import sqlquery
from .gateway import GatewayError
from .gateway_routes import get_gateway
from .api import get_store, json_body
from .auth import Scope, resolve_scope, ui_scope
from .tenancy import role_at_least
from .store import Store
from .ui import _theme, templates

router = APIRouter()


@router.post("/api/query")
async def api_query(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> dict:
    """``{"sql": "SELECT ...", "window": "24h", "limit": 100, "explain": false}`` -> ``{columns, rows, truncated, ms, shards}``."""
    b = await json_body(request)
    try:
        return await run_in_threadpool(sqlquery.run, store, scope.project_id, b.get("sql"), b.get("window", "24h"), b.get("limit", 100), bool(b.get("explain")))
    except sqlquery.QueryError as e:
        raise HTTPException(e.status, str(e)) from None


@router.get("/api/query/schema")
def api_schema(scope: Scope = Depends(resolve_scope)) -> dict:
    return {"records": sqlquery.RECORDS_COLUMNS, "traces": sqlquery.TRACES_COLUMNS, "windows": list(sqlquery.WINDOWS), "limit_max": sqlquery.MAX_ROWS}


@router.get("/sql", response_class=HTMLResponse)
def sql_page(request: Request, theme: str = "", q: str = "", scope: Scope = Depends(ui_scope)):
    return templates.TemplateResponse(request, "sql.html", {
        "theme": _theme(theme), "records": sqlquery.RECORDS_COLUMNS, "traces": sqlquery.TRACES_COLUMNS, "examples": sqlquery.EXAMPLES,
        "windows": list(sqlquery.WINDOWS), "q": q[:4000] or sqlquery.EXAMPLES[0][1], "max_rows": sqlquery.MAX_ROWS})


# -- Agents and LLMs overviews: fixed queries over the same sandbox ---------------------------------------------------
WINDOW_LABELS = {"1h": "Last hour", "6h": "Last 6 hours", "24h": "Last day", "7d": "Last 7 days", "30d": "Last 30 days", "90d": "Last 90 days", "all": "All time"}
AGENTS_SQL = """SELECT a.agent AS agent, count(*) AS runs, sum(t.error_count > 0) AS failed, sum(t.cost) AS cost, sum(t.tokens_in) AS tokens_in,
  sum(t.tokens_out) AS tokens_out, round(avg(t.duration_ms), 1) AS avg_ms, max(t.start_ns) AS last_ns, a.provider AS provider
FROM (SELECT trace_id, coalesce(json_extract(attributes, '$."gen_ai.agent.name"'), replace(span_name, 'invoke_agent ', '')) AS agent,
             (SELECT json_extract(r.attributes, '$."gen_ai.system"') FROM records r WHERE r.trace_id = records.trace_id AND r.kind = 'llm' LIMIT 1) AS provider
      FROM records WHERE kind = 'agent' GROUP BY trace_id) a JOIN traces t ON t.trace_id = a.trace_id GROUP BY a.agent, a.provider"""
MODELS_SQL = """SELECT model, coalesce(json_extract(attributes, '$."gen_ai.system"'), 'unknown') AS provider, count(*) AS calls, sum(is_exception) AS errors,
  round(avg(duration_ms), 1) AS avg_ms, round(max(duration_ms), 1) AS max_ms, sum(tokens_in) AS tokens_in, sum(tokens_out) AS tokens_out, sum(cost) AS cost
FROM records WHERE model IS NOT NULL AND kind = 'llm' GROUP BY model, provider"""
_SORTS = {"runs": "runs", "cost": "cost", "recent": "last_ns", "name": "agent"}


def _win(w: str) -> str:
    return w if w in sqlquery.WINDOWS else "24h"


def _rows(store: Store, scope: Scope, sql: str, window: str) -> list[dict]:
    r = sqlquery.run(store, scope.project_id, sql, window, 1000, internal=True)
    return [dict(zip(r["columns"], row)) for row in r["rows"]]


@router.get("/agents", response_class=HTMLResponse)
def agents_page(request: Request, theme: str = "", window: str = "24h", sort: str = "runs", q: str = "", group: str = "none",
                store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window, sort = _win(window), sort if sort in _SORTS else "runs"
    rows = _rows(store, scope, AGENTS_SQL, window)
    needle = q.strip().lower()[:100]
    rows = [r for r in rows if not needle or needle in str(r["agent"]).lower()]
    rows.sort(key=lambda r: (str(r["agent"]).lower() if sort == "name" else -(r[_SORTS[sort]] or 0)))
    for r in rows:
        r["sql_link"] = "/sql?q=" + quote("SELECT start_timestamp, span_name, duration_ms, trace_id\nFROM records\nWHERE kind = 'agent' AND span_name LIKE '%" + str(r["agent"]).replace("'", "''").replace("%", "") + "%'\nORDER BY start_ns DESC")
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault((r["provider"] or "unknown") if group == "provider" else "", []).append(r)
    return templates.TemplateResponse(request, "agents.html", {
        "theme": _theme(theme), "groups": groups, "n": len(rows), "window": window, "sort": sort, "q": q, "group": group, "window_labels": WINDOW_LABELS})


@router.get("/llms", response_class=HTMLResponse)
def llms_page(request: Request, theme: str = "", window: str = "24h", tab: str = "models", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window = _win(window)
    models = _rows(store, scope, MODELS_SQL, window)
    models.sort(key=lambda r: -(r["calls"] or 0))
    providers: dict[str, dict] = {}
    for m in models:
        p = providers.setdefault(m["provider"], {"provider": m["provider"], "models": 0, "calls": 0, "errors": 0, "tokens_in": 0, "tokens_out": 0, "cost": 0.0, "ms": 0.0})
        p["models"] += 1
        p["calls"] += m["calls"] or 0
        p["errors"] += m["errors"] or 0
        p["tokens_in"] += m["tokens_in"] or 0
        p["tokens_out"] += m["tokens_out"] or 0
        p["cost"] += m["cost"] or 0
        p["ms"] += (m["avg_ms"] or 0) * (m["calls"] or 0)
    for p in providers.values():
        p["avg_ms"] = round(p["ms"] / p["calls"], 1) if p["calls"] else None
    return templates.TemplateResponse(request, "llms.html", {
        "theme": _theme(theme), "models": models, "providers": sorted(providers.values(), key=lambda p: -p["calls"]), "tab": "providers" if tab == "providers" else "models",
        "window": window, "window_labels": WINDOW_LABELS})


@router.get("/playground", response_class=HTMLResponse)
def playground_page(request: Request, theme: str = "", scope: Scope = Depends(ui_scope), gw=Depends(get_gateway)):
    try:
        models = gw.model_names(scope.project_id)
    except GatewayError:
        models = []
    return templates.TemplateResponse(request, "playground.html", {"theme": _theme(theme), "models": models, "can_send": role_at_least(scope.role, "member")})
