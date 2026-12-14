"""LangChain/LangGraph routes (OpenInference, Traceloop, LangSmith). Attribute fixtures are real spans
captured from a fake-model langgraph agent (tests/langchain_fixtures.json)."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from traceviewer.app import create_app
from traceviewer.config import Config
from traceviewer.models import Span
from traceviewer.normalizer import normalize_span, resolve_sessions
from traceviewer.store import Store

FX = json.loads((Path(__file__).parent / "langchain_fixtures.json").read_text())


def norm(key, n=1, **kw):
    sp = Span(trace_id=bytes([n]) * 16, span_id=bytes([n]) * 8, name=FX[key]["name"], start_ns=n, end_ns=n + 5,
              error=FX[key]["error"], attributes=json.dumps(FX[key]["attributes"]), **kw)
    sp = normalize_span(sp, None)
    return sp, json.loads(sp.attributes), json.loads(sp.content or "{}")


def parts(msgs, typ):
    return [p for m in json.loads(msgs) for p in m["parts"] if p["type"] == typ]


@pytest.mark.parametrize("key", ["openinference/M#2", "langsmith/M#2", "traceloop/M.chat#2"])
def test_llm_tokens(key):
    sp, _, _ = norm(key)
    assert (sp.semantic_kind, sp.tokens_in, sp.tokens_out) == ("llm", 60, 12)


@pytest.mark.parametrize("key", ["openinference/M#2", "langsmith/M#2"])
def test_llm_messages_in_content_not_attributes(key):
    _, attrs, c = norm(key)
    texts = [p["content"] for p in parts(c["input"], "text")]
    assert "What's on my plate?" in texts
    assert {p["name"] for p in parts(c["input"], "tool_call")} == {"list_reminders", "list_checkins"}
    assert {p["id"] for p in parts(c["input"], "tool_call_response")} == {"call_1", "call_2"}
    assert "You have 2 reminders" in parts(c["output"], "text")[0]["content"]
    assert not [k for k in attrs if k.startswith(("llm.input_messages", "llm.output_messages", "input.value",
                                                   "output.value", "gen_ai.prompt", "gen_ai.completion"))]


def test_openinference_llm_tool_calls_in_output():
    _, _, c = norm("openinference/M#1")
    call = parts(c["output"], "tool_call")[0]
    assert (call["id"], call["name"], call["arguments"]) == ("call_1", "list_reminders", '{"user": "ana"}')


@pytest.mark.parametrize("key", ["openinference/LangGraph", "langsmith/LangGraph", "traceloop/LangGraph.workflow"])
def test_root_becomes_agent_with_full_conversation(key):
    sp, _, c = norm(key)
    assert sp.semantic_kind == "agent"
    assert {p["name"] for p in parts(c["all_messages"], "tool_call")} == {"list_reminders", "list_checkins"}
    assert {p["id"] for p in parts(c["all_messages"], "tool_call_response")} == {"call_1", "call_2"}
    assert c["output"] == "You have 2 reminders; check-ins are unavailable."


@pytest.mark.parametrize("key", ["openinference/model", "openinference/tools", "langsmith/tools"])
def test_node_spans_are_not_agent_runs(key):
    sp, _, c = norm(key)
    assert sp.semantic_kind == "other" and "all_messages" not in c


@pytest.mark.parametrize("key,args", [
    ("langsmith/list_reminders", {"user": "ana"}),
    ("traceloop/execute_tool list_reminders", {"user": "ana"}),
    ("openinference/list_reminders", None),  # input.value is the bare string "ana": no arg names to show
])
def test_tool_args_and_result(key, args):
    sp, attrs, c = norm(key)
    assert sp.semantic_kind == "tool"
    assert (json.loads(c["tool_arguments"]) if "tool_arguments" in c else None) == args
    assert c["tool_result"] == "1. call mum; 2. pay rent"
    assert not [k for k in attrs if k.startswith(("input.value", "output.value", "traceloop.entity.input",
                                                   "traceloop.entity.output", "gen_ai.task.input", "gen_ai.task.output", "gen_ai.prompt"))]


def test_traceloop_tool_error_result():
    _, _, c = norm("traceloop/execute_tool list_checkins")
    assert c["tool_result"] == "checkins backend down"


@pytest.mark.parametrize("key,sid", [("openinference/LangGraph", "lc-sess-openinference"),
                                     ("langsmith/LangGraph", "lc-sess-langsmith"),
                                     ("traceloop/LangGraph.workflow", "lc-sess-traceloop")])
def test_session_id(key, sid):
    sp, _, _ = norm(key)
    resolve_sessions([sp])
    assert sp.session_id == sid


def test_tool_panel_pairs_args_from_conversation(tmp_path):
    """OpenInference tool span has no usable input: the UI pairs the call from the root conversation."""
    store = Store(tmp_path / "t.db")
    spans = [norm("openinference/LangGraph", 1)[0], norm("openinference/list_reminders", 2)[0]]
    for s in spans:
        s.trace_id = b"\x09" * 16
    spans[1].parent_span_id = spans[0].span_id
    store.upsert_spans(1, spans)
    client = TestClient(create_app(Config(db_path=str(tmp_path / "t.db")), store=store))
    html = client.get(f"/traces/{spans[1].trace_id.hex()}/spans/{spans[1].span_id.hex()}").text
    assert "ana" in html and "call mum" in html
    page = client.get(f"/traces/{spans[0].trace_id.hex()}/spans/{spans[0].span_id.hex()}").text
    assert "list_checkins" in page and "Agent run" in page


def test_agent_metrics_sum_llm_children(tmp_path):
    from traceviewer.agentrun import usage
    root, _, _ = norm("openinference/LangGraph", 1)
    llms = [norm("openinference/M#1", 2)[0], norm("openinference/M#2", 3)[0]]
    u = usage(root, {}, llms)
    assert (u["input"], u["output"]) == (90, 22)
