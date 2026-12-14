"""Real processes: server-mode viewer + the CLI create admin/project/token; ingest with the token; isolation."""

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import httpx
import pytest

SRC = str(Path(__file__).resolve().parent.parent / "src")
PW = "e2e-password-123"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def otlp(trace_hex: str) -> bytes:
    return json.dumps({"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "e2e"}}]},
        "scopeSpans": [{"scope": {"name": "t"}, "spans": [{"traceId": trace_hex, "spanId": "00000000000000aa", "name": "e2e-span",
        "kind": 1, "startTimeUnixNano": "1000000000", "endTimeUnixNano": "2000000000", "status": {}}]}]}]}).encode()


def post_otlp(port: int, token: str | None, trace_hex: str) -> int:
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/traces", data=otlp(trace_hex), method="POST",
                                 headers={"content-type": "application/json", **({"authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


@pytest.fixture
def env(tmp_path):
    return {**os.environ, "HOME": str(tmp_path), "LOCALAPPDATA": str(tmp_path / "lad"), "PYTHONPATH": SRC,
            "DB_PATH": str(tmp_path / "e2e.db"), "OPENLOGFIRE_SECRET_KEY": "e2e-secret", "OPENLOGFIRE_ADMIN_PASSWORD": PW}


def cli(env, *args, check=True):
    r = subprocess.run([sys.executable, "-m", "openlogfire.cli", *args], env=env, capture_output=True, text=True, timeout=60)
    if check:
        assert r.returncode == 0, r.stderr
    return r


def test_server_mode_end_to_end(env):
    out = cli(env, "admin", "create", "--email", "boss@e2e.test", "--org", "E2E Org").stdout
    assert "slug e2e-org" in out
    cli(env, "project", "create", "--org", "e2e-org", "alpha")
    cli(env, "project", "create", "--org", "e2e-org", "beta")
    write_a = cli(env, "token", "create", "--project", "e2e-org/alpha").stdout.strip()
    read_a = cli(env, "token", "create", "--project", "e2e-org/alpha", "--read").stdout.strip()
    assert re.fullmatch(r"olf_w_[A-Za-z0-9_\-]{40}", write_a) and read_a.startswith("olf_r_")
    assert cli(env, "token", "create", "--project", "nope/none", check=False).returncode == 1

    ui, ingest = free_port(), free_port()
    server = subprocess.Popen([sys.executable, "-m", "openlogfire.cli", "serve", "--auth"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              env={**env, "UI_LISTEN_ADDR": f"127.0.0.1:{ui}", "OTLP_LISTEN_ADDR": f"127.0.0.1:{ingest}"}, text=True)
    try:
        for _ in range(100):
            try:
                if httpx.get(f"http://127.0.0.1:{ui}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:
            pytest.fail("viewer did not start")

        t = "0" * 31 + "7"
        assert post_otlp(ingest, None, t) == 401
        assert post_otlp(ingest, read_a, t) == 401
        assert post_otlp(ingest, write_a, t) == 200
        base = f"http://127.0.0.1:{ui}"
        for _ in range(50):  # the writer thread is async
            if httpx.get(f"{base}/api/traces", params={"token": read_a, "count": 1}).json().get("total") == 1:
                break
            time.sleep(0.1)

        # anonymous: 401 on the API, redirect to login on pages, nothing leaked
        assert httpx.get(f"{base}/api/traces").status_code == 401
        assert httpx.get(f"{base}/o/e2e-org/p/alpha/", follow_redirects=False).status_code == 303

        with httpx.Client(base_url=base, follow_redirects=True) as c:
            page = c.get("/login")
            csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', page.text).group(1)
            assert c.post("/login", data={"email": "boss@e2e.test", "password": "wrong-password", "csrf": csrf}).status_code == 401
            r = c.post("/login", data={"email": "boss@e2e.test", "password": PW, "csrf": csrf})
            assert r.status_code == 200 and "alpha" in str(r.url)  # redirected to the first project
            assert c.get("/o/e2e-org/p/alpha/api/traces?count=1").json()["total"] == 1
            assert c.get("/o/e2e-org/p/beta/api/traces?count=1").json()["total"] == 0  # same org, other project: empty
            assert "e2e-span" in c.get(f"/o/e2e-org/p/alpha/traces/{t}?all=1").text
            assert c.get(f"/o/e2e-org/p/beta/traces/{t}").status_code == 404
            assert c.get("/o/other/p/alpha/api/traces").status_code == 404
        # the read token embeds without a cookie
        assert httpx.get(f"{base}/api/traces/{t}", params={"token": read_a, "count": 1}).status_code == 200
        assert httpx.get(f"{base}/o/e2e-org/p/beta/api/traces", params={"token": read_a, "count": 1}).status_code == 404
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
    assert (Path(env["DB_PATH"]).parent / "e2e.db").exists()
