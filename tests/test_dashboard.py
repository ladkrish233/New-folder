"""Phase 2 / 4: dashboards-lite from the rollups (numbers, SVG page, empty state, isolation)."""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server
from traceviewer import dashboard, tenancy
from traceviewer.models import Span
from traceviewer import rollup
from traceviewer.store import Store

NOW_S = int(time.time())
MS = 10**6


def trace(n, ms=100, user=None, model=None, tool=None, error=False, ago_s=600):
    """One root span (+ optional llm span and tool span) of n; returns the spans."""
    t0 = (NOW_S - ago_s) * 10**9 + n
    tid = n.to_bytes(16, "big")
    root = Span(trace_id=tid, span_id=(1).to_bytes(8, "big"), name=f"run{n}", start_ns=t0, end_ns=t0 + ms * MS, service_name="svc",
                error=error, attributes=json.dumps({"user.id": user} if user else {}))
    out = [root]
    if model:
        out.append(Span(trace_id=tid, span_id=(2).to_bytes(8, "big"), parent_span_id=root.span_id, name="chat", start_ns=t0, end_ns=t0 + MS, model=model,
                        tokens_in=1000, tokens_out=500, cost=0.25, service_name="svc", operation_name="chat", semantic_kind="llm"))
    if tool:
        out.append(Span(trace_id=tid, span_id=(3).to_bytes(8, "big"), parent_span_id=root.span_id, name=f"execute_tool {tool}", start_ns=t0, end_ns=t0 + MS,
                        service_name="svc", operation_name="execute_tool", semantic_kind="tool", error=error))
    return out


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture
def store(tmp_path):
    st = Store(tmp_path / "t.db")
    spans = []
    spans += trace(1, 40, "ann", "gpt-4o", "lookup")
    spans += trace(2, 400, "ann", "gpt-4o", "lookup", error=True)
    spans += trace(3, 4000, "bob", "gpt-4.1", "search", ago_s=3 * 3600)
    spans += trace(4, 90, None, None, None, ago_s=2 * 86400)
    st.upsert_spans(1, spans)
    yield st
    st.close()


def test_dashboard_numbers_24h(store):
    d = dashboard.build(store, 1, "24h")
    t = d["tiles"]
    assert (t["traces"], t["errors"]) == (3, 2)  # 2 error spans (root + tool) of one trace; the 2-day-old trace is outside the window
    assert t["tokens"] == 4500 and t["cost"] == pytest.approx(0.75)
    assert t["p50_ms"] == 500 and t["p95_ms"] == 5000  # upper edge of the histogram bucket
    assert {m["model"]: (m["tokens_in"], m["tokens_out"], m["cost"]) for m in d["models"]} == {"gpt-4o": (2000, 1000, 0.5), "gpt-4.1": (1000, 500, 0.25)}
    assert [(x["tool"], x["calls"], x["errors"]) for x in d["tools"]] == [("lookup", 2, 1), ("search", 1, 0)]
    assert [(u["user_id"], u["traces"]) for u in d["users"]] == [("ann", 2), ("bob", 1)]
    assert len(d["bars"]) == 24 and sum(b["n"] for b in d["bars"]) == 3
    assert d["lat"]["p50"] and d["lat"]["p95"]


def test_dashboard_7d_includes_older_trace_and_rejects_unknown_range(store):
    assert dashboard.build(store, 1, "7d")["tiles"]["traces"] == 4
    with pytest.raises(ValueError):
        dashboard.build(store, 1, "forever")


def test_tool_rollup_matches_rebuild_after_resends(store):
    store.upsert_spans(1, trace(1, 40, "ann", "lookup2", "lookup"))  # same ids re-sent, tool name unchanged
    store.upsert_spans(1, [Span(trace_id=(2).to_bytes(16, "big"), span_id=(3).to_bytes(8, "big"), name="execute_tool renamed",
                                start_ns=(NOW_S - 600) * 10**9, end_ns=(NOW_S - 599) * 10**9, operation_name="execute_tool", semantic_kind="tool")])
    before = store.tool_metrics(1, 0, 2**40)
    store.rebuild_rollups(1)
    assert store.tool_metrics(1, 0, 2**40) == before
    assert {x["tool"] for x in before} == {"lookup", "search", "renamed"}


def test_protocol_spans_are_not_tools():
    assert rollup.tool_contribution(Span(b"", b"", name="tools/call get_x", semantic_kind="tool")) is None
    assert rollup.tool_contribution(Span(b"", b"", name="tools/call get_x", operation_name="execute_tool", start_ns=0)) is not None


# -- HTTP ------------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    s = Server(tmp_path)
    s.user("alice@a.test", "acme")
    s.user("bob@b.test", "bravo")
    s.pa, s.pb = s.project("acme", "alpha"), s.project("bravo", "beta")
    s.project("acme", "empty")
    s.store.upsert_spans(s.pa, trace(1, 50, "ann", "gpt-4o", "lookup"))
    s.store.upsert_spans(s.pb, trace(2, 50, "zed", "secret-model", "secret-tool"))
    s.a = s.login("alice@a.test")
    s.ra = s.acc.create_token(s.pa, "read")[1]
    yield s
    s.app.state.ingest.stop()


def test_dashboard_page_renders_svg_tables_and_isolates(world):
    r = world.a.get("/o/acme/p/alpha/dashboard")
    assert r.status_code == 200
    html = r.text
    assert html.count("<svg") >= 3 and "gpt-4o" in html and "lookup" in html and "ann" in html
    assert "secret" not in html and "zed" not in html  # bravo's data never shows
    assert "7 days" in html and 'aria-current="page"' in html
    assert world.a.get("/o/acme/p/alpha/dashboard?range=30d").status_code == 200
    assert world.a.get("/o/acme/p/alpha/dashboard?range=bogus").status_code == 422
    assert world.a.get("/o/bravo/p/beta/dashboard").status_code == 404
    assert world.client().get("/o/acme/p/alpha/dashboard").status_code == 303  # anonymous: to login
    assert world.client().get(f"/o/acme/p/alpha/dashboard?token={world.ra}").status_code == 200  # read token views it
    assert world.client().get(f"/o/bravo/p/beta/dashboard?token={world.ra}").status_code == 404


def test_dashboard_empty_state(world):
    html = world.a.get("/o/acme/p/empty/dashboard").text
    assert "No traces in this period" in html and "<svg" in html
