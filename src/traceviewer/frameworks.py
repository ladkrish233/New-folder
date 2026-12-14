"""LangChain/LangGraph attribute dialects -> the viewer's content shape (gen_ai message parts).

Routes: OpenInference (llm.*_messages.N.*, input.value/output.value), Traceloop (traceloop.entity.input/output),
LangSmith OTel (gen_ai.prompt/gen_ai.completion). Each dumps LangChain-serialized messages in a different shape;
this module reads all of them and returns what normalize_span stores as content."""

from __future__ import annotations

import ast
import json
import re
from typing import Any

_ROLES = {"human": "user", "ai": "assistant", "system": "system", "tool": "tool", "user": "user", "assistant": "assistant"}
_INPUT_KEYS = ("input.value", "traceloop.entity.input", "gen_ai.prompt")
_OUTPUT_KEYS = ("output.value", "traceloop.entity.output", "gen_ai.completion")
CONSUMED = _INPUT_KEYS + _OUTPUT_KEYS + ("gen_ai.task.input", "gen_ai.task.output", "input.mime_type", "output.mime_type")


def _json(v: Any) -> Any:
    if isinstance(v, str) and v[:1] in "[{":
        try:
            return json.loads(v)
        except ValueError:
            return v
    return v


def _text(c: Any) -> str:
    """Message content: str, or a list of content blocks ({type:text,text}) -> plain text."""
    if isinstance(c, list):
        return "\n".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in c if not isinstance(b, dict) or "text" in b)
    return c if isinstance(c, str) else "" if c is None else json.dumps(c)


def _message(role: str, content: Any, tool_calls: list, tool_call_id: Any = None) -> dict | None:
    role = _ROLES.get(role)
    if role is None:
        return None
    ps: list[dict] = []
    if role == "tool":
        ps.append({"type": "tool_call_response", "id": tool_call_id, "result": _text(content)})
    elif _text(content):
        ps.append({"type": "text", "content": _text(content)})
    for tc in tool_calls:
        ps.append({"type": "tool_call", "id": tc.get("id"), "name": tc.get("name"), "arguments": json.dumps(tc.get("args", {}))})
    return {"role": role, "parts": ps}


def lc_message(m: Any) -> dict | None:
    """One LangChain message in any shape the routes emit: ('user','hi') pair, {type,content},
    {type,data:{..}} (OpenInference), {lc:1,kwargs:{..}} (constructor dump) -> {role, parts}."""
    if isinstance(m, (list, tuple)) and len(m) == 2 and isinstance(m[0], str):
        return _message(m[0], m[1], [])
    if not isinstance(m, dict):
        return None
    if m.get("lc") == 1 and isinstance(m.get("kwargs"), dict):
        m = m["kwargs"]
    elif isinstance(m.get("data"), dict):
        m = m["data"]
    return _message(m.get("type") or m.get("role") or "", m.get("content"), m.get("tool_calls") or [], m.get("tool_call_id"))


def find_messages(v: Any) -> list | None:
    """Drill to a LangChain message list: {messages}, {inputs|outputs:..}, [[msgs]], {generations:[[{message}]]}."""
    v = _json(v)
    if isinstance(v, dict):
        if "generations" in v:
            return [g.get("message") for gs in v["generations"] for g in gs if isinstance(g, dict)]
        for k in ("messages", "inputs", "outputs"):
            if k in v:
                return find_messages(v[k])
        return None
    if isinstance(v, list):
        if len(v) == 1 and isinstance(v[0], list) and not (len(v[0]) == 2 and isinstance(v[0][0], str)):
            return find_messages(v[0])  # [[msg, ...]] batch of one
        return v
    return None


def lc_messages(v: Any) -> list[dict]:
    return [m for m in map(lc_message, find_messages(v) or []) if m]


_OI = re.compile(r"^llm\.(input|output)_messages\.(\d+)\.message\.(.+)$")


def oi_messages(attrs: dict, side: str) -> list[dict]:
    """OpenInference flattened llm.<side>_messages.N.message.* -> [{role, parts}]."""
    by: dict[int, dict] = {}
    for k, v in attrs.items():
        m = _OI.match(k)
        if m and m[1] == side:
            by.setdefault(int(m[2]), {})[m[3]] = v
    out = []
    for _, f in sorted(by.items()):
        tcs: dict[int, dict] = {}
        for k, v in f.items():
            t = re.match(r"tool_calls\.(\d+)\.tool_call\.(?:function\.)?(\w+)$", k)
            if t:
                tcs.setdefault(int(t[1]), {})[{"arguments": "args"}.get(t[2], t[2])] = v
        calls = [{**c, "args": _json(c.get("args", "{}"))} for _, c in sorted(tcs.items())]
        msg = _message(f.get("role", ""), f.get("content"), calls, f.get("tool_call_id"))
        if msg:
            out.append(msg)
    return out


def _unwrap_tool_text(v: Any) -> str:
    """ToolMessage in any dump shape ({output:{..}}, {type,data}, constructor) -> its content text."""
    v = _json(v)
    if isinstance(v, dict) and isinstance(v.get("output"), (dict, str)):
        v = _json(v["output"])
    m = lc_message(v) if isinstance(v, dict) else None
    if m and m["parts"]:
        p = m["parts"][0]
        return p.get("result", p.get("content", ""))
    return v if isinstance(v, str) else json.dumps(v)


def _tool_args(v: Any) -> Any:
    """Tool input: dict (LangSmith), {input_str: python-repr} (Traceloop). Anything else has no arg names."""
    v = _json(v)
    if isinstance(v, dict) and "input_str" in v:
        try:
            v = ast.literal_eval(v["input_str"])
        except (ValueError, SyntaxError):
            return None
    return v if isinstance(v, dict) else None


def adapt(attrs: dict, kind: str) -> tuple[dict, str]:
    """Pop the dialect's payload keys out of `attrs`; return (content fields, semantic kind).
    A chain/agent span whose output holds a whole conversation (a human message plus replies) is the
    agent run: it gets all_messages and kind 'agent'. Spans without any of these keys are untouched."""
    if not any(k in attrs for k in CONSUMED + ("llm.input_messages.0.message.role", "llm.output_messages.0.message.role")):
        return {}, kind
    inp = next((attrs[k] for k in _INPUT_KEYS if k in attrs), None)
    out = next((attrs[k] for k in _OUTPUT_KEYS if k in attrs), None)
    c: dict[str, Any] = {}
    if kind == "tool":
        args = _tool_args(inp)
        if args is not None:
            c["tool_arguments"] = json.dumps(args)
        if out is not None:
            c["tool_result"] = _unwrap_tool_text(out)
    elif kind == "llm":
        i = oi_messages(attrs, "input") or lc_messages(inp)
        o = oi_messages(attrs, "output") or lc_messages(out)
        if i:
            c["input"] = json.dumps(i)
        if o:
            c["output"] = json.dumps(o)
    else:
        msgs = lc_messages(out)
        if any(m["role"] == "user" for m in msgs) and any(m["role"] == "assistant" for m in msgs):
            c["all_messages"] = json.dumps(msgs)
            last = next((p["content"] for m in reversed(msgs) if m["role"] == "assistant" for p in m["parts"] if p["type"] == "text"), "")
            c["output"] = last
            kind = "agent"
    for k in CONSUMED:
        attrs.pop(k, None)
    for k in [k for k in attrs if _OI.match(k)]:
        del attrs[k]
    return c, kind
