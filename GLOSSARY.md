# Glossary

## Trace

A tree of spans representing one end-to-end interaction with the agent. The root of the tree.

## Span

A single timed operation within a trace. Spans nest to form the tree and carry timing plus attributes.

## Session

A contiguous conversation with the agent, spanning multiple turns. Groups the traces of related turns together.

## Turn

One user-to-agent exchange within a session: the user's input, the agent's processing, and its response.

## Stage

A pipeline step within a turn (for example STT, LLM, TTS, or a tool call). A stage is represented by a span.

## Eval Run

An execution of `pydantic-evals` over a dataset, whose results are linked back to the traces they scored.
