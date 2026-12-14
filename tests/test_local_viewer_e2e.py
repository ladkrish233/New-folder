"""Real processes: a script using only configure()+instrument_pydantic_ai() auto-starts and reuses a local viewer."""

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("opentelemetry.sdk")
SRC = str(Path(__file__).resolve().parent.parent / "src")

SCRIPT = """
import openlogfire
openlogfire.configure()
openlogfire.instrument_pydantic_ai()
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
agent = Agent(TestModel())
@agent.tool_plain
def add(a: int, b: int) -> int:
    return a + b
agent.run_sync("add things")
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(url: str) -> tuple[int, bytes]:
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.status, r.read()


@pytest.fixture
def env(tmp_path):
    e = {**os.environ, "HOME": str(tmp_path), "LOCALAPPDATA": str(tmp_path / "lad"), "PYTHONPATH": SRC,
         "OPENLOGFIRE_UI_PORT": str(free_port()), "OPENLOGFIRE_INGEST_PORT": str(free_port()),
         "OPENLOGFIRE_TRACE_LINKS": "1"}
    for k in ("OPENLOGFIRE_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT", "OPENLOGFIRE_QUIET", "OPENLOGFIRE_LOCAL_VIEWER"):
        e.pop(k, None)
    yield e
    state = tmp_path / ".local/share/openlogfire/state.json"  # clean up by recorded pid only
    if state.exists():
        try:
            os.kill(json.loads(state.read_text())["pid"], 15)
        except OSError:
            pass


def run(env, *args):
    return subprocess.run([sys.executable, *args], env=env, capture_output=True, text=True, timeout=60)


def test_autostart_reuse_and_stop(env, tmp_path):
    pytest.importorskip("pydantic_ai")
    state_file = tmp_path / ".local/share/openlogfire/state.json"
    ui = f"http://127.0.0.1:{env['OPENLOGFIRE_UI_PORT']}"

    first = run(env, "-c", SCRIPT)
    assert first.returncode == 0, first.stderr
    assert f"openlogfire viewer URL: {ui}" in first.stderr
    link = re.search(rf"openlogfire trace URL: ({re.escape(ui)}/traces/([0-9a-f]{{32}}))", first.stderr)
    assert link, first.stderr
    pid = json.loads(state_file.read_text())["pid"]

    # the script has exited; the viewer outlives it and the link works
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        ids = [t["trace_id"] for t in json.loads(get(f"{ui}/api/traces")[1])["items"]]
        if link.group(2) in ids:
            break
        time.sleep(0.3)
    assert link.group(2) in ids
    status, body = get(link.group(1))
    assert status == 200 and b"add" in body

    second = run(env, "-c", SCRIPT)
    assert f"openlogfire viewer URL: {ui}" in second.stderr
    link2 = re.search(r"/traces/([0-9a-f]{32})", second.stderr)
    assert link2 and link2.group(1) != link.group(2)
    assert json.loads(state_file.read_text())["pid"] == pid  # reused, not respawned

    st = run(env, "-m", "openlogfire.cli", "status")
    assert st.returncode == 0 and str(pid) in st.stdout
    assert run(env, "-m", "openlogfire.cli", "stop").returncode == 0
    assert not state_file.exists()
    with pytest.raises(OSError):
        get(f"{ui}/healthz")
    assert (tmp_path / ".local/share/openlogfire/traces.db").exists()  # history kept


def test_missing_pydantic_ai_gives_clear_error(env):
    code = "import sys; sys.modules['pydantic_ai'] = None\nimport openlogfire\nopenlogfire.instrument_pydantic_ai()"
    r = run({**env, "OPENLOGFIRE_LOCAL_VIEWER": "0"}, "-c", code)
    assert r.returncode != 0 and "needs pydantic-ai: pip install pydantic-ai" in r.stderr
