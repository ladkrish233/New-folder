"""UI pages at the HTTP seam against a temp store (ticket #20)."""

import json

import pytest
from fastapi.testclient import TestClient

from traceviewer.app import create_app
from traceviewer.config import Config
from traceviewer.models import Span
from traceviewer.store import Store


def tid(n):
    return n.to_bytes(16, "big")


def sid(n):
    return n.to_bytes(8, "big")


def span(t, s, parent=None, **kw):
    d = dict(name=f"span{s}", start_ns=t * 1000 + s, end_ns=t * 1000 + s + 10,
             service_name="svc-a", error=False)
    d.update(kw)
    return Span(trace_id=tid(t), span_id=sid(s), parent_span_id=sid(parent) if parent else None, **d)


CONTENT = json.dumps({
    "messages": [{"role": "system", "content": "be nice"}, {"role": "user", "content": "hello <b>"},
                 {"role": "assistant", "content": "hi there"}],
    "tool_calls": [{"name": "search", "args": {"q": "x"}, "result": "found it"}],
})
ATTRS = json.dumps({"exception.type": "ValueError", "exception.message": "boom",
                    "exception.stacktrace": "Traceback: line 1", "custom.key": "rawval"})


@pytest.fixture
def client(tmp_path):
    store = Store(tmp_path / "t.db")
    store.upsert_spans([
        span(1, 1, name="root1"),
        span(1, 2, parent=1, name="llm call", model="gpt-x", tokens_in=11, tokens_out=22,
             cost=0.5, content=CONTENT, semantic_kind="llm"),
        span(1, 3, parent=1, name="tool", error=True, attributes=ATTRS),
        span(1, 4, parent=2, name="nested"),
        span(2, 5, name="root2", service_name="svc-b"),
    ])
    yield TestClient(create_app(Config(db_path=str(tmp_path / "t.db")), store=store))
    store.close()


def test_live_page_has_toolbar_histogram_and_collapsed_roots(client):
    html = client.get("/").text
    for h in ('id="q"', 'id="range"', 'id="filter"', 'id="hist-svg"', 'id="collapse"', 'id="live"'):
        assert h in html
    assert "root1" in html and "root2" in html and '<option>svc-b</option>' in html
    assert html.count('data-parent=') == 3  # children are server-rendered but start hidden
    assert html.count('class="row hidden"') == 3 and html.count('class="row"') == 2
    assert 'data-errors="1"' in html and 'data-svcs="svc-a"' in html
    assert 'data-theme="dark"' in client.get("/?theme=dark").text and "data-theme" not in html


def test_span_page_llm_first(client):
    html = client.get(f"/traces/{tid(1).hex()}/spans/{sid(2).hex()}").text
    for s in ("system", "be nice", "assistant", "hi there", "search", "found it",
              "gpt-x", "11", "22", "0.5"):
        assert s in html
    assert "hello &lt;b&gt;" in html  # escaped
    assert "Pretty" in html and "Tool calls" in html and 'class="jt"' in html


def test_span_page_exception_and_raw_attrs(client):
    html = client.get(f"/traces/{tid(1).hex()}/spans/{sid(3).hex()}").text
    assert "ValueError" in html and "boom" in html and "Traceback: line 1" in html
    assert "custom.key" in html and "rawval" in html
    assert client.get(f"/traces/{tid(1).hex()}/spans/{sid(9).hex()}").status_code == 404


def test_static_served(client):
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/app.css").status_code == 200


def test_span_fragment_has_no_page_chrome(client):
    r = client.get(f"/traces/{tid(1).hex()}/spans/{sid(2).hex()}/fragment")
    assert r.status_code == 200
    assert "gpt-x" in r.text and "hi there" in r.text and "<html" not in r.text
    assert client.get(f"/traces/{tid(1).hex()}/spans/{sid(9).hex()}/fragment").status_code == 404


def test_trace_page_has_side_panel(client):
    html = client.get(f"/traces/{tid(1).hex()}").text
    assert 'id="panel"' in html and 'id="handle"' in html and 'role="separator"' in html
    assert f'data-fragment="/traces/{tid(1).hex()}/spans/{sid(2).hex()}/fragment"' in html


TRAJ = json.dumps({"system": "sys prompt", "input": "what is x?", "output": "x is 1"})
TOOLC = json.dumps({"tool_arguments": json.dumps({"q": "find"}), "tool_result": "ok"})


