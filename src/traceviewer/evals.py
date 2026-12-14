"""LLM-as-judge evals. An eval = a judge prompt with ``{{input}}`` / ``{{output}}``, a score type, a sampling rate and a trace
filter. It runs as a job (``run_eval``) either over the traces that arrived since its cursor (the scheduler submits these)
or on demand over a dataset, and writes scores with ``source = 'eval'``.

The judge is any OpenAI-compatible ``/chat/completions`` endpoint, called with ``netguard`` (stdlib urllib, SSRF-guarded).
It is configured from the environment (so the API key never reaches the database or the UI), per deployment or per project:

    OPENLOGFIRE_JUDGE_URL    base URL (``.../v1``) or the full ``.../chat/completions`` URL
    OPENLOGFIRE_JUDGE_KEY    API key (or OPENLOGFIRE_JUDGE_KEY_FILE: a path, e.g. a Docker secret); never logged
    OPENLOGFIRE_JUDGE_MODEL  default model (an eval may set its own)
    ...suffix __<PROJECT_SLUG> (upper case, - as _) on any of them overrides for that project, e.g. OPENLOGFIRE_JUDGE_URL__MY_APP

The key is env-only: encrypting it at rest would need a crypto dependency, so it is simply never stored.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time

from . import datasets, netguard
from .models import TraceFilter
from .store import SCORE_TYPES, Store

logger = logging.getLogger(__name__)
MAX_PER_RUN = 25  # traces judged per "new traces" run
SETTLE_S = 10  # a trace is judged once it has been quiet this long
MAX_TEXT = 8000  # chars of input / output sent to the judge
MAX_DATASET_ITEMS = 1000
FILTER_KEYS = {"service": str, "tag": str, "user": str, "q": str, "error_only": bool}
INSTRUCTIONS = {
    "numeric": "Reply with only a number (for example 0.8). No other text.",
    "boolean": "Reply with only true or false. No other text.",
    "categorical": "Reply with only one short label (one or two words). No other text.",
}
_TRUE, _FALSE = ("true", "yes", "pass", "1"), ("false", "no", "fail", "0")


class EvalError(ValueError):
    status = 422


# -- configuration ----------------------------------------------------------------------------------------
def _env(name: str, suffix: str) -> str:
    return os.environ.get(f"{name}__{suffix}") or os.environ.get(name) or ""


def judge_config(store: Store, project_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT slug FROM projects WHERE id = ?", (project_id,)).fetchone()
    suffix = re.sub(r"[^A-Z0-9]", "_", (r[0] if r else "").upper())
    url = _env("OPENLOGFIRE_JUDGE_URL", suffix).strip()
    if not url:
        return None
    key = _env("OPENLOGFIRE_JUDGE_KEY", suffix)
    kf = _env("OPENLOGFIRE_JUDGE_KEY_FILE", suffix)
    if not key and kf:
        try:
            key = open(kf, encoding="utf-8").read().strip()
        except OSError:
            raise EvalError("judge key file cannot be read") from None
    if not url.rstrip("/").endswith("/chat/completions"):
        url = url.rstrip("/") + "/chat/completions"
    return {"url": url, "key": key, "model": _env("OPENLOGFIRE_JUDGE_MODEL", suffix)}


# -- definitions ------------------------------------------------------------------------------------------
def _row(r) -> dict:
    d = dict(r)
    d["filter"], d["enabled"] = json.loads(d["filter"]), bool(d["enabled"])
    return d


def create(store: Store, project_id: int, b: dict) -> dict:
    name, jp, st = b.get("name"), b.get("judge_prompt"), b.get("score_type")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        raise EvalError("name must be 1-100 characters")
    if not isinstance(jp, str) or not re.search(r"\{\{\s*(input|output)\s*\}\}", jp) or len(jp) > 20_000:
        raise EvalError("judge_prompt must use {{input}} and/or {{output}} (at most 20000 characters)")
    if st not in SCORE_TYPES:
        raise EvalError(f"score_type must be one of {', '.join(SCORE_TYPES)}")
    rate = b.get("sample_rate", 1)
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 < rate <= 1:
        raise EvalError("sample_rate must be above 0 and at most 1")
    flt = b.get("filter") or {}
    if not isinstance(flt, dict) or any(k not in FILTER_KEYS or not isinstance(v, FILTER_KEYS[k]) for k, v in flt.items()):
        raise EvalError(f"filter keys: {', '.join(FILTER_KEYS)}")
    model = b.get("model", "")
    if not isinstance(model, str) or len(model) > 200:
        raise EvalError("model must be a string")
    with store.catalog() as c:
        if c.execute("SELECT 1 FROM evals WHERE project_id = ? AND name = ?", (project_id, name.strip())).fetchone():
            raise EvalError("an eval with that name already exists")
        eid = c.execute("INSERT INTO evals (project_id, name, judge_prompt, score_type, sample_rate, filter, model, cursor_ns, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (project_id, name.strip(), jp, st, float(rate), json.dumps(flt), model.strip(),
                                                              time.time_ns(), int(time.time()))).lastrowid  # only traces from now on
    return get(store, project_id, eid)


def get(store: Store, project_id: int, eval_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT * FROM evals WHERE id = ? AND project_id = ?", (eval_id, project_id)).fetchone()
    return _row(r) if r else None


def list_all(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        return [_row(r) for r in c.execute("SELECT * FROM evals WHERE project_id = ? ORDER BY id", (project_id,))]


def set_enabled(store: Store, project_id: int, eval_id: int, enabled) -> dict | None:
    if not isinstance(enabled, bool):
        raise EvalError("enabled must be true or false")
    with store.catalog() as c:
        c.execute("UPDATE evals SET enabled = ? WHERE id = ? AND project_id = ?", (int(enabled), eval_id, project_id))
    return get(store, project_id, eval_id)


def delete(store: Store, project_id: int, eval_id: int) -> bool:
    with store.catalog() as c:
        return c.execute("DELETE FROM evals WHERE id = ? AND project_id = ?", (eval_id, project_id)).rowcount > 0


# -- judging ----------------------------------------------------------------------------------------------
def _fill(template: str, values: dict) -> str:
    return re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: values.get(m.group(1), m.group(0)), template)  # single pass: values are not re-expanded


def call_judge(cfg: dict, ev: dict, input_: str, output: str) -> str:
    """One chat-completion round trip; the reply text. Errors never include the key or the response body."""
    body = {"model": ev["model"] or cfg["model"], "temperature": 0, "max_tokens": 200, "messages": [
        {"role": "system", "content": INSTRUCTIONS[ev["score_type"]]},
        {"role": "user", "content": _fill(ev["judge_prompt"], {"input": input_[:MAX_TEXT], "output": output[:MAX_TEXT]})}]}
    headers = {"Content-Type": "application/json", "User-Agent": "openlogfire-eval"}
    if cfg["key"]:
        headers["Authorization"] = "Bearer " + cfg["key"]
    try:
        status, raw = netguard.request(cfg["url"], json.dumps(body).encode(), headers, timeout=30)
    except netguard.Blocked as e:
        raise EvalError(f"judge URL refused: {e}") from None
    except OSError as e:
        raise EvalError(f"judge unreachable: {str(e)[:200]}") from None
    if status != 200:
        raise EvalError(f"judge returned HTTP {status}")
    try:
        return str(json.loads(raw)["choices"][0]["message"]["content"]).strip()
    except (ValueError, KeyError, IndexError, TypeError):
        raise EvalError("judge reply is not an OpenAI-style chat completion") from None


def parse_verdict(score_type: str, text: str) -> dict:
    """{value, label} from the judge's reply, or EvalError when it does not fit the score type."""
    t = text.strip()
    if score_type == "numeric":
        m = re.search(r"-?\d+(?:\.\d+)?", t)
        if not m:
            raise EvalError("judge reply has no number")
        return {"value": float(m.group()), "label": None}
    if score_type == "boolean":
        w = (re.split(r"\W+", t.lower().strip(" '\"`*."), maxsplit=1)[0] if t else "")
        if w in _TRUE or w in _FALSE:
            return {"value": w in _TRUE, "label": None}
        raise EvalError("judge reply is not true/false")
    label = t.splitlines()[0].strip(" '\"`*.")[:100] if t else ""
    if not label:
        raise EvalError("judge reply is empty")
    return {"value": None, "label": label}


