"""configure(token=, project=): OTLP auth headers, never leaked."""

import pytest

pytest.importorskip("opentelemetry.sdk")
from openlogfire import _core


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_LOCAL_VIEWER", "0")
    for k in ("OPENLOGFIRE_TOKEN", "OPENLOGFIRE_PROJECT", "OPENLOGFIRE_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT",
              "OTEL_SERVICE_NAME", "OPENLOGFIRE_SERVICE_NAME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(_core, "_provider", None)


def _capture(monkeypatch):
    seen = {}
    monkeypatch.setattr(_core, "_exporter", lambda endpoint, headers=None: seen.update(h=headers, e=endpoint) or _Null())
    return seen


class _Null:
    def export(self, *a):
        from opentelemetry.sdk.trace.export import SpanExportResult
        return SpanExportResult.SUCCESS

    def shutdown(self):
        pass

    def force_flush(self, *a):
        return True


def test_token_arg_becomes_bearer_header(monkeypatch):
    seen = _capture(monkeypatch)
    _core.configure(endpoint="https://olf.example.com", token="olf_w_abc", project="demo", tracer_provider=_prov())
    assert seen["h"] == {"Authorization": "Bearer olf_w_abc", "X-OpenLogfire-Project": "demo"}


def test_token_from_env(monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_TOKEN", "olf_w_env")
    seen = _capture(monkeypatch)
    _core.configure(tracer_provider=_prov())
    assert seen["h"] == {"Authorization": "Bearer olf_w_env"}


def test_no_token_no_headers(monkeypatch):
    seen = _capture(monkeypatch)
    _core.configure(tracer_provider=_prov())
    assert not seen["h"]


def test_token_never_printed_on_failure(monkeypatch, capsys, caplog):
    def boom(endpoint, headers=None):
        raise RuntimeError(f"bad header {headers['Authorization']}")

    monkeypatch.setattr(_core, "_exporter", boom)
    _core.configure(token="olf_w_secret", tracer_provider=_prov())
    assert "olf_w_secret" not in capsys.readouterr().err + caplog.text


def test_service_name_resolution(monkeypatch):
    monkeypatch.setenv("OTEL_SERVICE_NAME", "otel")
    assert _core.resolve_service_name() == "otel"
    monkeypatch.setenv("OPENLOGFIRE_SERVICE_NAME", "olf")
    assert _core.resolve_service_name() == "olf"
    assert _core.resolve_service_name("arg") == "arg"


def _prov():
    from opentelemetry.sdk.trace import TracerProvider
    return TracerProvider()
