"""Domain models passed across the store seam."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class Span:
    """A single stored span.

    ``content`` is the heavy payload (messages / tool args) and is written to the
    separate ``span_content`` table; it is never returned by span read queries.
    """

    trace_id: bytes
    span_id: bytes
    parent_span_id: bytes | None = None
    name: str | None = None
    kind: int | None = None
    start_ns: int | None = None
    end_ns: int | None = None
    status: int | None = None
    service_name: str | None = None
    scope_name: str | None = None
    session_id: str | None = None
    semantic_kind: str | None = None
    operation_name: str | None = None
    model: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost: float | None = None
    error: bool | None = None
    attributes: str | None = None
    resource: str | None = None
    received_at: int | None = None
    content: str | bytes | None = None  # bytes = already zlib-packed by the ingest thread
    content_size: int | None = None  # utf-8 size of the unpacked content when ``content`` is packed


@dataclass(frozen=True, slots=True)
class TraceSummary:
    trace_id: bytes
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
    user_id: str | None = None


@dataclass(frozen=True, slots=True)
class SessionSummary:
    session_id: str
    trace_count: int
    span_count: int
    start_ns: int | None
    end_ns: int | None
    error_count: int


@dataclass(frozen=True, slots=True)
class TraceFilter:
    start_ns: int | None = None
    end_ns: int | None = None
    service_name: str | None = None
    error_only: bool = False
    span_name_text: str | None = None
    agent_only: bool = False
    user_id: str | None = None
    tag: str | None = None
    session_id: str | None = None
    score_name: str | None = None  # has a score of this name ...
    score_min: float | None = None  # ... with value in [min, max] ...
    score_max: float | None = None
    score_label: str | None = None  # ... or this categorical label
    sort: str | None = None  # "score_desc" / "score_asc" (needs score_name); default newest first
