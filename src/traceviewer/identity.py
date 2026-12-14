"""Who and what a trace is about: user, tags and metadata, read from the attribute names the common
instrumentations use (Langfuse, OpenInference, LangSmith, gen_ai / Logfire). Session ids live in normalizer.py."""

from __future__ import annotations

import json
from typing import Any, Iterable

USER_KEYS = ("user.id", "enduser.id", "langfuse.user.id")
TAG_KEYS = ("tag", "tags", "logfire.tags", "langfuse.trace.tags", "tag.tags")
METADATA_PREFIXES = ("langfuse.trace.metadata.", "langfuse.observation.metadata.", "langsmith.metadata.", "metadata.")
METADATA_JSON_KEYS = ("metadata", "langfuse.trace.metadata")  # a JSON object in one attribute (OpenInference)
NEEDLES = tuple(f'"{k}"' for k in USER_KEYS + TAG_KEYS)  # cheap substring test before parsing a span's attributes
MAX_TAGS, MAX_LEN = 20, 100


def user_of(attrs: dict) -> str | None:
    for k in USER_KEYS:
        v = attrs.get(k)
        if isinstance(v, list):
            v = v[0] if v else None
        if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v):
            return str(v)[:200]
    return None


def tags_of(attrs: dict) -> list[str]:
    out: list[str] = []
    for k in TAG_KEYS:
        v = attrs.get(k)
        if isinstance(v, str) and v[:1] == "[":
            try:
                v = json.loads(v)
            except ValueError:
                pass
        for t in v if isinstance(v, list) else [v]:
            if isinstance(t, (str, int)) and not isinstance(t, bool) and str(t) and str(t)[:MAX_LEN] not in out:
                out.append(str(t)[:MAX_LEN])
    return out[:MAX_TAGS]


def metadata_of(attrs: dict) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in METADATA_JSON_KEYS:
        v = attrs.get(k)
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except ValueError:
                continue
        if isinstance(v, dict):
            out.update(v)
    for k, v in attrs.items():
        for p in METADATA_PREFIXES:
            if k.startswith(p) and len(k) > len(p):
                out[k[len(p):]] = v
    return out


def of_spans(spans: Iterable) -> tuple[str | None, list[str]]:
    """(user, tags) of one trace: first user in start order, union of every span's tags."""
    user, tags = None, []
    for s in sorted(spans, key=lambda s: s.start_ns if s.start_ns is not None else 0):
        a = s.attributes
        if not a or not any(n in a for n in NEEDLES):
            continue
        try:
            attrs = json.loads(a)
        except ValueError:
            continue
        if isinstance(attrs, dict):
            user = user or user_of(attrs)
            tags += [t for t in tags_of(attrs) if t not in tags]
    return user, tags[:MAX_TAGS]


def mentions(spans: Iterable) -> bool:
    return any(s.attributes and any(n in s.attributes for n in NEEDLES) for s in spans)


def trace_meta(spans: list) -> dict:
    """What the trace view shows under the toolbar: user, session, tags, metadata (first value wins in start order)."""
    user, tags = of_spans(spans)
    meta: dict[str, Any] = {}
    for s in sorted(spans, key=lambda s: s.start_ns if s.start_ns is not None else 0):
        if s.attributes and "metadata" in s.attributes:
            try:
                a = json.loads(s.attributes)
            except ValueError:
                continue
            if isinstance(a, dict):
                for k, v in metadata_of(a).items():
                    meta.setdefault(k, v)
    return {"user": user, "session": next((s.session_id for s in spans if s.session_id), None), "tags": tags, "metadata": meta}
