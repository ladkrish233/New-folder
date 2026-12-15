"""openlogfire client: Logfire-shaped setup for the traceviewer OTLP viewer.

    import openlogfire
    openlogfire.configure()
    openlogfire.instrument_pydantic_ai()
"""

from openlogfire import _instrument
from openlogfire._prompts import Prompt, PromptError, get_prompt
from openlogfire._core import configure, instrument_pydantic_ai, session, user
from openlogfire._instrument import available, instrument, instrument_all

_NAMES = [n for n in vars(_instrument) if n.startswith("instrument_") and n != "instrument_all"]
globals().update({n: getattr(_instrument, n) for n in _NAMES})
__all__ = ["get_prompt", "Prompt", "PromptError", "configure", "instrument_pydantic_ai", "session", "user", "instrument", "instrument_all", "available", *_NAMES]