@pytest.fixture
def traj_client(tmp_path):
    store = Store(tmp_path / "t.db")
    store.upsert_spans([
        span(7, 1, name="agent run", semantic_kind="agent"),
        span(7, 2, parent=1, name="chat", semantic_kind="llm", model="m1", tokens_in=5,
             tokens_out=6, content=TRAJ),
        span(7, 3, parent=1, name="search tool", semantic_kind="tool", content=TOOLC, error=True),
        span(7, 4, parent=1, name="chat 2", semantic_kind="llm", tokens_in=7, tokens_out=8),
        span(7, 5, name="other agent", semantic_kind="agent"),
    ])
    yield TestClient(create_app(Config(db_path=str(tmp_path / "t.db")), store=store))
    store.close()


def test_trace_page_is_one_plain_span_tree(traj_client):
    html = traj_client.get(f"/traces/{tid(7).hex()}").text
    assert html.count('class="row"') == 5 and html.count('class="bar"') == 5  # trace page starts expanded
    assert "Turn 1" not in html and "turn-head" not in html
    for kind in ("agent", "llm", "tool"):
        assert f'class="k k-{kind}' in html
    assert '<span class="sub">m1</span>' in html  # model muted after the name
    assert "what is x?" not in html  # message content stays behind the side panel
    assert html.count('data-error="true"') == 1 and 'class="box err" data-n="3"' in html  # red +N: a child errored
    assert html.count('class="pill llm"') == 2 and "&sum; &#8599;12 &#8601;14" in html  # parent sums descendants
    assert f'data-fragment="/traces/{tid(7).hex()}/spans/{sid(3).hex()}/fragment"' in html
    assert f'data-parent="{sid(1).hex()}"' in html and 'aria-expanded="true"' in html


def test_span_detail_header_pills_tabs_and_facts(client):
    html = client.get(f"/traces/{tid(1).hex()}/spans/{sid(2).hex()}/fragment").text
    for s in ("<b>Span:</b> llm call", "service_name", "trace_id", "span_id", "otel_scope_name", "Span took", "Latency p95", "Operations",
              "Details", "Exception Traceback", "Raw Data", "Pretty", "JSON", 'class="facts"', "Attributes"):
        assert s in html
    assert 'class="card system"' in html and 'class="card user"' in html and 'class="card assistant"' in html
    assert "<details class=\"tool\"" in html and 'class="banner"' not in html
    assert 'data-act="close"' in html
    err = client.get(f"/traces/{tid(1).hex()}/spans/{sid(3).hex()}/fragment").text
    assert 'class="banner">exception' in err and "ValueError" in err and "Traceback: line 1" in err
    assert "4 items" in err  # attributes tree
    assert 'data-act="close"' not in client.get(f"/traces/{tid(1).hex()}/spans/{sid(3).hex()}").text


@pytest.fixture
def session_client(tmp_path):
    store = Store(tmp_path / "s.db")
    store.upsert_spans([
        span(1, 1, name="agent run", semantic_kind="agent", session_id="conv-1"),
        span(1, 2, parent=1, name="chat a", semantic_kind="llm", session_id="conv-1"),
        span(2, 3, name="agent run", semantic_kind="agent", session_id="conv-1"),
        span(2, 4, parent=3, name="chat b", semantic_kind="llm", session_id="conv-1"),
        span(3, 5, name="other", session_id="conv-2"),
    ])
    cfg = Config(db_path=str(tmp_path / "s.db"), embed_origins=("http://app.dev.localhost",))
    yield TestClient(create_app(cfg, store=store))
    store.close()


def test_session_embed_shows_every_turn_of_the_conversation_without_a_top_bar(session_client):
    r = session_client.get("/sessions/conv-1/embed")
    assert r.status_code == 200
    html = r.text
    assert "chat a" in html and "chat b" in html and "other" not in html
    assert html.count('class="grp"') == 2  # one block per trace
    assert 'class="top"' not in html
    assert f"/traces/{tid(1).hex()}/spans/{sid(2).hex()}/fragment" in html
    assert f"/traces/{tid(2).hex()}/spans/{sid(4).hex()}/fragment" in html


def test_session_embed_may_be_framed_only_by_the_configured_origins(session_client):
    r = session_client.get("/sessions/conv-1/embed")
    assert r.headers["content-security-policy"] == "frame-ancestors http://app.dev.localhost"
    assert "x-frame-options" not in r.headers


def test_session_embed_theme_param_pins_the_theme(session_client):
    assert 'data-theme="dark"' in session_client.get("/sessions/conv-1/embed?theme=dark").text
    assert "data-theme" not in session_client.get("/sessions/conv-1/embed?theme=x").text


def test_session_embed_of_a_conversation_without_traces_waits_for_them(session_client):
    r = session_client.get("/sessions/nope/embed")
    assert r.status_code == 200 and "No trace yet" in r.text


