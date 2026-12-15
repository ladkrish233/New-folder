"""Phase 3 JSON API: prompts, evals, alerts and webhooks. Same rules as api.py: reads need a session or the project's read
token, writes need member (prompts) or admin (evals, alerts, webhooks) and ``application/json``; every id is scoped by project."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from . import alerts, evals, netguard, prompts
from .api import get_store, json_body
from .auth import Scope, need, resolve_scope, writer_scope
from .store import Store

router = APIRouter(prefix="/api")


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except (prompts.PromptError, evals.EvalError, alerts.AlertError, netguard.Blocked) as e:
        raise HTTPException(getattr(e, "status", 422), str(e)) from None


def _found(x, what: str):
    if x is None or x is False:
        raise HTTPException(404, f"{what} not found")
    return x


def author_of(scope: Scope) -> str | None:
    return scope.user["email"] if scope.user else None


# -- prompts ----------------------------------------------------------------------------------------------
@router.get("/prompts")
def list_prompts(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[dict]:
    return prompts.list_all(store, scope.project_id)


@router.post("/prompts", status_code=201)
async def create_prompt(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    """A new immutable version of ``name`` (the prompt is created with its first version)."""
    b = await json_body(request)
    labels = b.get("labels", [])
    if not isinstance(labels, list):
        raise HTTPException(422, "labels must be a list")
    return _call(prompts.create_version, store, scope.project_id, b.get("name"), b.get("type", "text"), b.get("template"),
                 b.get("message", ""), author_of(scope), labels)


@router.get("/prompts/{name}")
def get_prompt(name: str, label: str | None = None, version: str | None = None, store: Store = Depends(get_store),
               scope: Scope = Depends(resolve_scope)) -> dict:
    """By ``version``, else by ``label``, else the newest version (``label=latest`` is the same)."""
    if version is not None and not version.isdigit():
        raise HTTPException(422, "version must be an integer")
    return _found(prompts.get(store, scope.project_id, name, label, int(version) if version else None), "prompt")


@router.get("/prompts/{name}/versions")
def prompt_versions(name: str, store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[dict]:
    return _found(prompts.versions(store, scope.project_id, name), "prompt")


@router.get("/prompts/{name}/diff")
def prompt_diff(name: str, a: int = Query(..., ge=1), b: int = Query(..., ge=1), store: Store = Depends(get_store),
                scope: Scope = Depends(resolve_scope)) -> dict:
    return {"a": a, "b": b, "diff": _found(prompts.diff(store, scope.project_id, name, a, b), "version")}


@router.put("/prompts/{name}/labels/{label}")
async def put_label(name: str, label: str, request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    b = await json_body(request)
    return _found(_call(prompts.set_label, store, scope.project_id, name, label, b.get("version")), "prompt")


@router.delete("/prompts/{name}/labels/{label}", status_code=204)
def delete_label(name: str, label: str, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> None:
    _found(prompts.delete_label(store, scope.project_id, name, label), "label")


@router.delete("/prompts/{name}", status_code=204)
def delete_prompt(name: str, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> None:
    need(scope, "admin")
    _found(prompts.delete(store, scope.project_id, name), "prompt")


# -- evals ------------------------------------------------------------------------------------------------
@router.get("/evals")
def list_evals(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> dict:
    return {"judge_configured": evals.judge_config(store, scope.project_id) is not None, "evals": evals.list_all(store, scope.project_id)}


@router.post("/evals", status_code=201)
async def create_eval(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    need(scope, "admin")
    return _call(evals.create, store, scope.project_id, await json_body(request))


@router.patch("/evals/{eval_id}")
async def update_eval(eval_id: int, request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    need(scope, "admin")
    b = await json_body(request)
    return _found(_call(evals.set_enabled, store, scope.project_id, eval_id, b.get("enabled")), "eval")


@router.delete("/evals/{eval_id}", status_code=204)
def delete_eval(eval_id: int, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> None:
    need(scope, "admin")
    _found(evals.delete(store, scope.project_id, eval_id), "eval")


# -- alerts and webhooks ----------------------------------------------------------------------------------
@router.get("/alerts")
def list_alerts(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[dict]:
    return alerts.list_rules(store, scope.project_id)


@router.post("/alerts", status_code=201)
async def create_alert(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    need(scope, "admin")
    return _call(alerts.create_rule, store, scope.project_id, await json_body(request))


@router.delete("/alerts/{rule_id}", status_code=204)
def delete_alert(rule_id: int, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> None:
    need(scope, "admin")
    _found(alerts.delete_rule(store, scope.project_id, rule_id), "alert rule")


@router.get("/webhooks")
def list_webhooks(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[dict]:
    return alerts.list_webhooks(store, scope.project_id)  # the signing secret is shown once, on creation


@router.post("/webhooks", status_code=201)
async def create_webhook(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    need(scope, "admin")
    b = await json_body(request)
    return _call(alerts.create_webhook, store, scope.project_id, b.get("name"), b.get("url"), b.get("kind", "webhook"))


@router.delete("/webhooks/{hook_id}", status_code=204)
def delete_webhook(hook_id: int, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> None:
    need(scope, "admin")
    _found(alerts.delete_webhook(store, scope.project_id, hook_id), "webhook")


@router.post("/webhooks/{hook_id}/test")
def test_webhook(hook_id: int, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    need(scope, "admin")
    return _found(alerts.send_test(store, scope.project_id, hook_id, scope.org_slug, scope.project_slug), "webhook")


@router.get("/webhook-deliveries")
def list_deliveries(limit: int = Query(50, ge=1, le=200), store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[dict]:
    return alerts.deliveries(store, scope.project_id, limit)
