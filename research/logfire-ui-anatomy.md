# Research: Logfire UI anatomy for a minimal clone (R4)

> Distilled from a research subagent. Ticket: #5.

## Logfire's screens

- **Live View** (primary): timeline histogram, status ("Connected"), visibility filters (level/service/scope/tags), the **trace list** (indented, expandable tree with scope pills), and a **details panel**.
- **Search**: SQL `WHERE` pane with autocomplete, reference clauses, natural-language→SQL, saved searches.
- **Span detail**: level icon, deep-link/close, exception warning, pinned ids (trace/span), detail tabs incl. exception traceback, arguments panel, full OTel attributes.
- **LLM panels**: token/cost badges (with `∑` = summed across descendants), messages (system/user/assistant/tool), tool calls (name/args/result), files, metadata (model/tokens/cost via `genai-prices` → `operation.cost`).
- **Explore / SQL workbench**, metrics explorer, dashboards/alerts.

Note: Logfire's Live View is primarily a **nested expandable list + histogram**, not a right-side Gantt; Jaeger/Tempo are the stronger waterfall references.

## Most debugging signal (LLM/agent)

1. Span tree with nesting + durations (where time went, what called what).
2. Exceptions (one-glance failure localization).
3. LLM messages + tool calls (I/O that explains behavior).
4. Model + token + cost metadata.
5. Full attribute bag (secondary).

## v1 must-have

**A — Trace list:** timestamp, root name, service/scope, duration, status/level, span count, token/cost badge; time-range + free-text + a few structured filters (service, error, exceptions-only). Row → detail.

**B — Trace detail:** combined nested tree + waterfall (rows indented by depth, duration bars on a shared time axis), expand/collapse, error spans flagged, in-trace search.

**C — Span detail panel:** pinned ids/parent/duration/status; exception block; attributes (JSON-aware); LLM block (messages, tool calls, model, tokens, cost).

These three screens — list → trace → span — are the irreducible core shared by Jaeger, Tempo, Langfuse, Phoenix.

## Deferred (post-v1)

Live tail/streaming ("Connected" + auto-scroll), SQL workbench + NL→SQL, saved searches/sharing, minimap/brush-zoom/critical-path, flamegraph/DAG/statistics/diff, agent graph, session/thread grouping, evals/scores/annotations, pricing dashboards, alerts, metrics explorer.

## Comparable OSS UIs

- **Jaeger UI**: canonical Gantt/waterfall + span-detail side panel; virtualized for 10k+ spans; GenAI tab.
- **Grafana Tempo**: minimap, timeline, span details, critical-path shading, quick filters (errors/p90).
- **Langfuse**: Tree/Timeline toggle, observations with input/output/metadata, LLM token/cost; flat fetch + client-side tree + virtualized Gantt.
- **Arize Phoenix**: Traces (expand span tree), Spans (flat cross-trace), Sessions (group by `session.id`); OpenInference span kinds.

## Reusable OSS components

- Jaeger `TraceTimelineViewer` / `VirtualizedTraceView` (mature reference; ADR to extract as `@jaegertracing/react-trace-view`).
- `jordienr/trace-viewer` (MIT, React 19 + shadcn; `SpanTreeRow`, `SpanBar`, `SpanDetail`, virtualization).
- `@molecule/app-trace-waterfall-react` (Apache-2.0, `layoutSpans` from flat list).
- Vercel Labs `@ui-sdk` Waterfall primitive (headless, accessible).
- OneUptime TraceWaterfall (Apache-2.0), PostHog `TraceWaterfallView.tsx`.

## Implications for our design

1. Build three screens, not a platform: list → trace detail (nested waterfall) → span detail.
2. Make span detail **LLM-first**: exceptions, prompt messages, tool calls, model/token/cost at top; raw attributes collapsible.
3. Use a real waterfall but start simple (virtualized indented tree + duration bars); defer minimap/critical-path/flamegraph/DAG.
4. Error/exception is a first-class row attribute, visible before any click.
5. Defer SQL and live-tail; ship filter form + manual refresh first.
6. Data layer: flat-fetch spans by trace, assemble tree client-side, lazily fetch large I/O blobs.
7. Model spans on OTel + GenAI semconv so one detail panel serves generic and LLM spans.

## Sources

- Logfire Live View: https://docs.pydantic.dev/logfire/guides/web-ui/live
- Logfire LLM panels: https://logfire.pydantic.dev/docs/guides/web-ui/llm-panels
- Logfire Explore: https://logfire.pydantic.dev/docs/guides/web-ui/explore
- Jaeger: https://www.jaegertracing.io/docs/latest/features
- Grafana trace view: https://grafana.com/docs/grafana/latest/visualizations/explore/trace-integration
- Langfuse trace view: https://langfuse.com/changelog/2025-03-19-new-trace-view
- Phoenix: https://arize.com/docs/phoenix/tracing/llm-traces
- jordienr/trace-viewer: https://github.com/jordienr/trace-viewer
