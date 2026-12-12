# Research: Generic eval-adapter surface across eval frameworks (R3)

> Distilled from a research subagent. Ticket: #4. Neutral model; pydantic-evals is one example codec, not the target.

## Universal four-concept model

Across pydantic-evals, promptfoo, DeepEval, Ragas, and custom harnesses:

1. **Dataset** — named collection of cases.
2. **Case** = input + optional expected output + optional metadata (+ optional per-case evaluators).
3. **Scorer/Evaluator** — `(input, output, expected, metadata, telemetry) → typed results`: assertions (bool), scores (number), labels (string), each with optional reason/source/version.
4. **Run/Report** — executing a task over cases → per-case results, failures, aggregates, and a link (trace/span ids) back to the execution.

The tracer only needs to speak this neutral model; each framework is a **codec** in and out.

## Neutral types (pseudo-code)

```python
Scalar = bool | int | float | str

class EvalCase:
    id: str; name: str | None
    input: JSON; expected_output: JSON | None; metadata: JSON | None
    evaluator_refs: list[str]
    trace_id: str | None; span_id: str | None

class EvaluatorRef:
    id: str; framework: str; display_name: str
    kind: Literal["assertion","score","label","mixed"]; config: JSON

class DatasetRef:
    id: str; name: str; source: Literal["native","imported"]
    framework: str | None
    cases: list[EvalCase]; evaluators: list[EvaluatorRef]
    report_evaluators: list[EvaluatorRef]; metadata: JSON | None

class EvalResult:
    name: str; kind: Literal["assertion","score","label"]
    value: Scalar; reason: str | None
    source_evaluator_id: str; evaluator_version: str | None

class CaseResult:
    case_id: str; name: str | None
    input: JSON; output: JSON; expected_output: JSON | None; metadata: JSON | None
    assertions: dict[str, EvalResult]; scores: dict[str, EvalResult]; labels: dict[str, EvalResult]
    metrics: dict[str, float|int]; attributes: dict[str, JSON]
    task_duration: float; total_duration: float
    evaluator_failures: list[EvalFailure]
    trace_id: str | None; span_id: str | None

class EvalReport:
    id: str; dataset_id: str; name: str; framework: str
    started_at: datetime; finished_at: datetime
    experiment_metadata: JSON | None
    cases: list[CaseResult]; failures: list[EvalFailure]; analyses: list[JSON]
    trace_id: str | None; span_id: str | None
```

## Adapter (codec) interface

```python
class EvalAdapter(Protocol):
    framework: str
    def load_dataset(self, raw: JSON) -> DatasetRef: ...
    def dump_dataset(self, ds: DatasetRef) -> JSON: ...
    def load_evaluator(self, raw: JSON) -> EvaluatorRef: ...
    def dump_evaluator(self, ev: EvaluatorRef) -> JSON: ...
    def normalize_report(self, native_report: Any) -> EvalReport: ...
    def to_native_report(self, report: EvalReport) -> Any: ...
    async def run(self, ds: DatasetRef, task: Callable[[JSON], JSON]) -> EvalReport: ...  # optional
    def cases_from_traces(self, traces: list[TraceRef]) -> DatasetRef: ...
```

A registry keyed by `framework` lets adapters be added later without touching storage.

## Trace ↔ eval linkage

- **Trace → case:** project the root span into `Case(inputs=root.input, expected_output=annotated, metadata={trace_id, attrs})`. Trace-seeded cases have no expected output until annotated.
- **Report → trace:** each `CaseResult`/failure carries `trace_id`/`span_id`; store `(run_id, dataset_id, case_id, trace_id, span_id, results[])`. This is the join key — do not invent a parallel scheme.

## Minimum hooks to expose now

1. Stable W3C-shaped `trace_id` (32-hex) + `span_id` (16-hex) + `parent_span_id`.
2. Root-span JSON `input` / `output` / `expected_output` contract.
3. Idempotent `dataset_id` / `case_id` / `run_id`.
4. Arbitrary JSON `metadata`/`attributes` store on spans (evaluators read these).
5. An eval attachment point: `(run_id, dataset_id, case_id, trace_id, span_id, results[])` — span attrs/events or a side table.
6. A neutral JSON report envelope with per-case `{assertions, scores, labels, metrics, trace_id, span_id}`.
7. A codec registry keyed by `framework`.

## Implications for our design

- Adopt the neutral four-concept model now; every framework is a codec, never a new subsystem.
- Model results as three maps `{name → {value, reason, source, version}}`.
- Make `trace_id`/`span_id` first-class on cases and reports from day one.
- Keep the span model OTel-compatible so "evaluate how it ran" works.
- Export-to-case is a projection (store ids in metadata), not a copy.
- Defer only extra adapters and the optional run bridge; nothing structural.

## Sources

- pydantic-evals data model: https://pydantic.dev/docs/ai/evals/
- pydantic-evals dataset API: https://pydantic.dev/docs/ai/api/pydantic_evals/dataset/
- pydantic-evals reporting API: https://pydantic.dev/docs/ai/api/pydantic_evals/reporting/
- pydantic-evals evaluators: https://pydantic.dev/docs/ai/api/pydantic_evals/evaluators/
