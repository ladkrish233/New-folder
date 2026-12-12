# OTLP demo — observed span shapes (task #6)

Throwaway artifact for the wayfinder map. A local OTLP/HTTP receiver plus a Pydantic AI agent
(`TestModel`, no API key) instrumented against a plain OpenTelemetry `TracerProvider` (no Logfire
package), wrapped in manual voice `stt`/`tts` stage spans.

## Run

```bash
python -m venv .venv
.venv/Scripts/pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-http opentelemetry-proto pydantic-ai-slim
# terminal 1
.venv/Scripts/python receiver.py
# terminal 2
.venv/Scripts/python demo.py
```

`received.json` is the raw decoded `ExportTraceServiceRequest` batches.

## Observed trace tree (7 spans, one trace)

```
turn.handle                         (INTERNAL, our manual root; gen_ai.conversation.id=conv-demo-1)
├── stt.transcribe                  (INTERNAL, our manual stage)
├── invoke_agent agent              (INTERNAL; gen_ai.operation.name=invoke_agent)
│   ├── chat test                   (CLIENT kind=3)
│   ├── execute_tool get_weather    (INTERNAL)
│   └── chat test                   (CLIENT kind=3)
└── tts.synthesize                  (INTERNAL, our manual stage)
```

## Key facts

- Pydantic AI **nests under the active OTel context**: its `invoke_agent` span became a child of our
  manual `turn.handle` span — so voice stage spans can wrap a real agent run.
- Span naming: `invoke_agent {agent}`, `chat {model}`, `execute_tool {tool}`.
- `kind`: `chat` is CLIENT (3); `invoke_agent` / `execute_tool` / manual spans are INTERNAL (1).
- Agent-run span carries `gen_ai.aggregated_usage.input_tokens` / `.output_tokens` (NOT
  `gen_ai.usage.*`), while `chat` spans carry standard `gen_ai.usage.*` → do not sum both.
- Agent-run span also carries `gen_ai.agent.name`, `gen_ai.agent.call.id`, `gen_ai.conversation.id`,
  `gen_ai.operation.name`, `final_result`, and `logfire.*` extras.
- `chat` carries `gen_ai.input.messages` / `gen_ai.output.messages` / `gen_ai.tool.definitions`,
  `gen_ai.provider.name` (+ legacy `gen_ai.system`), `gen_ai.request.model` / `.response.model`,
  `gen_ai.usage.*`.
- `execute_tool` carries `gen_ai.tool.name`, `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result`,
  `gen_ai.tool.call.id`.
- Tool loop = `chat` → `execute_tool` → `chat` (two chat spans per tool call).
- Pydantic AI generates its **own** `gen_ai.conversation.id` on the agent-run span, distinct from any
  conversation id we set on the enclosing manual turn span → session grouping needs a policy for
  which id wins.
- Without the full `logfire` package, `Agent.instrument_all()` still emitted to the global OTel
  provider; `logfire.*` attributes are added by the `logfire-api` shim but spans still export over OTLP.

## Implications fed into D1 / D2

- Span tree must be rebuilt from `trace_id` + `parent_span_id`; manual voice stages coexist with
  framework spans.
- Canonical attribute set should read `gen_ai.*`; treat `logfire.*`, `pydantic_ai.*` as extras.
- Session grouping: pick `gen_ai.conversation.id` but beware duplicates generated per run; needs an
  explicit precedence rule (D2).
- Token accounting must special-case `gen_ai.aggregated_usage.*` to avoid double counting (D1/D3).
