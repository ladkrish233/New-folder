import json

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from traceviewer.ingest import Ingestor
from traceviewer.store import Store

TID = bytes(range(1, 17))
ROOT, CHAT1, TOOL, CHAT2 = (bytes([i]) * 8 for i in (1, 2, 3, 4))


def _set(sp, attrs):
    for k, v in attrs.items():
        a = sp.attributes.add()
        a.key = k
        if isinstance(v, int):
            a.value.int_value = v
        else:
            a.value.string_value = v


def _req(*spans):
    """spans: (span_id, parent_id, name, start, attrs)"""
    req = ExportTraceServiceRequest()
    ss = req.resource_spans.add().scope_spans.add()
    for sid, parent, name, start, attrs in spans:
        sp = ss.spans.add()
        sp.trace_id, sp.span_id, sp.parent_span_id = TID, sid, parent
        sp.name, sp.start_time_unix_nano, sp.end_time_unix_nano = name, start, start + 10
        _set(sp, attrs)
    return req


MSGS = json.dumps([{"role": "user", "parts": [{"type": "text", "content": "hi"}]}])
S_ROOT = (ROOT, b"", "invoke_agent bot", 1, {
    "gen_ai.operation.name": "invoke_agent", "gen_ai.conversation.id": "outer",
    "gen_ai.aggregated_usage.input_tokens": 300, "gen_ai.aggregated_usage.output_tokens": 50,
    "gen_ai.input.messages": MSGS, "final_result": "bye"})
S_CHAT1 = (CHAT1, ROOT, "chat gpt-4o-mini", 2, {
    "gen_ai.operation.name": "chat", "gen_ai.request.model": "gpt-4o-mini",
    "gen_ai.conversation.id": "framework-minted",
    "gen_ai.usage.input_tokens": 100, "gen_ai.usage.output_tokens": 20,
    "gen_ai.input.messages": MSGS})
S_TOOL = (TOOL, ROOT, "execute_tool lookup", 3, {
    "gen_ai.operation.name": "execute_tool", "gen_ai.tool.call.arguments": '{"q":1}',
    "gen_ai.tool.call.result": "42", "audio.blob": "AAAA"})
S_CHAT2 = (CHAT2, ROOT, "chat gpt-4o-mini", 4, {
    "gen_ai.operation.name": "chat", "gen_ai.request.model": "gpt-4o-mini",
    "gen_ai.usage.input_tokens": 200, "gen_ai.usage.output_tokens": 30})


def _ingest(tmp_path, *reqs):
    db = str(tmp_path / "t.db")
    ing = Ingestor(db, 10)
    for r in reqs:
        ing.submit(r, 1)
    ing.flush()
    ing.stop()
    return Store(db)


def test_kinds_promoted_fields_tokens_and_content(tmp_path):
    st = _ingest(tmp_path, _req(S_ROOT, S_CHAT1, S_TOOL, S_CHAT2))
    by = {s.span_id: s for s in st.get_trace(1, TID)}
    assert [by[i].semantic_kind for i in (ROOT, CHAT1, TOOL, CHAT2)] == ["agent", "llm", "tool", "llm"]
    assert by[CHAT1].model == "gpt-4o-mini" and by[CHAT1].operation_name == "chat"
    assert (by[CHAT1].tokens_in, by[CHAT1].tokens_out) == (100, 20)
    assert by[CHAT1].cost is not None
    # aggregated usage is never promoted, so trace totals do not double count
    assert by[ROOT].tokens_in is None
    assert "gen_ai.aggregated_usage.input_tokens" in by[ROOT].attributes
    assert "gen_ai.input.messages" not in by[CHAT1].attributes
    content = json.loads(st.get_span_content(1, TID, TOOL))
    assert json.loads(content["tool_arguments"]) == {"q": 1} and content["tool_result"] == "42"
    assert "audio.blob" not in by[TOOL].attributes and "audio" not in st.get_span_content(1, TID, TOOL)
    root = json.loads(st.get_span_content(1, TID, ROOT))
    assert root["output"] == "bye" and "hi" in root["input"]
    (t,) = st.list_traces(1)
    assert (t.tokens_in, t.tokens_out) == (300, 50)


def test_session_outer_conversation_id_wins_for_whole_trace(tmp_path):
    st = _ingest(tmp_path, _req(S_ROOT, S_CHAT1, S_TOOL, S_CHAT2))
    assert {s.session_id for s in st.get_trace(1, TID)} == {"outer"}


def test_session_falls_back_to_session_id_and_none(tmp_path):
    a = (ROOT, b"", "agent run", 1, {"session.id": "s1"})
    st = _ingest(tmp_path, _req(a, S_CHAT2))
    assert {s.session_id for s in st.get_trace(1, TID)} == {"s1"}


def test_session_none_when_absent(tmp_path):
    st = _ingest(tmp_path, _req(S_TOOL))
    assert st.get_trace(1, TID)[0].session_id is None

def test_kind_precedence_vendor_then_name(tmp_path):
    st = _ingest(tmp_path, _req(
        (ROOT, b"", "x", 1, {"openinference.span.kind": "RETRIEVER"}),
        (CHAT1, ROOT, "x", 2, {"traceloop.span.kind": "tool"}),
        (TOOL, ROOT, "vector embedding call", 3, {}),
        (CHAT2, ROOT, "whatever", 4, {"gen_ai.operation.name": "embeddings",
                                       "openinference.span.kind": "LLM"})))
    by = {s.span_id: s.semantic_kind for s in st.get_trace(1, TID)}
    assert by == {ROOT: "retriever", CHAT1: "tool", TOOL: "embedding", CHAT2: "embedding"}


def test_session_resolved_across_requests(tmp_path):
    st = _ingest(tmp_path, _req(S_CHAT2), _req(S_ROOT))  # child first, root later
    assert {s.session_id for s in st.get_trace(1, TID)} == {"outer"}


def test_pydantic_ai_all_messages_moves_to_content(tmp_path):
    root = (ROOT, b"", "invoke_agent bot", 1, {"gen_ai.operation.name": "invoke_agent", "pydantic_ai.all_messages": MSGS})
    st = _ingest(tmp_path, _req(root))
    assert "all_messages" not in st.get_trace(1, TID)[0].attributes
    assert json.loads(json.loads(st.get_span_content(1, TID, ROOT))["all_messages"]) == json.loads(MSGS)
