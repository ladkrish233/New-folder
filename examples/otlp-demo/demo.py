import os

os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://127.0.0.1:4318"
os.environ["OTEL_EXPORTER_OTLP_PROTOCOL"] = "http/protobuf"

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

provider = TracerProvider(resource=Resource.create({"service.name": "voice-agent-demo"}))
provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(provider)
tracer = trace.get_tracer("demo")

from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel

agent = Agent(
    TestModel(),
    system_prompt="You are a helpful voice assistant.",
)


@agent.tool_plain
def get_weather(city: str) -> str:
    """Get the current weather for a city."""
    return f"Sunny, 21C in {city}"

# Instrument Pydantic AI against the global OTel provider (no Logfire package).
try:
    Agent.instrument_all()
except Exception as e:
    print("instrument_all failed:", e)

# Simulate a voice turn: wrap the agent run in STT/TTS stage spans.
with tracer.start_as_current_span("turn.handle") as turn:
    turn.set_attribute("gen_ai.conversation.id", "conv-demo-1")
    turn.set_attribute("voice.turn.index", 1)
    with tracer.start_as_current_span("stt.transcribe") as stt:
        stt.set_attribute("gen_ai.operation.name", "transcription")
        stt.set_attribute("voice.audio.duration_ms", 820)
        stt.set_attribute("voice.transcript", "what's the weather in Paris?")
        transcript = "what's the weather in Paris?"
    result = agent.run_sync(transcript, deps=None)
    with tracer.start_as_current_span("tts.synthesize") as tts:
        tts.set_attribute("gen_ai.operation.name", "speech")
        tts.set_attribute("voice.audio.format", "pcm16")
        tts.set_attribute("voice.text", str(result.output)[:200])

provider.force_flush()
print("DEMO OUTPUT:", result.output)