def _s(name, **kw):
    return Span(trace_id=tid(9), span_id=sid(kw.pop("i", 1)), name=name, start_ns=0, end_ns=kw.pop("end", 5), **kw)


@pytest.mark.parametrize("name,kw,leaf,noise", [
    ("MCP send server/discover", {}, True, True),
    ("tools/list", {"semantic_kind": "tool"}, True, True),
    ("notifications/initialized", {}, True, True),
    ("POST", {}, True, True),
    ("POST", {"semantic_kind": "llm"}, True, False),
    ("POST", {}, False, False),
    ("invoke_agent Test", {"semantic_kind": "agent"}, False, False),
    ("MCP send tools/list", {"error": True}, True, False),
    ("tools/list", {"attributes": '{"gen_ai.tool.name":"x"}'}, True, False),
    ("plumbing", {"end": 0}, True, True),
    ("plumbing", {"end": 0, "attributes": '{"a":1}'}, True, False),
    ("compact_messages", {}, True, False),
])
def test_is_noise(name, kw, leaf, noise):
    from traceviewer.ui import is_noise
    assert is_noise(_s(name, **kw), leaf) is noise


def test_noise_spans_are_plain_children_in_the_collapsed_trace(tmp_path):
    store = Store(tmp_path / "n.db")
    store.upsert_spans([
        span(1, 1, name="invoke_agent", semantic_kind="agent", session_id="c"),
        span(1, 2, parent=1, name="MCP send tools/list", session_id="c"),
        span(1, 3, parent=2, name="chat x", semantic_kind="llm", session_id="c"),
    ])
    c = TestClient(create_app(Config(db_path=str(tmp_path / "n.db")), store=store))
    html = c.get("/sessions/c/embed").text
    assert "hidden span" not in html and html.count('data-noise="true"') == 1
    assert 'class="box" data-n="2"' in html  # root counts every descendant
    assert f'data-parent="{sid(2).hex()}"' in html and 'id="f-noise"' in html  # nested under the noise span
    store.close()


AGENT_ATTRS = json.dumps({"gen_ai.operation.name": "invoke_agent", "logfire.msg": "agent run",
                          "gen_ai.aggregated_usage.input_tokens": 120, "gen_ai.aggregated_usage.output_tokens": 9})
AGENT_CONTENT = json.dumps({
    "all_messages": json.dumps([
        {"role": "user", "parts": [{"type": "text", "content": "refund policy?"}]},
        {"role": "assistant", "parts": [{"type": "thinking", "content": ""},
         {"type": "tool_call", "id": "c1", "name": "search_knowledge", "arguments": '{"query": "refund"}'}]},
        {"role": "user", "parts": [{"type": "tool_call_response", "id": "c1", "name": "search_knowledge", "result": "30 days"}]},
        {"role": "assistant", "parts": [{"type": "text", "content": "Thirty days."}]}]),
    "system": '[{"type":"text","content":"be kind"}]', "output": "Thirty days."})


@pytest.fixture
def agent_client(tmp_path):
    store = Store(tmp_path / "a.db")
    store.upsert_spans([
        span(9, 1, name="invoke_agent agent", semantic_kind="agent", operation_name="invoke_agent",
             attributes=AGENT_ATTRS, content=AGENT_CONTENT, service_name="demo-agent", scope_name="pydantic-ai"),
        span(9, 2, parent=1, name="chat m", semantic_kind="llm", model="m1", tokens_in=100, tokens_out=9, cost=0.01,
             service_name="demo-agent"),
        span(9, 3, parent=1, name="boom", error=True, service_name="demo-agent")])
    yield TestClient(create_app(Config(db_path=str(tmp_path / "a.db")), store=store))
    store.close()


def test_agent_span_tabs_cards_metrics_raw_and_service_card(agent_client):
    base = f"/traces/{tid(9).hex()}/spans/{sid(1).hex()}"
    html = agent_client.get(base + "/fragment").text
    for t in ("Agent Run", "Metrics", "Raw Data", "Details"):
        assert t in html
    assert "Exception Traceback" not in html
    assert html.index("System") < html.index("refund policy?") < html.index("Thinking") < html.index("search_knowledge") < html.index("30 days") < html.index("Thirty days.")
    assert "Input tokens" in html and "$0.010000" in html and "Search keys and values" in html
    assert "Latest error" in html and "4 items" in html and 'data-view="py"' in html
    # invariant: pages without the fragment never carry span content
    assert "refund policy?" not in agent_client.get("/").text
    assert "refund policy?" not in agent_client.get(f"/traces/{tid(9).hex()}").text