def _text(v) -> str:
    if isinstance(v, str) and v[:1] in "[{":
        try:
            v = json.loads(v)
        except ValueError:
            return v
    if isinstance(v, list) and v and all(isinstance(m, dict) and "role" in m for m in v):
        parts = v[-1].get("parts", v[-1].get("content"))
        return parts if isinstance(parts, str) else "\n".join(p.get("content", "") if isinstance(p, dict) and isinstance(p.get("content"), str) else json.dumps(p)
                                                           for p in (parts if isinstance(parts, list) else [parts]))
    return v if isinstance(v, str) else "" if v is None else json.dumps(v)


def trace_io(store: Store, project_id: int, trace_id: bytes) -> tuple[str, str] | None:
    """(input, output) text of a trace, from the content of its agent/root span; None when the trace has no such text."""
    spans = store.get_trace(project_id, trace_id)
    ids = {s.span_id for s in spans}
    roots = [s for s in spans if s.parent_span_id not in ids]
    for s in sorted(spans, key=lambda s: (s.operation_name != "invoke_agent", s not in roots)):
        c = store.get_span_content(project_id, trace_id, s.span_id)
        try:
            c = json.loads(c) if c else {}
        except ValueError:
            c = {}
        a = json.loads(s.attributes) if s.attributes and s.attributes[:1] == "{" else {}
        i = c.get("input", a.get("input.value"))
        o = c.get("output", a.get("output.value", a.get("final_result")))
        if i is not None or o is not None:
            return _text(i), _text(o)
    return None


