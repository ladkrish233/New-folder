"""Experiments: run every item of a dataset through one gateway model and keep each output, so runs can be read and compared.

An experiment is a dataset, a model name (one the project's gateway serves), an optional system prompt and a template for the user
message (``{{input}}`` is replaced by the item's input; an input that is already a chat message list is sent as is). Each item goes through
the gateway like any other call, so it is a trace, is priced, and obeys the project's limits. The run is a background thread; at most one
experiment runs per project at a time, at most 500 items per run, and a run stops after 5 failures in a row.

shortcut: results are plain output text compared with the expected output by a normalised exact match; richer scoring is what the LLM-judge
evals are for. A restart interrupts a running experiment (it is then shown as failed).
"""

from __future__ import annotations

import json
import threading
import time

from . import datasets
from .gateway import Gateway, GatewayError
from .store import Store

MAX_ITEMS, STOP_AFTER_ERRORS, MAX_PROMPT = 500, 5, 8000


class ExperimentError(ValueError):
    status = 422


class NotFound(ExperimentError):
    status = 404


class Conflict(ExperimentError):
    status = 409


_active: set[int] = set()
_lock = threading.Lock()


def _text(v) -> str:
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)


def _norm(v) -> str:
    return " ".join(_text(v).split()).lower()


def _is_chat(v) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(m, dict) and isinstance(m.get("role"), str) and "content" in m for m in v)


