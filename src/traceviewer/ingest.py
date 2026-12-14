"""OTLP/HTTP ingest: raw decode, minimal span mapping, single writer thread.

Decoding is isolated from storage. #18 plugs classification / content split in
through the ``normalize`` hook of :func:`to_spans`.
"""

from __future__ import annotations

import base64
import json
import logging
import queue
import threading
import time
import zlib
from typing import Any, Callable

from google.protobuf import json_format
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

from .models import Span
from .normalizer import normalize_span, resolve_sessions
from .store import Store, pack_span

logger = logging.getLogger(__name__)

# Hook: (mapped Span, raw protobuf span) -> Span. Default is identity.
Normalizer = Callable[[Span, Any], Span]


class DecodeError(ValueError):
    pass


class TooLarge(Exception):
    pass


def inflate(body: bytes, max_bytes: int) -> bytes:
    """Gunzip with an output cap so a small bomb cannot exhaust memory."""
    try:
        d = zlib.decompressobj(wbits=31)
        out = d.decompress(body, max_bytes + 1)
        if len(out) > max_bytes or d.unconsumed_tail:
            raise TooLarge
        if not d.eof:
            raise DecodeError("truncated gzip body")
        return out
    except zlib.error as e:
        raise DecodeError(f"bad gzip body: {e}") from e


def _hex_ids_to_b64(node: Any) -> None:
    # OTLP/JSON ids are hex; protobuf JSON expects base64.
    if isinstance(node, dict):
        for k, v in node.items():
            if k in ("traceId", "spanId", "parentSpanId") and isinstance(v, str):
                try:
                    node[k] = base64.b64encode(bytes.fromhex(v)).decode()
                except ValueError as e:
                    raise DecodeError(f"bad hex id in {k}") from e
            else:
                _hex_ids_to_b64(v)
    elif isinstance(node, list):
        for v in node:
            _hex_ids_to_b64(v)


def decode_request(body: bytes, is_json: bool) -> ExportTraceServiceRequest:
    req = ExportTraceServiceRequest()
    try:
        if is_json:
            doc = json.loads(body)
            _hex_ids_to_b64(doc)
            json_format.ParseDict(doc, req, ignore_unknown_fields=True)
        else:
            req.ParseFromString(body)
    except DecodeError:
        raise
    except Exception as e:  # json / protobuf parse errors are all permanent
        raise DecodeError(str(e)) from e
    return req


def _any(v) -> Any:
    which = v.WhichOneof("value")
    if which is None:
        return None
    val = getattr(v, which)
    if which == "bytes_value":
        return base64.b64encode(val).decode()
    if which == "array_value":
        return [_any(x) for x in val.values]
    if which == "kvlist_value":
        return _attrs(val.values)
    return val


def _attrs(kvs) -> dict[str, Any]:
    return {kv.key: _any(kv.value) for kv in kvs}


def to_spans(
    req: ExportTraceServiceRequest,
    received_at: int,
    normalize: Normalizer | None = None,
) -> tuple[list[Span], int]:
    """Map a request to Spans. Returns (spans, rejected_count)."""
    spans: list[Span] = []
    rejected = 0
    for rs in req.resource_spans:
        resource = _attrs(rs.resource.attributes)
        resource_json = json.dumps(resource)
        service = resource.get("service.name")
        for ss in rs.scope_spans:
            for raw in ss.spans:
                if len(raw.trace_id) != 16 or len(raw.span_id) != 8:
                    rejected += 1
                    continue
                span = Span(
                    trace_id=raw.trace_id,
                    span_id=raw.span_id,
                    parent_span_id=raw.parent_span_id or None,
                    name=raw.name,
                    kind=raw.kind,
                    start_ns=raw.start_time_unix_nano,
                    end_ns=raw.end_time_unix_nano,
                    status=raw.status.code,
                    service_name=service if isinstance(service, str) else None,
                    scope_name=ss.scope.name or None,
                    error=raw.status.code == 2,
                    attributes=json.dumps(_attrs(raw.attributes)),
                    resource=resource_json,
                    received_at=received_at,
                )
                try:
                    spans.append(pack_span(normalize(span, raw) if normalize else span))
                except Exception:
                    logger.exception("ingest: normalizer failed, rejecting span")
                    rejected += 1
    return spans, rejected


class Ingestor:
    """Bounded queue drained by one writer thread that owns the Store."""

    def __init__(self, db_path: str, queue_size: int, normalize: Normalizer | None = None):
        self._db_path = db_path
        self._q: queue.Queue[tuple[int, list[Span]]] = queue.Queue(maxsize=queue_size)
        self._normalize = normalize or normalize_span
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._run = threading.Event()
        self._run.set()

    def _start(self) -> None:
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="ingest-writer", daemon=True)
                self._thread.start()

    COALESCE_SPANS = 4000  # one transaction per this many spans (or whatever is already queued)

    def _drain(self, first: tuple[int, list[Span]]) -> list[tuple[int, list[Span]]]:
        """First item plus whatever else is already queued, up to COALESCE_SPANS: fewer, larger transactions."""
        items, n = [first], len(first[1])
        while n < self.COALESCE_SPANS:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            items.append(item)
            n += len(item[1])
        return items

    def _loop(self) -> None:
        store = Store(self._db_path)
        try:
            while not (self._stop.is_set() and self._q.empty()):
                self._run.wait()
                try:
                    items = self._drain(self._q.get(timeout=0.1))
                except queue.Empty:
                    continue
                by_project: dict[int, list[Span]] = {}
                for project_id, batch in items:
                    by_project.setdefault(project_id, []).extend(batch)
                for project_id, batch in by_project.items():
                    try:
                        store.upsert_spans(project_id, self._with_sessions(store, project_id, batch))
                    except Exception:
                        logger.exception("ingest: dropped batch of %d spans", len(batch))
                for _ in items:
                    self._q.task_done()
        finally:
            store.close()

    @staticmethod
    def _with_sessions(store: Store, project_id: int, batch: list[Span]) -> list[Span]:
        # Session is trace-level but spans arrive across requests: merge in the spans
        # already stored for these traces, resolve, and re-write any whose id changed.
        # shortcut: re-reads each touched trace per batch, fine at v1 volumes.
        new = {(s.trace_id, s.span_id) for s in batch}
        old = [
            s for t in {s.trace_id for s in batch}
            for s in store.get_trace(project_id, t) if (s.trace_id, s.span_id) not in new
        ]
        return batch + [s for s in resolve_sessions(batch + old) if (s.trace_id, s.span_id) not in new]

    @property
    def db_path(self) -> str:
        return self._db_path

    def submit(self, req: ExportTraceServiceRequest, project_id: int) -> int:
        """Enqueue for one project; returns rejected-span count. Raises queue.Full on backpressure."""
        spans, rejected = to_spans(req, time.time_ns() // 1_000_000, self._normalize)
        if spans:
            self._start()
            self._q.put_nowait((project_id, spans))
        return rejected

    def flush(self) -> None:
        self._q.join()

    def pause_writer(self) -> None:  # test hook
        self._run.clear()

    def resume_writer(self) -> None:
        self._run.set()

    def stop(self) -> None:
        self._run.set()
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
