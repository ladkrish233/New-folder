"""configure() attaches to an existing OTel provider instead of fighting over the global one."""

import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("opentelemetry.sdk")
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import openlogfire
from openlogfire import _core, _viewer

SRC = str(Path(__file__).resolve().parent.parent / "src")


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_LOCAL_VIEWER", "0")
    for k in ("OPENLOGFIRE_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_SERVICE_NAME", "OPENLOGFIRE_QUIET"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(_core, "_provider", None)


class _Sink(http.server.BaseHTTPRequestHandler):
    hits = 0

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        type(self).hits += 1
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture
def sink():
    handler = type("H", (_Sink,), {"hits": 0})
    srv = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield handler, f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def _app_provider(monkeypatch):
    mem = InMemorySpanExporter()
    prov = TracerProvider()
    prov.add_span_processor(SimpleSpanProcessor(mem))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: prov)
    return prov, mem


def test_attaches_to_existing_sdk_global_without_overriding(monkeypatch, sink, capsys):
    handler, url = sink
    prov, mem = _app_provider(monkeypatch)
    resource = prov.resource
    calls = []
    monkeypatch.setattr(trace, "set_tracer_provider", lambda p: calls.append(p))
    openlogfire.configure(endpoint=url, service_name="ours", quiet=True)
    assert _core._provider is prov and calls == [] and prov.resource is resource
    with trace.get_tracer("app").start_as_current_span("s"):
        pass
    prov.force_flush()
    assert [s.name for s in mem.get_finished_spans()] == ["s"]  # their exporter still works
    assert handler.hits == 1  # and ours got it too


def test_explicit_tracer_provider_wins(monkeypatch, sink):
    handler, url = sink
    _app_provider(monkeypatch)  # a different global
    mine, mem = TracerProvider(), InMemorySpanExporter()
    mine.add_span_processor(SimpleSpanProcessor(mem))
    openlogfire.configure(endpoint=url, tracer_provider=mine, quiet=True)
    assert _core._provider is mine
    mine.get_tracer("x").start_span("s").end()
    mine.force_flush()
    assert len(mem.get_finished_spans()) == 1 and handler.hits == 1


def test_default_global_gets_own_provider_set_global(monkeypatch, sink):
    _, url = sink
    calls = []
    monkeypatch.setattr(trace, "set_tracer_provider", lambda p: calls.append(p))
    openlogfire.configure(endpoint=url, service_name="svc", quiet=True)
    assert calls == [_core._provider]
    assert _core._provider.resource.attributes["service.name"] == "svc"


class _ForeignProvider(trace.TracerProvider):
    def get_tracer(self, *a, **k):
        return trace.NoOpTracer()


def test_foreign_global_gets_own_provider_not_set_global_and_one_note(monkeypatch, sink, capsys):
    _, url = sink
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: _ForeignProvider())
    calls = []
    monkeypatch.setattr(trace, "set_tracer_provider", lambda p: calls.append(p))
    openlogfire.configure(endpoint=url)
    assert calls == [] and isinstance(_core._provider, TracerProvider)
    err = capsys.readouterr().err
    assert err.count("openlogfire:") == 1 and "global" in err


def test_foreign_global_quiet_is_silent(monkeypatch, sink, capsys):
    _, url = sink
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: _ForeignProvider())
    openlogfire.configure(endpoint=url, quiet=True)
    assert capsys.readouterr().err == ""


def test_pydantic_ai_with_app_provider_reaches_both_and_no_warning(tmp_path):
    pytest.importorskip("pydantic_ai")
    sink_h = type("H", (_Sink,), {"hits": 0})
    srv = http.server.HTTPServer(("127.0.0.1", 0), sink_h)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    script = """
import openlogfire
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
mem = InMemorySpanExporter(); p = TracerProvider(); p.add_span_processor(SimpleSpanProcessor(mem))
trace.set_tracer_provider(p)
openlogfire.configure(); openlogfire.instrument_pydantic_ai()
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
Agent(TestModel()).run_sync("hi")
p.force_flush()
print("MEM", len(mem.get_finished_spans()))
"""
    env = {**os.environ, "HOME": str(tmp_path), "LOCALAPPDATA": str(tmp_path), "PYTHONPATH": SRC,
           "OPENLOGFIRE_LOCAL_VIEWER": "0", "OPENLOGFIRE_ENDPOINT": f"http://127.0.0.1:{srv.server_port}"}
    r = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
    srv.shutdown()
    assert r.returncode == 0, r.stderr
    assert "Overriding of current TracerProvider" not in r.stderr
    assert int(r.stdout.split("MEM")[1]) >= 1 and sink_h.hits >= 1


# --- spawn lock ---

def test_lock_is_exclusive_and_released(tmp_path, monkeypatch):
    monkeypatch.setattr(_viewer, "_dir", lambda: tmp_path)
    with _viewer.spawn_lock():
        assert (tmp_path / "spawn.lock").exists()
        with _viewer.spawn_lock(timeout=0.2):  # contended: gives up, proceeds, must not steal/remove
            pass
        assert (tmp_path / "spawn.lock").exists()
    assert not (tmp_path / "spawn.lock").exists()


def test_stale_lock_is_cleaned(tmp_path, monkeypatch):
    monkeypatch.setattr(_viewer, "_dir", lambda: tmp_path)
    lock = tmp_path / "spawn.lock"
    lock.write_text("1")
    os.utime(lock, (0, 0))
    with _viewer.spawn_lock(timeout=0.5):
        assert lock.read_text() == str(os.getpid())
    assert not lock.exists()


def test_three_concurrent_configures_spawn_one_viewer(tmp_path):
    pytest.importorskip("pydantic_ai")
    import socket

    def port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    env = {**os.environ, "HOME": str(tmp_path), "LOCALAPPDATA": str(tmp_path / "lad"), "PYTHONPATH": SRC,
           "OPENLOGFIRE_UI_PORT": str(port()), "OPENLOGFIRE_INGEST_PORT": str(port())}
    for k in ("OPENLOGFIRE_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT", "OPENLOGFIRE_LOCAL_VIEWER", "OPENLOGFIRE_QUIET"):
        env.pop(k, None)
    code = "import openlogfire; openlogfire.configure()"
    state = tmp_path / ".local/share/openlogfire/state.json"
    try:
        procs = [subprocess.Popen([sys.executable, "-c", code], env=env, stderr=subprocess.PIPE, text=True)
                 for _ in range(3)]
        errs = [p.communicate(timeout=60)[1] for p in procs]
        urls = {line for e in errs for line in e.splitlines() if "viewer URL" in line}
        assert len(urls) == 1 and all("viewer URL" in e for e in errs), errs
        pid = json.loads(state.read_text())["pid"]
        assert _viewer.healthz_pid(int(env["OPENLOGFIRE_UI_PORT"])) == pid  # posix: no launcher
        log = (state.parent / "viewer.log").read_text()
        assert "address already in use" not in log.lower()
    finally:
        if state.exists():
            try:
                os.kill(json.loads(state.read_text())["pid"], 15)
            except OSError:
                pass