def create(store: Store, gw: Gateway, project_id: int, b: dict) -> dict:
    name = str(b.get("name") or "").strip()
    if not name or len(name) > 100:
        raise ExperimentError("name must be 1-100 characters")
    did = b.get("dataset_id")
    ds = datasets.get(store, project_id, did) if isinstance(did, int) and not isinstance(did, bool) else None
    if ds is None:
        raise NotFound("dataset not found")
    if not 0 < ds["item_count"] <= MAX_ITEMS:
        raise ExperimentError(f"the dataset has {ds['item_count']} items: an experiment runs 1 to {MAX_ITEMS}")
    model = str(b.get("model") or "").strip()
    try:
        served = gw.model_names(project_id)
    except GatewayError as e:
        raise ExperimentError(str(e)) from None
    if model not in served:
        raise ExperimentError("model must be one of the gateway's models: " + (", ".join(served) or "none yet (add a provider and a model first)"))
    system, template = str(b.get("system_prompt") or ""), str(b.get("template") or "{{input}}")
    if len(system) > MAX_PROMPT or len(template) > MAX_PROMPT:
        raise ExperimentError(f"prompts are limited to {MAX_PROMPT} characters")
    if "{{input}}" not in template:
        raise ExperimentError("the template must contain {{input}}")
    with _lock:
        with store.catalog() as c:
            running = [r[0] for r in c.execute("SELECT id FROM experiments WHERE project_id = ? AND status = 'running'", (project_id,))]
            if any(r in _active for r in running):
                raise Conflict("another experiment is still running in this project")
            eid = c.execute("INSERT INTO experiments (project_id, dataset_id, name, model, system_prompt, template, total, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (project_id, ds["id"], name, model, system, template, ds["item_count"], int(time.time()))).lastrowid
        _active.add(eid)
    threading.Thread(target=_run, args=(store, gw, project_id, eid), name=f"experiment-{eid}", daemon=True).start()
    return get(store, project_id, eid)


def _finish(store: Store, eid: int, status: str, error: str | None = None) -> None:
    with store.catalog() as c:
        c.execute("UPDATE experiments SET status = ?, error = ?, finished_at = ? WHERE id = ?", (status, error, int(time.time()), eid))
    _active.discard(eid)


def _run(store: Store, gw: Gateway, project_id: int, eid: int) -> None:
    try:
        with store.catalog() as c:
            e = dict(c.execute("SELECT * FROM experiments WHERE id = ?", (eid,)).fetchone())
        items, after, streak = [], 0, 0
        while chunk := datasets.list_items(store, project_id, e["dataset_id"], 200, after):
            items += chunk
            after = chunk[-1]["id"]
        sysmsg = [{"role": "system", "content": e["system_prompt"]}] if e["system_prompt"] else []
        for it in items:
            inp = it["input"]
            msgs = sysmsg + (inp if _is_chat(inp) else [{"role": "user", "content": e["template"].replace("{{input}}", _text(inp))}])
            out = err = tid = None
            tin = tout = cost = None
            t0 = time.monotonic()
            try:
                r = gw.handle(project_id, "chat/completions", json.dumps({"model": e["model"], "messages": msgs}).encode(), {"session": f"experiment-{eid}"})
                j = json.loads(r.body) if r.body else {}
                if r.status >= 400:
                    err = str((j.get("error") or {}).get("message") if isinstance(j.get("error"), dict) else f"HTTP {r.status}")[:300]
                else:
                    ch = (j.get("choices") or [{}])[0].get("message") or {}
                    out = ch.get("content") or json.dumps(ch.get("tool_calls") or "", ensure_ascii=False)
                    u = j.get("usage") or {}
                    tin, tout, cost = u.get("prompt_tokens"), u.get("completion_tokens"), r.cost
                tid = r.headers.get("x-openlogfire-trace-id")
            except GatewayError as ge:
                err = str(ge)[:300]
            except (ValueError, TypeError, AttributeError) as ex:
                err = f"unreadable reply: {type(ex).__name__}"
            ms = int((time.monotonic() - t0) * 1000)
            streak = streak + 1 if err else 0
            with store.catalog() as c:
                c.execute("INSERT OR REPLACE INTO experiment_results (experiment_id, item_id, output, latency_ms, tokens_in, tokens_out, cost, error, trace_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                          (eid, it["id"], out, ms, tin, tout, cost, err, tid))
                c.execute("UPDATE experiments SET done = done + 1, failed = failed + ? WHERE id = ?", (1 if err else 0, eid))
            if streak >= STOP_AFTER_ERRORS:
                _finish(store, eid, "failed", f"stopped after {STOP_AFTER_ERRORS} failures in a row: {err}")
                return
        _finish(store, eid, "done")
    except Exception as ex:  # a background thread must never die silently
        _finish(store, eid, "failed", f"{type(ex).__name__}: {str(ex)[:200]}")


def _recover(store: Store, project_id: int) -> None:
    """A run with no live thread (the server restarted) is shown as failed, not as running forever."""
    with store.catalog() as c:
        for r in c.execute("SELECT id FROM experiments WHERE project_id = ? AND status = 'running'", (project_id,)).fetchall():
            if r[0] not in _active:
                c.execute("UPDATE experiments SET status = 'failed', error = 'interrupted: the server restarted during the run', finished_at = ? WHERE id = ?", (int(time.time()), r[0]))


def get(store: Store, project_id: int, eid: int) -> dict | None:
    _recover(store, project_id)
    with store.catalog() as c:
        r = c.execute("SELECT e.*, d.name AS dataset FROM experiments e LEFT JOIN datasets d ON d.id = e.dataset_id WHERE e.id = ? AND e.project_id = ?", (eid, project_id)).fetchone()
    return dict(r) if r else None


def list_all(store: Store, project_id: int) -> list[dict]:
    _recover(store, project_id)
    with store.catalog() as c:
        rows = [dict(r) for r in c.execute("SELECT e.*, d.name AS dataset FROM experiments e LEFT JOIN datasets d ON d.id = e.dataset_id WHERE e.project_id = ? ORDER BY e.id DESC", (project_id,))]
    for r in rows:
        r.update(summary(store, r["id"]))
    return rows


def results(store: Store, project_id: int, eid: int) -> list[dict]:
    """Each item of the experiment's dataset with its input, expected output, model output and whether they match."""
    e = get(store, project_id, eid)
    if e is None:
        return []
    with store.catalog() as c:
        res = {r["item_id"]: dict(r) for r in c.execute("SELECT * FROM experiment_results WHERE experiment_id = ?", (eid,))}
    out = []
    for it in datasets.list_items(store, project_id, e["dataset_id"], 1000):
        r = res.get(it["id"], {})
        exp = it["expected_output"]
        out.append({"item_id": it["id"], "input": _text(it["input"]), "expected": None if exp is None else _text(exp), "output": r.get("output"), "error": r.get("error"),
                    "latency_ms": r.get("latency_ms"), "tokens_in": r.get("tokens_in"), "tokens_out": r.get("tokens_out"), "cost": r.get("cost"), "trace_id": r.get("trace_id"),
                    "match": None if exp is None or r.get("output") is None else _norm(exp) == _norm(r["output"]), "pending": not r})
    return out


def summary(store: Store, eid: int) -> dict:
    with store.catalog() as c:
        rs = [dict(r) for r in c.execute("SELECT r.output, r.latency_ms, r.tokens_in, r.tokens_out, r.cost, r.error, i.expected_output FROM experiment_results r "
                                         "JOIN dataset_items i ON i.id = r.item_id WHERE r.experiment_id = ?", (eid,))]
    ok = [r for r in rs if r["output"] is not None]
    graded = [r for r in ok if r["expected_output"] is not None]
    hit = sum(1 for r in graded if _norm(json.loads(r["expected_output"])) == _norm(r["output"]))
    return {"avg_ms": round(sum(r["latency_ms"] or 0 for r in ok) / len(ok)) if ok else None, "cost": sum(r["cost"] or 0 for r in rs), "tokens": sum((r["tokens_in"] or 0) + (r["tokens_out"] or 0) for r in rs),
            "graded": len(graded), "matches": hit, "match_rate": round(100 * hit / len(graded)) if graded else None}


def delete(store: Store, project_id: int, eid: int) -> bool:
    if get(store, project_id, eid) is None:
        return False
    with store.catalog() as c:
        c.execute("DELETE FROM experiment_results WHERE experiment_id = ?", (eid,))
        c.execute("DELETE FROM experiments WHERE id = ? AND project_id = ?", (eid, project_id))
    return True
