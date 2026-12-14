"""Regression tests for the code-review fixes (serve ports, retention loop, keys, tolerance)."""

import json
import socket
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

import traceviewer.app as app_mod
from traceviewer.__main__ import UvicornServer, start_cleanup_loop
from traceviewer.app import create_app
from traceviewer.config import Config
from traceviewer.models import Span
from traceviewer.normalizer import _cost, normalize_span
from traceviewer.store import Store

T1, T2 = b"\x01" * 16, b"\x02" * 16
S = b"\x09" * 8


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _req(trace=T1, span=S, attrs=None, name="op"):
    req = ExportTraceServiceRequest()
    sp = req.resource_spans.add().scope_spans.add().spans.add()
    sp.trace_id, sp.span_id, sp.name = trace, span, name
    for k, v in (attrs or {}).items():
        a = sp.attributes.add()
        a.key = k
        if isinstance(v, str):
            a.value.string_value = v
        else:
            a.value.array_value.values.add().string_value = "x"
    return req


# 1. serve listens on both ports
def test_serve_listens_on_otlp_and_ui_ports(tmp_path):
    ui, otlp = _free_port(), _free_port()
    cfg = Config(db_path=str(tmp_path / "s.db"), ui_listen_addr=f"127.0.0.1:{ui}",
                 otlp_listen_addr=f"127.0.0.1:{otlp}")
    server = UvicornServer()
    t = threading.Thread(target=server.serve, args=(cfg,), daemon=True)
    t.start()
    try:
        for port in (ui, otlp):
            for _ in range(100):
                try:
                    assert httpx.get(f"http://127.0.0.1:{port}/healthz").status_code == 200
                    break
                except httpx.TransportError:
                    time.sleep(0.1)
            else:
                pytest.fail(f"port {port} never came up")
        r = httpx.post(f"http://127.0.0.1:{otlp}/v1/traces", content=_req().SerializeToString(),
                       headers={"Content-Type": "application/x-protobuf"})
        assert r.status_code == 200
        assert httpx.get(f"http://127.0.0.1:{otlp}/api/traces").status_code == 404  # ingest only
    finally:
        server.should_exit()
        t.join(timeout=15)
    with Store(cfg.db_path) as st:
        assert len(st.get_trace(1, T1)) == 1


# 2. retention loop
def test_cleanup_loop_runs_even_without_global_limits(tmp_path):
    stop = threading.Event()  # per-project retention and job purging need it
    t = start_cleanup_loop(Config(db_path=str(tmp_path / "c.db")), stop, interval=3600)
    assert t is not None
    stop.set()
    t.join(5)


def test_cleanup_loop_deletes_old_spans(tmp_path):
    db = str(tmp_path / "c.db")
    with Store(db) as st:
        st.upsert_spans(1, [Span(trace_id=T1, span_id=S, received_at=0)])
    stop = threading.Event()
    t = start_cleanup_loop(Config(db_path=db, retention_days=1), stop, interval=0.05)
    t.join(timeout=0.5)
    stop.set()
    with Store(db) as st:
        assert st.get_trace(1, T1) == []