# -- running ----------------------------------------------------------------------------------------------
def validate_run(params: dict) -> dict:
    from .jobs import BadJob

    eid, mode = params.get("eval_id"), params.get("mode", "dataset" if params.get("dataset_id") else "new")
    if not isinstance(eid, int) or isinstance(eid, bool) or eid < 1:
        raise BadJob("eval_id must be a positive integer")
    if mode not in ("new", "dataset"):
        raise BadJob("mode must be new or dataset")
    out = {"eval_id": eid, "mode": mode, "format": "json"}
    if mode == "dataset":
        did = params.get("dataset_id")
        if not isinstance(did, int) or isinstance(did, bool) or did < 1:
            raise BadJob("dataset_id must be a positive integer")
        out["dataset_id"] = did
    return out


def _score(store: Store, project_id: int, ev: dict, trace_id: bytes, cfg: dict, input_: str, output: str) -> bool:
    reply = call_judge(cfg, ev, input_, output)
    v = parse_verdict(ev["score_type"], reply)
    got = store.add_score(project_id, trace_id, ev["name"], ev["score_type"], v["value"], v["label"], reply[:500], "eval", f"eval:{ev['name']}")
    return got is not None


def run(store: Store, project_id: int, params: dict, out_path: str, progress) -> None:
    from .jobs import BadJob

    ev = get(store, project_id, params["eval_id"])
    if ev is None:
        raise BadJob("eval not found")
    try:
        cfg = judge_config(store, project_id)
    except EvalError as e:
        raise BadJob(str(e)) from None
    if cfg is None:
        raise BadJob("no judge endpoint configured: set OPENLOGFIRE_JUDGE_URL (and OPENLOGFIRE_JUDGE_KEY) for the viewer")
    done = {"scored": 0, "skipped": 0, "errors": 0, "last_error": None}
    streak = 0

    def judge(tid: bytes, i, o) -> None:
        nonlocal streak
        try:
            ok = _score(store, project_id, ev, tid, cfg, i, o)
            done["scored" if ok else "skipped"] += 1
            streak = 0
        except EvalError as e:
            done["errors"] += 1
            done["last_error"] = str(e)
            streak += 1
            if streak >= (1 if params["mode"] == "new" else 3):  # new-trace runs stop at once so the cursor stays on the failed trace
                raise BadJob(f"stopped after {streak} failure(s): {e}") from None
        progress(done["scored"] + done["skipped"] + done["errors"])

    if params["mode"] == "dataset":
        if datasets.get(store, project_id, params["dataset_id"]) is None:
            raise BadJob("dataset not found")
        after, seen = 0, 0
        while seen < MAX_DATASET_ITEMS:
            page = datasets.list_items(store, project_id, params["dataset_id"], 100, after)
            if not page:
                break
            for it in page:
                after, seen = it["id"], seen + 1
                tid = bytes.fromhex(it["trace_id"]) if it["trace_id"] else None
                if tid is None or store.get_trace_summary(project_id, tid) is None:
                    done["skipped"] += 1  # no live trace to attach the score to
                    continue
                judge(tid, _text(it["input"]), _text(it["expected_output"]))
    else:
        f = ev["filter"]
        flt = TraceFilter(start_ns=ev["cursor_ns"] + 1, service_name=f.get("service"), error_only=bool(f.get("error_only")),
                          span_name_text=f.get("q"), user_id=f.get("user"), tag=f.get("tag"))
        # shortcut: looks at the newest 500 traces past the cursor; a bigger backlog skips its oldest part
        found = [t for t in store.list_traces(project_id, flt, 500) if (t.end_ns or t.start_ns or 0) < time.time_ns() - SETTLE_S * 10**9]
        for t in sorted(found, key=lambda t: t.start_ns or 0)[:MAX_PER_RUN]:
            if random.random() < ev["sample_rate"]:
                io = trace_io(store, project_id, t.trace_id)
                if io is None:
                    done["skipped"] += 1
                else:
                    judge(t.trace_id, *io)  # raises (cursor stays) when the judge keeps failing
            with store.catalog() as c:
                c.execute("UPDATE evals SET cursor_ns = MAX(cursor_ns, ?) WHERE id = ?", (t.start_ns or 0, ev["id"]))
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(done, fh)
