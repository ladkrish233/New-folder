"""Classify raw OTLP spans: semantic kind, promoted fields, tokens/cost, content split,
and trace-level session resolution (see GLOSSARY.md, spec #14)."""

from __future__ import annotations

import json
import re
from typing import Any

from .models import Span

_OPS = {
    "invoke_agent": "agent", "create_agent": "agent",
    "chat": "llm", "text_completion": "llm", "generate_content": "llm",
    "execute_tool": "tool", "embeddings": "embedding", "retrieval": "retriever",
}
_VENDOR_KINDS = {
    "agent": "agent", "chain": "other", "llm": "llm", "tool": "tool",
    "retriever": "retriever", "embedding": "embedding", "workflow": "other",
}
_VENDOR_KEYS = ("langsmith.span.kind", "openinference.span.kind", "traceloop.span.kind")
_NAME_RULES = [
    (re.compile(r"\b(invoke_agent|agent)\b", re.I), "agent"),
    (re.compile(r"\b(execute_tool|tool)\b", re.I), "tool"),
    (re.compile(r"\b(retriev\w*|vector[_ ]search)\b", re.I), "retriever"),
    (re.compile(r"\bembed\w*", re.I), "embedding"),
    (re.compile(r"\b(chat|completion|llm|generate\w*)\b", re.I), "llm"),
]

# Heavy payload attribute -> content field. Moved out of `attributes`.
_CONTENT_KEYS = {
    "gen_ai.input.messages": "input", "gen_ai.system_instructions": "system",
    "gen_ai.output.messages": "output", "final_result": "output",
    "gen_ai.tool.call.arguments": "tool_arguments", "tool_arguments": "tool_arguments",
    "gen_ai.tool.call.result": "tool_result", "tool_response": "tool_result",
}

# USD per 1M tokens (in, out); matched by model prefix. shortcut: tiny static table,
# move to config when more models matter.
PRICES = {"gpt-4o-mini": (0.15, 0.60), "gpt-4o": (2.50, 10.00), "gpt-4.1": (2.00, 8.00)}


def _kind(attrs: dict[str, Any], name: str) -> str:
    op = attrs.get("gen_ai.operation.name")
    if op in _OPS:
        return _OPS[op]
    for k in _VENDOR_KEYS:
        v = attrs.get(k)
        if isinstance(v, str) and v.lower() in _VENDOR_KINDS:
            return _VENDOR_KINDS[v.lower()]
    return next((k for rx, k in _NAME_RULES if rx.search(name)), "other")


def _cost(model: str | None, tin: int | None, tout: int | None) -> float | None:
    if not model or tin is None and tout is None:
        return None
    for prefix in sorted(PRICES, key=len, reverse=True):
        if model.startswith(prefix):
            pin, pout = PRICES[prefix]
            return ((tin or 0) * pin + (tout or 0) * pout) / 1e6
    return None


def _is_audio(k: str) -> bool:
    return "audio" in k.lower()


def _strip_audio(v: Any) -> Any:
    if isinstance(v, dict):
        if "audio" in str(v.get("type", "")).lower():
            return None
        return {k: _strip_audio(x) for k, x in v.items() if not _is_audio(k)}
    if isinstance(v, list):
        return [x for x in (_strip_audio(i) for i in v) if x is not None]
    return v


def _content_value(v: Any) -> Any:
    if isinstance(v, str) and v[:1] in "[{":
        try:
            return json.dumps(_strip_audio(json.loads(v)))
        except ValueError:
            pass
    return v


def normalize_span(span: Span, raw: Any) -> Span:
    """Per-span half of normalization. Session needs the whole trace: see resolve_sessions."""
    attrs: dict[str, Any] = json.loads(span.attributes or "{}")
    for k in [k for k in attrs if _is_audio(k)]:
        del attrs[k]
    content: dict[str, Any] = {}
    for k, field in _CONTENT_KEYS.items():
        if k in attrs:
            content[field] = _content_value(attrs.pop(k))
    span.semantic_kind = _kind(attrs, span.name or "")
    span.operation_name = attrs.get("gen_ai.operation.name")
    model = attrs.get("gen_ai.response.model") or attrs.get("gen_ai.request.model")
    span.model = model if isinstance(model, str) else None
    # Leaf usage only; gen_ai.aggregated_usage.* stays in attributes, never promoted.
    span.tokens_in = attrs.get("gen_ai.usage.input_tokens", attrs.get("gen_ai.usage.prompt_tokens"))
    span.tokens_out = attrs.get("gen_ai.usage.output_tokens", attrs.get("gen_ai.usage.completion_tokens"))
    span.cost = _cost(span.model, span.tokens_in, span.tokens_out)
    span.attributes = json.dumps(attrs)
    span.content = json.dumps(content) if content else None
    return span


def resolve_sessions(spans: list[Span]) -> list[Span]:
    """Set session_id on every span of each trace: root-most gen_ai.conversation.id,
    else root-most session.id, else None. Returns the spans whose value changed."""
    by_trace: dict[bytes, list[Span]] = {}
    for s in spans:
        by_trace.setdefault(s.trace_id, []).append(s)
    changed = []
    for group in by_trace.values():
        ids = {s.span_id: s for s in group}

        def depth(s: Span) -> int:
            d, seen = 0, set()
            while s.parent_span_id in ids and s.span_id not in seen:
                seen.add(s.span_id)
                s = ids[s.parent_span_id]
                d += 1
            return d

        order = sorted(group, key=lambda s: (depth(s), s.start_ns or 0))
        attrs = {s.span_id: json.loads(s.attributes or "{}") for s in order}
        sid = None
        for key in ("gen_ai.conversation.id", "session.id"):
            sid = next((attrs[s.span_id][key] for s in order if attrs[s.span_id].get(key)), None)
            if sid:
                break
        for s in group:
            if s.session_id != sid:
                s.session_id = sid
                changed.append(s)
    return changed
