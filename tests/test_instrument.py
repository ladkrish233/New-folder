"""instrument_*: lazy import, clear ImportError, our provider passed through, idempotence, entry-point discovery."""

import re
import sys
import types

import pytest

pytest.importorskip("opentelemetry.sdk")
from opentelemetry.sdk.trace import TracerProvider

import openlogfire
from openlogfire import _core, _instrument


class FakeInstrumentor:
    calls: list = []
    conflict = None

    def instrument(self, **kw):
        type(self).calls.append(("instrument", kw))

    @classmethod
    def instrument_app(cls, app, **kw):
        cls.calls.append(("instrument_app", app, kw))

    def _check_dependency_conflicts(self):
        return type(self).conflict


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_LOCAL_VIEWER", "0")
    prov = TracerProvider()
    monkeypatch.setattr(_core, "_provider", prov)
    monkeypatch.setattr(_core, "_send_content", True)
    monkeypatch.setattr(_instrument, "_done", set())
    FakeInstrumentor.calls = []
    FakeInstrumentor.conflict = None
    return prov


def fake_module(monkeypatch, module, cls="Cls", base=FakeInstrumentor):
    mod = types.ModuleType(module)
    setattr(mod, cls, type(cls, (base,), {"calls": []}))
    monkeypatch.setitem(sys.modules, module, mod)
    return getattr(mod, cls)


def test_httpx_passes_our_provider_and_kwargs(monkeypatch, clean):
    cls = fake_module(monkeypatch, "opentelemetry.instrumentation.httpx", "HTTPXClientInstrumentor")
    openlogfire.instrument_httpx(excluded_urls="health")
    assert cls.calls == [("instrument", {"tracer_provider": clean, "excluded_urls": "health"})]


def test_idempotent(monkeypatch):
    cls = fake_module(monkeypatch, "opentelemetry.instrumentation.requests", "RequestsInstrumentor")
    openlogfire.instrument_requests()
    openlogfire.instrument_requests()
    assert len(cls.calls) == 1


def test_auto_configures_when_not_configured(monkeypatch):
    cls = fake_module(monkeypatch, "opentelemetry.instrumentation.requests", "RequestsInstrumentor")
    monkeypatch.setattr(_core, "_provider", None)
    seen = []
    monkeypatch.setattr(_core, "configure", lambda **kw: seen.append(1) or setattr(_core, "_provider", TracerProvider()))
    openlogfire.instrument_requests()
    assert seen and cls.calls[0][1]["tracer_provider"] is _core._provider


def test_app_object_uses_instrument_app(monkeypatch, clean):
    cls = fake_module(monkeypatch, "opentelemetry.instrumentation.fastapi", "FastAPIInstrumentor")
    app = object()
    openlogfire.instrument_fastapi(app)
    assert cls.calls == [("instrument_app", app, {"tracer_provider": clean})]
    openlogfire.instrument_fastapi(app)  # per-app: the instrumentor itself dedupes, we pass through
    openlogfire.instrument_fastapi()  # no app: global patch
    assert cls.calls[-1][0] == "instrument"


def test_flask_and_starlette_and_django_names(monkeypatch, clean):
    for mod, c, fn in (("flask", "FlaskInstrumentor", openlogfire.instrument_flask),
                       ("starlette", "StarletteInstrumentor", openlogfire.instrument_starlette),
                       ("django", "DjangoInstrumentor", openlogfire.instrument_django)):
        cls = fake_module(monkeypatch, f"opentelemetry.instrumentation.{mod}", c)
        fn()
        assert cls.calls == [("instrument", {"tracer_provider": clean})]


