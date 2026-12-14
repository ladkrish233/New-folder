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


def test_list_page_rows_and_filters(client):
    html = client.get("/").text
    assert "root1" in html and "root2" in html
    only_b = client.get("/", params={"service": "svc-b"}).text
    assert "root2" in only_b and "root1" not in only_b
    errs = client.get("/", params={"error_only": "on"}).text
    assert "root1" in errs and "root2" not in errs
    assert "root2" in client.get("/", params={"q": "root2"}).text
    assert "root1" not in client.get("/", params={"q": "root2"}).text


def test_trace_page_tree_errors_waterfall(client):
    html = client.get(f"/traces/{tid(1).hex()}").text
    for n in ("root1", "llm call", "tool", "nested"):
        assert n in html
    assert html.count('data-error="true"') == 1
    assert html.count('class="bar"') == 4
    assert f'data-parent="{sid(2).hex()}"' in html  # nested under llm call
    assert f"/traces/{tid(1).hex()}/spans/{sid(2).hex()}" in html
    assert client.get(f"/traces/{tid(9).hex()}").status_code == 404


def test_span_page_llm_first(client):
    html = client.get(f"/traces/{tid(1).hex()}/spans/{sid(2).hex()}").text
    for s in ("system", "be nice", "assistant", "hi there", "search", "found it",
              "gpt-x", "11", "22", "0.5"):
        assert s in html
    assert "hello &lt;b&gt;" in html  # escaped
    assert "<details" in html and "<details open" not in html.split("Raw attributes")[1][:50]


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