def test_cleanup_retries_when_locked(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(time, "sleep", lambda _: None)
    calls = []
    orig = Store._cleanup

    def flaky(self, *a):
        calls.append(1)
        if len(calls) < 3:
            raise sqlite3.OperationalError("database is locked")
        return orig(self, *a)

    monkeypatch.setattr(Store, "_cleanup", flaky)
    with Store(tmp_path / "c.db") as st:
        assert st.cleanup(retention_days=1) == 0
    assert len(calls) == 3


# 3. span_content keyed by (trace_id, span_id)
def test_same_span_id_in_two_traces_keeps_separate_content(tmp_path):
    with Store(tmp_path / "k.db") as st:
        st.upsert_spans(1, [Span(trace_id=T1, span_id=S, content="one"),
                         Span(trace_id=T2, span_id=S, content="two")])
        assert (st.get_span_content(1, T1, S), st.get_span_content(1, T2, S)) == ("one", "two")
        st.cleanup(retention_days=0, now_ms=2**62)  # everything old: both go
        assert st.get_span_content(1, T1, S) is None and st.get_span_content(1, T2, S) is None


def test_api_and_ui_content_lookup_is_per_trace(tmp_path):
    db = str(tmp_path / "k.db")
    store = Store(db)
    store.upsert_spans(1, [Span(trace_id=T1, span_id=S, name="a", content='{"input":"one"}'),
                        Span(trace_id=T2, span_id=S, name="b", content='{"input":"two"}')])
    c = TestClient(create_app(Config(db_path=db), store=store))
    assert c.get(f"/api/traces/{T2.hex()}/spans/{S.hex()}/content").json()["content"] == '{"input":"two"}'
    assert "two" in c.get(f"/traces/{T2.hex()}/spans/{S.hex()}").text
    assert "one" not in c.get(f"/traces/{T2.hex()}/spans/{S.hex()}").text


# 4. ingest tolerance + threadpool
def test_normalizer_failure_rejects_only_that_span(tmp_path):
    def boom(span, raw):
        if span.name == "bad":
            raise RuntimeError("nope")
        return span

    from traceviewer.ingest import to_spans

    req = _req(name="good")
    bad = req.resource_spans[0].scope_spans[0].spans.add()
    bad.trace_id, bad.span_id, bad.name = T1, b"\x07" * 8, "bad"
    spans, rejected = to_spans(req, 1, normalize=boom)
    assert [s.name for s in spans] == ["good"] and rejected == 1


def test_odd_attribute_types_do_not_500(tmp_path):
    db = str(tmp_path / "o.db")
    with TestClient(create_app(Config(db_path=db))) as c:
        body = _req(attrs={"gen_ai.operation.name": [1], "gen_ai.request.model": "gpt-4o",
                           "gen_ai.usage.input_tokens": "12"}).SerializeToString()
        r = c.post("/v1/traces", content=body, headers={"Content-Type": "application/x-protobuf"})
        assert r.status_code == 200
        c.app.state.ingest.flush()
    with Store(db) as st:
        (sp,) = st.get_trace(1, T1)
        assert sp.tokens_in == 12 and sp.operation_name is None


def test_decode_runs_off_the_event_loop(tmp_path, monkeypatch):
    seen = []
    orig = app_mod.decode_request
    monkeypatch.setattr(app_mod, "decode_request",
                        lambda *a: seen.append(threading.current_thread()) or orig(*a))
    with TestClient(create_app(Config(db_path=str(tmp_path / "d.db")))) as c:
        c.post("/v1/traces", content=_req().SerializeToString(),
               headers={"Content-Type": "application/x-protobuf"})
    assert seen and seen[0] is not threading.main_thread()


# 5. pricing
def test_price_lookup_is_exact_not_prefix():
    assert _cost("gpt-4.1", 1_000_000, 0) == 2.00
    assert _cost("gpt-4.1-mini", 1_000_000, 0) == 0.40
    assert _cost("gpt-4o-2024-08-06", 1_000_000, 0) == 2.50
    assert _cost("gpt-4.1-turbo-unknown", 10, 10) is None
    assert _cost("totally-unknown", 10, 10) is None


def test_normalize_tolerates_junk_tokens():
    sp = Span(trace_id=T1, span_id=S, attributes=json.dumps(
        {"gen_ai.request.model": "gpt-4o", "gen_ai.usage.input_tokens": {"a": 1},
         "gen_ai.usage.output_tokens": "7"}))
    sp = normalize_span(sp, None)
    assert sp.tokens_in is None and sp.tokens_out == 7


# 6. get_trace_summary
def test_trace_summary_lookup(tmp_path):
    with Store(tmp_path / "t.db") as st:
        st.upsert_spans(1, [Span(trace_id=T1, span_id=S, name="r")])
        assert st.get_trace_summary(1, T1).root_name == "r"
        assert st.get_trace_summary(1, T2) is None


def test_api_unknown_trace_is_404(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    assert c.get(f"/api/traces/{T2.hex()}").status_code == 404


# 9. UI tree shows cycles / self-parents
def test_trace_page_renders_unreachable_spans(tmp_path):
    db = str(tmp_path / "u.db")
    a, b, selfp = b"\x0a" * 8, b"\x0b" * 8, b"\x0c" * 8
    store = Store(db)
    store.upsert_spans(1, [
        Span(trace_id=T1, span_id=a, parent_span_id=b, name="cycleA", start_ns=1, end_ns=2),
        Span(trace_id=T1, span_id=b, parent_span_id=a, name="cycleB", start_ns=2, end_ns=3),
        Span(trace_id=T1, span_id=selfp, parent_span_id=selfp, name="selfie", start_ns=3, end_ns=4),
    ])
    html = TestClient(create_app(Config(db_path=db), store=store)).get(f"/traces/{T1.hex()}").text
    for name in ("cycleA", "cycleB", "selfie"):
        assert name in html
