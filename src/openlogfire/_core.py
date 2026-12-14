"""configure() + instrument_*() + session(). Heavy imports stay lazy so `import openlogfire` is cheap."""

from __future__ import annotations

import contextlib
import logging
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

log = logging.getLogger("openlogfire")

DEFAULT_ENDPOINT = "http://localhost:4318"  # port overridable with OPENLOGFIRE_INGEST_PORT
_SESSION_KEY = "openlogfire.session_id"
_EXPORT_TIMEOUT_S = 3  # an unreachable viewer must not stall the app (or its exit flush)

_provider: Any = None
_send_content = True


def resolve_endpoint(endpoint: str | None = None) -> str:
    """arg > OPENLOGFIRE_ENDPOINT > OTEL_EXPORTER_OTLP_ENDPOINT > localhost; always ends in /v1/traces."""
    default = f"http://localhost:{os.environ.get('OPENLOGFIRE_INGEST_PORT') or 4318}"
    base = (endpoint or os.environ.get("OPENLOGFIRE_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
            or default).rstrip("/")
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


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _exporter(endpoint: str) -> Any:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    return OTLPSpanExporter(endpoint=endpoint, timeout=_EXPORT_TIMEOUT_S)


def _say(line: str, stream: Any = None) -> None:
    try:
        print(line, file=stream or sys.stderr, flush=True)
    except Exception:  # a closed/odd stderr must not matter
        pass


def _link_processor(ui_url: str, stream: Any = None) -> Any:
    """Prints `openlogfire trace URL: <ui>/traces/<id>` once per trace, when its root span ends."""
    from opentelemetry.sdk.trace import SpanProcessor

    seen: set[int] = set()

    class LinkProcessor(SpanProcessor):
        def on_end(self, span: Any) -> None:
            try:
                tid = span.context.trace_id
                if span.parent is None and tid not in seen:
                    seen.add(tid)
                    _say(f"openlogfire trace URL: {ui_url}/traces/{tid:032x}", stream)
            except Exception:
                pass

    return LinkProcessor()


def configure(endpoint: str | None = None, service_name: str | None = None, send_content: bool = True,
              local_viewer: bool = True, ui_url: str | None = None, quiet: bool = False,
              trace_links: bool = False, tracer_provider: Any = None) -> None:
    """Send OTel traces to an openlogfire viewer. Idempotent (later calls are ignored); never raises.

    For a loopback endpoint it starts (or reuses) a local background viewer and prints its URL on stderr.
    Provider: `tracer_provider` if given, else an existing SDK global provider (we attach, never replace it),
    else our own (set as global). A non-SDK global is left alone and our own provider is used explicitly.
    """
    global _provider, _send_content
    if _provider is not None:
        log.debug("openlogfire.configure() already called; ignoring")
        return
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as e:
        raise ImportError("openlogfire.configure() needs the OpenTelemetry SDK: pip install openlogfire") from e
    try:
        from openlogfire import _viewer

        quiet = quiet or _flag("OPENLOGFIRE_QUIET")
        target = resolve_endpoint(endpoint)
        ui = ui_url or os.environ.get("OPENLOGFIRE_UI_URL")
        if not ui and local_viewer and os.environ.get("OPENLOGFIRE_LOCAL_VIEWER") != "0":
            try:
                ui = _viewer.ensure_viewer(target)
            except Exception:  # viewer trouble must not cost the user their tracing
                ui = None
            port = urlparse(target).port
            if not ui and not quiet and _viewer.is_local(target) and port and not _viewer.port_open("127.0.0.1", port):
                _say(f"openlogfire: could not start the local viewer (log: {_viewer.data_dir() / 'viewer.log'}); "
                     "spans will not be stored. Try `openlogfire serve`")
        ui = ui.rstrip("/") if ui else None
        logging.getLogger("opentelemetry.exporter.otlp.proto.http.trace_exporter").addFilter(_LogOnce())
        gp = trace.get_tracer_provider()
        if hasattr(tracer_provider, "add_span_processor"):
            provider, set_global = tracer_provider, False
        elif hasattr(gp, "add_span_processor"):
            provider, set_global = gp, False  # keep their Resource and exporters
        else:
            provider = TracerProvider(resource=Resource.create({"service.name": resolve_service_name(service_name)}))
            set_global = type(gp).__name__ in ("ProxyTracerProvider", "NoOpTracerProvider")
            if not set_global and not quiet:
                _say("openlogfire: a non-SDK global TracerProvider is set; using a separate one for "
                     "openlogfire (spans from the global tracer will not reach the viewer)")
        provider.add_span_processor(_session_processor())
        if ui and not quiet and (trace_links or _flag("OPENLOGFIRE_TRACE_LINKS")):
            provider.add_span_processor(_link_processor(ui))
        provider.add_span_processor(BatchSpanProcessor(_exporter(target), export_timeout_millis=_EXPORT_TIMEOUT_S * 1000))
        if set_global:
            trace.set_tracer_provider(provider)
        _provider, _send_content = provider, send_content
        if ui and not quiet:
            _say(f"openlogfire viewer URL: {ui}")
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
