"""configure() + instrument_*() + session(). Heavy imports stay lazy so `import openlogfire` is cheap."""

from __future__ import annotations

import contextlib
import logging
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

log = logging.getLogger("openlogfire")

DEFAULT_ENDPOINT = "http://localhost:4318"
_SESSION_KEY = "openlogfire.session_id"
_EXPORT_TIMEOUT_S = 3  # an unreachable viewer must not stall the app (or its exit flush)

_provider: Any = None
_send_content = True


def resolve_endpoint(endpoint: str | None = None) -> str:
    """arg > OPENLOGFIRE_ENDPOINT > OTEL_EXPORTER_OTLP_ENDPOINT > localhost; always ends in /v1/traces."""
    base = (endpoint or os.environ.get("OPENLOGFIRE_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
            or DEFAULT_ENDPOINT).rstrip("/")
    return base if base.endswith("/v1/traces") else base + "/v1/traces"


def resolve_service_name(service_name: str | None = None) -> str:
    if service_name or os.environ.get("OTEL_SERVICE_NAME"):
        return service_name or os.environ["OTEL_SERVICE_NAME"]
    script = Path(sys.argv[0]).stem if sys.argv and sys.argv[0] not in ("", "-c", "-m") else ""
    return script or "python"


class _LogOnce(logging.Filter):
    """Viewer down: the exporter would warn on every batch. Let the first through, drop the rest."""

    seen = False

    def filter(self, record: logging.LogRecord) -> bool:
        first, self.seen = not self.seen, True
        return first


def _session_processor() -> Any:
    from opentelemetry import baggage
    from opentelemetry.sdk.trace import SpanProcessor

    class SessionProcessor(SpanProcessor):
        def on_start(self, span: Any, parent_context: Any = None) -> None:
            sid = baggage.get_baggage(_SESSION_KEY, parent_context)
            if sid:
                span.set_attribute("gen_ai.conversation.id", str(sid))
                span.set_attribute("session.id", str(sid))

    return SessionProcessor()


def configure(endpoint: str | None = None, service_name: str | None = None, send_content: bool = True) -> None:
    """Send OTel traces to an openlogfire viewer. Idempotent (later calls are ignored); never raises."""
    global _provider, _send_content
    if _provider is not None:
        log.debug("openlogfire.configure() already called; ignoring")
        return
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as e:
        raise ImportError("openlogfire.configure() needs the OpenTelemetry SDK: pip install openlogfire") from e
    try:
        logging.getLogger("opentelemetry.exporter.otlp.proto.http.trace_exporter").addFilter(_LogOnce())
        provider = TracerProvider(resource=Resource.create({"service.name": resolve_service_name(service_name)}))
        provider.add_span_processor(_session_processor())
        provider.add_span_processor(BatchSpanProcessor(
            OTLPSpanExporter(endpoint=resolve_endpoint(endpoint), timeout=_EXPORT_TIMEOUT_S),
            export_timeout_millis=_EXPORT_TIMEOUT_S * 1000))
        trace.set_tracer_provider(provider)
        _provider, _send_content = provider, send_content
    except Exception:  # telemetry must never take the app down
        log.warning("openlogfire.configure() failed; tracing disabled", exc_info=True)


def _ensure_provider() -> Any:
    if _provider is None:
        configure()
    if _provider is None:
        from opentelemetry import trace
        return trace.get_tracer_provider()
    return _provider


def instrument_pydantic_ai() -> None:
    """Turn on pydantic-ai instrumentation for all agents (content per configure(send_content))."""
    try:
        from pydantic_ai import Agent
        from pydantic_ai.models.instrumented import InstrumentationSettings
    except ImportError as e:
        raise ImportError("openlogfire.instrument_pydantic_ai() needs pydantic-ai: pip install pydantic-ai") from e
    Agent.instrument_all(InstrumentationSettings(tracer_provider=_ensure_provider(), include_content=_send_content))


def _openinference(module: str, cls: str, extra: str) -> None:
    try:
        from importlib import import_module

        from openinference.instrumentation import TraceConfig
        instrumentor = getattr(import_module(module), cls)()
    except ImportError as e:
        raise ImportError(f"openlogfire.instrument_{extra}() needs OpenInference: pip install \"openlogfire[{extra}]\"") from e
    hide = not _send_content
    instrumentor.instrument(tracer_provider=_ensure_provider(),
                            config=TraceConfig(hide_inputs=hide, hide_outputs=hide))


def instrument_langchain() -> None:
    """LangChain/LangGraph via OpenInference (best rendering in the viewer, see README)."""
    _openinference("openinference.instrumentation.langchain", "LangChainInstrumentor", "langchain")


def instrument_openai() -> None:
    """OpenAI SDK via OpenInference."""
    _openinference("openinference.instrumentation.openai", "OpenAIInstrumentor", "openai")


@contextlib.contextmanager
def session(session_id: str) -> Iterator[None]:
    """Spans started inside carry gen_ai.conversation.id and session.id."""
    from opentelemetry import baggage, context

    token = context.attach(baggage.set_baggage(_SESSION_KEY, session_id))
    try:
        yield
    finally:
        context.detach(token)
