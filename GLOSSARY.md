# Glossary

## Trace

A tree of spans representing one end-to-end interaction with the agent. In this tool one trace corresponds to one agent run (a "turn"). The root of the tree. A trace carries text, timings and attributes only — **audio is never recorded in a trace**.

## Span

A single timed operation within a trace. Spans nest to form the tree and carry timing plus attributes. The span is the atomic stored fact; traces, turns, sessions and semantic kinds are derived from spans, never stored as separate records.

## Session

A group of related traces (turns), linked by a shared session identifier. Derived by grouping spans on that identifier.

## Turn

One user-to-agent exchange. In this tool a turn is synonymous with a trace (one agent run).

## Semantic kind

A classification of a span's role, derived at ingest: one of `agent`, `llm`, `tool`, `retriever`, `embedding`, `other`. Voice stages (`stt`, `tts`) are deferred for now.

## Content record

The heavy payload of a span — input/output messages and tool arguments/results — held separately from the span itself so span listings stay light. Audio is never a content record and never part of a trace.

## Trace root

The root span of a trace; it carries the trace's `input` and `output`, and an optional `expected_output` annotation used later by evals.

## Eval Run

An execution of an external eval framework over a dataset, whose results are linked back to the traces they scored.
