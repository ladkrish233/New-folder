"""OpenLog client: Logfire-shaped setup for the traceviewer OTLP viewer.

    import openlog
    openlog.configure()
    openlog.instrument_pydantic_ai()
"""

from openlog._core import (
    configure,
    instrument_langchain,
    instrument_openai,
    instrument_pydantic_ai,
    session,
)

__all__ = ["configure", "instrument_pydantic_ai", "instrument_langchain", "instrument_openai", "session"]
