"""``openlogfire.get_prompt(name, label="production").compile(**variables)``: fetch a managed prompt from the viewer (stdlib urllib,
cached briefly) and fill its ``{{variables}}``. Compiling inside a span tags it with ``openlogfire.prompt.name`` / ``.version``."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import quote, urlencode

CACHE_TTL_S = 60.0
_VAR = re.compile(r"\{\{\s*([A-Za-z_]\w*)\s*\}\}")
_cache: dict[tuple, list] = {}  # key -> [fetched_at (monotonic), Prompt]; a stale entry still serves when the viewer is down


class PromptError(Exception):
    """The prompt could not be fetched (not found, viewer down and nothing cached, bad reply)."""


def _fill(template: str, values: dict) -> str:
    def sub(m):
        if m.group(1) not in values:
            raise KeyError(m.group(1))
        return str(values[m.group(1)])

    return _VAR.sub(sub, template)


class Prompt:
    def __init__(self, name: str, version: int, type: str, template: Any, labels: list[str]):
        self.name, self.version, self.type, self.template, self.labels = name, version, type, template, labels

    def compile(self, **variables: Any) -> str | list[dict]:
        """Text prompt -> str; chat prompt -> list of {role, content}. A missing variable raises KeyError."""
        out = (_fill(self.template, variables) if self.type == "text"
               else [{"role": m["role"], "content": _fill(m["content"], variables)} for m in self.template])
        try:
            from opentelemetry import trace

            span = trace.get_current_span()
            if span.is_recording():
                span.set_attribute("openlogfire.prompt.name", self.name)
                span.set_attribute("openlogfire.prompt.version", self.version)
        except Exception:  # tagging is a courtesy; never break the caller
            pass
        return out


def _base_url(ui_url: str | None) -> str:
    url = ui_url or os.environ.get("OPENLOGFIRE_UI_URL")
    if not url:
        from openlogfire import _viewer

        state = _viewer.read_state()
        url = _viewer.ui_url(state) if state else None
    if not url:
        raise PromptError("no viewer URL: pass ui_url= or set OPENLOGFIRE_UI_URL")
    return url.rstrip("/")


def get_prompt(name: str, *, label: str | None = None, version: int | None = None, ui_url: str | None = None, token: str | None = None,
               project: str | None = None, ttl: float = CACHE_TTL_S) -> Prompt:
    """Fetch ``name`` by ``version``, else by ``label``, else the latest. ``token`` is the project's *read* token
    (default: OPENLOGFIRE_READ_TOKEN); ``project`` picks a local-mode project (default: OPENLOGFIRE_PROJECT)."""
    base = _base_url(ui_url)
    token = token or os.environ.get("OPENLOGFIRE_READ_TOKEN")
    project = None if token else (project or os.environ.get("OPENLOGFIRE_PROJECT"))
    key = (base, name, label, version, project)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    q = {k: v for k, v in (("label", label), ("version", version), ("project", project)) if v is not None}
    req = urllib.request.Request(f"{base}/api/prompts/{quote(name, safe='')}" + (f"?{urlencode(q)}" if q else ""),
                                 headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            d = json.load(r)
        p = Prompt(d["name"], d["version"], d["type"], d["template"], d.get("labels", []))
    except (OSError, ValueError, KeyError) as e:
        if isinstance(e, urllib.error.HTTPError) and e.code < 500:  # a real answer (404, 401...): not a reason to serve stale
            raise PromptError(f"prompt {name!r}: viewer answered HTTP {e.code}") from None
        if hit:
            return hit[1]  # viewer down: the stale copy beats failing the app
        raise PromptError(f"prompt {name!r} could not be fetched: {e}") from None
    _cache[key] = [time.monotonic(), p]
    return p
