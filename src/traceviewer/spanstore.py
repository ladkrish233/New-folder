"""The span-storage surface the rest of the app depends on.

``Store`` (SQLite, one file per project per month) is the only implementation. Another backend (Postgres,
ClickHouse) implements this Protocol; docs/storage.md says how each method maps. Accounts/tenancy stay in
the catalog and are not part of this seam.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .models import SessionSummary, Span, TraceFilter, TraceSummary


@runtime_checkable
class SpanStore(Protocol):
    def write_batch(self, project_id: int, spans: list[Span], resolve: bool = False) -> int:
        """Upsert spans (and their content) by (project, trace, span) id; keep summaries/rollups consistent."""

    def get_trace(self, project_id: int, trace_id: bytes) -> list[Span]: ...

    def get_trace_summary(self, project_id: int, trace_id: bytes) -> TraceSummary | None: ...

    def list_traces(self, project_id: int, trace_filter: TraceFilter | None = None, limit: int | None = None,
                    after: tuple[int, bytes] | None = None) -> list[TraceSummary]:
        """Newest first, keyset pagination via ``after`` = (start_ns, trace_id)."""

    def list_sessions(self, project_id: int, limit: int | None = None) -> list[SessionSummary]: ...

    def get_session(self, project_id: int, session_id: str) -> list[TraceSummary]: ...

    def get_span_content(self, project_id: int, trace_id: bytes, span_id: bytes) -> str | None: ...

    def metrics(self, project_id: int, lo_s: int, hi_s: int, group_by: tuple[str, ...] = (),
                interval_s: int = 3600) -> list[dict]:
        """Pre-aggregated series, hour-aligned; never scans span rows."""

    def cleanup(self, retention_days: int | None = None, max_bytes: int | None = None, now_ms: int | None = None,
                retention_error_days: int | None = None, min_idle_s: float = 300) -> int:
        """Apply retention; returns spans removed."""
