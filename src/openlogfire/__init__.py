"""openlogfire client: Logfire-shaped setup for the traceviewer OTLP viewer.

    import openlogfire
    openlogfire.configure()
    openlogfire.instrument_pydantic_ai()
"""

from openlogfire._core import (
    configure,
    instrument_langchain,
    instrument_openai,
    instrument_pydantic_ai,
    session,
)

__all__ = ["configure", "instrument_pydantic_ai", "instrument_langchain", "instrument_openai", "session"]
