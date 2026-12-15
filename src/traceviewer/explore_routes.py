"""SQL Workbench: the page (``/sql``) and its JSON API (``POST /api/query``). Reads only: a session or the project's read token is
enough, exactly like the trace API; the query itself is confined by ``sqlquery`` to one project's data."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from . import sqlquery
from .api import get_store, json_body
from .auth import Scope, resolve_scope, ui_scope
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
