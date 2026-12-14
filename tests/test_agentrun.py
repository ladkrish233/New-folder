"""Agent-run view logic: all_messages -> cards, service stats, usage."""

import json

from traceviewer.agentrun import conversation, service_stats, usage
from traceviewer.models import Span

MSGS = [
    {"role": "user", "parts": [{"type": "text", "content": "find refund policy"}]},
    {"role": "assistant", "finish_reason": "tool_call", "parts": [
        {"type": "thinking", "content": ""},
        {"type": "tool_call", "id": "c1", "name": "search_knowledge", "arguments": '{"query": "refund"}'}]},
    {"role": "user", "parts": [{"type": "tool_call_response", "id": "c1", "name": "search_knowledge",
                                 "result": "30 days"}]},
    {"role": "assistant", "finish_reason": "stop", "parts": [{"type": "text", "content": "30 days."}]},
]


def test_cards_in_order_with_tool_result_paired():
    cards = conversation(json.dumps(MSGS), system='[{"type":"text","content":"be kind"}]', final="30 days.")
    assert [c["kind"] for c in cards] == ["system", "user", "thinking", "tool", "assistant"]
    assert cards[0]["text"] == "be kind"
    assert cards[2]["text"] == ""
    assert cards[3]["name"] == "search_knowledge" and cards[3]["args"] == {"query": "refund"}
    assert cards[3]["result"] == "30 days"
    assert cards[4]["text"] == "30 days."


def test_final_result_appended_when_missing_and_bad_input_is_empty():
    cards = conversation(MSGS[:1], final="done")
    assert [c["kind"] for c in cards] == ["user", "assistant"]
    assert conversation("not json") == [] and conversation(None) == []


def _s(n, name, dur, err=False, svc="a"):
    return Span(trace_id=b"t", span_id=bytes([n]), name=name, start_ns=0, end_ns=dur, error=err, service_name=svc)


def test_service_stats_counts_errors_percentiles_and_operations():
    spans = [_s(i, "op", d * 1_000_000) for i, d in enumerate(range(1, 101))] + [_s(200, "bad", 5, err=True)]
    st = service_stats(spans)
    assert st["requests"] == 101 and st["errors"] == 1
    assert round(st["error_rate"], 4) == round(1 / 101, 4)
    assert st["p50_ns"] == 50_000_000 and st["p95_ns"] == 95_000_000
    ops = {o["name"]: o for o in st["ops"]}
    assert ops["op"]["count"] == 100 and ops["bad"]["error_pct"] == 100
    assert ops["bad"]["latest_error"] == bytes([200]).hex() and ops["op"]["example"]


def test_usage_prefers_aggregated_on_agent_and_sums_cost_per_model():
    agent = Span(trace_id=b"t", span_id=b"a", semantic_kind="agent", tokens_in=1)
    kids = [Span(trace_id=b"t", span_id=b"c", semantic_kind="llm", model="m1", tokens_in=10, tokens_out=2, cost=0.5),
            Span(trace_id=b"t", span_id=b"d", semantic_kind="llm", model="m1", tokens_in=5, tokens_out=1,
                 attributes='{"operation.cost": 0.25}')]
    u = usage(agent, {"gen_ai.aggregated_usage.input_tokens": "32", "gen_ai.aggregated_usage.output_tokens": 7,
                      "gen_ai.aggregated_usage.cache_read.input_tokens": 20,
                      "gen_ai.aggregated_usage.details.reasoning_tokens": 3}, kids)
    assert (u["input"], u["output"], u["cache_read"], u["thinking"]) == (32, 7, 20, 3)
    assert u["cost"] == 0.75
    assert u["models"] == [{"model": "m1", "calls": 2, "input": 15, "output": 3, "cost": 0.75}]