@pytest.mark.parametrize("fn,mod,cls", [("asgi", "asgi", None), ("wsgi", "wsgi", None)])
def test_asgi_wsgi_wrap_the_app(monkeypatch, clean, fn, mod, cls):
    made = {}

    def mw(app, **kw):
        made.update(app=app, kw=kw)
        return "wrapped"

    m = types.ModuleType(f"opentelemetry.instrumentation.{mod}")
    m.OpenTelemetryMiddleware = mw
    monkeypatch.setitem(sys.modules, f"opentelemetry.instrumentation.{mod}", m)
    assert getattr(openlogfire, f"instrument_{fn}")("APP") == "wrapped"
    assert made == {"app": "APP", "kw": {"tracer_provider": clean}}


def test_openinference_gets_trace_config(monkeypatch, clean):
    pytest.importorskip("openinference.instrumentation")
    cls = fake_module(monkeypatch, "openinference.instrumentation.anthropic", "AnthropicInstrumentor")
    monkeypatch.setattr(_core, "_send_content", False)
    openlogfire.instrument_anthropic()
    kw = cls.calls[0][1]
    assert kw["tracer_provider"] is clean and kw["config"].hide_inputs is True


@pytest.mark.parametrize("name,extra", [("fastapi", "fastapi"), ("httpx", "httpx"), ("anthropic", "anthropic"),
                                        ("aiohttp_client", "aiohttp"), ("llama_index", "llamaindex"),
                                        ("botocore", "boto3")])
def test_missing_package_names_the_extra(monkeypatch, name, extra):
    module, _, _, _ = _instrument.SPECS[name][:4]
    monkeypatch.setitem(sys.modules, module, None)
    with pytest.raises(ImportError, match=re.escape(f'pip install "openlogfire[{extra}]"')):
        openlogfire.instrument(name)


def test_import_is_lazy():
    import os
    import subprocess
    env = {**os.environ, "PYTHONPATH": os.path.join(os.path.dirname(__file__), "..", "src")}
    code = "import sys, openlogfire; sys.exit(any(m.startswith(('opentelemetry.instrumentation', 'openinference')) for m in sys.modules))"
    assert subprocess.run([sys.executable, "-c", code], env=env).returncode == 0


def test_instrument_by_name_aliases_and_unknown(monkeypatch):
    cls = fake_module(monkeypatch, "opentelemetry.instrumentation.botocore", "BotocoreInstrumentor")
    openlogfire.instrument("boto3")
    assert len(cls.calls) == 1
    with pytest.raises(ValueError, match="fastapi"):
        openlogfire.instrument("nope")


def _fake_eps(monkeypatch, eps):
    monkeypatch.setattr(_instrument, "_entry_points", lambda: eps)


class EP:
    def __init__(self, name, value, cls):
        self.name, self.value, self._cls = name, value, cls

    def load(self):
        if isinstance(self._cls, Exception):
            raise self._cls
        return self._cls


def test_available_and_instrument_all(monkeypatch, clean, capsys):
    good = type("Good", (FakeInstrumentor,), {"calls": []})
    oi = type("Oi", (FakeInstrumentor,), {"calls": []})
    oi.__module__ = "openinference.instrumentation.foo"
    broken = EP("broken", "x:Y", RuntimeError("boom"))
    conflict = type("Conf", (FakeInstrumentor,), {"calls": [], "conflict": "needs foo>=2"})
    eps = [EP("good", "a:Good", good), EP("good", "a:Good", good), EP("oi", "openinference.x:Oi", oi),
           broken, EP("conf", "c:Conf", conflict)]
    _fake_eps(monkeypatch, eps)
    monkeypatch.setattr(_instrument, "_trace_config", lambda: "CFG")
    assert openlogfire.available() == ["broken", "conf", "good", "oi"]
    done = openlogfire.instrument_all()
    assert done == ["good", "oi"]
    assert good.calls == [("instrument", {"tracer_provider": clean})]
    assert "config" in oi.calls[0][1]
    err = capsys.readouterr().err
    assert "skipped broken" in err and "boom" in err and "skipped conf" in err
    assert err.count("\n") == 2  # one line each
