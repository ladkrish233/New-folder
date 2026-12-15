"""Phase 4 hardening: scopes on jobs, SSRF defaults, login limiter, Host/Origin, headers, CSRF on API writes."""

import logging
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, csrf_of
from traceviewer import netguard
from traceviewer.app import create_app
from traceviewer.auth import LoginLimiter
from traceviewer.config import Config
from traceviewer.jobs import CSV_COLS, export_traces


def _setup(tmp_path, **cfg):
    s = Server(tmp_path, **cfg)
    s.user("owner@x.io", org="acme")
    org = s.acc.org_by_slug("acme")
    p = s.acc.create_project(org["id"], "Proj")
    for email, role in (("viewer@x.io", "viewer"), ("member@x.io", "member"), ("admin@x.io", "admin")):
        s.user(email, org="acme", role=role)
    return s, f"/o/acme/p/{p['slug']}", p["id"]


def _api(c, method, url, page, **kw):
    """Call the JSON API as a signed-in browser would (CSRF header from a page)."""
    tok = csrf_of(c.get(page).text)
    return c.request(method, url, headers={"X-CSRF-Token": tok}, **kw)


EXP = {"json": {"kind": "export_traces", "params": {}}}
EVAL = {"json": {"kind": "run_eval", "params": {"eval_id": 1, "dataset_id": 1}}}


# 1. jobs need a writer
def test_jobs_scopes(tmp_path):
    s, base, pid = _setup(tmp_path)
    _, rtok = s.acc.create_token(pid, "read", "r")
    _, wtok = s.acc.create_token(pid, "write", "w")
    c = s.client()
    assert c.post(f"{base}/api/jobs", headers={"authorization": f"Bearer {rtok}"}, **EXP).status_code in (401, 403)
    assert c.post(f"{base}/api/jobs", headers={"authorization": f"Bearer {wtok}"}, **EXP).status_code == 202
    assert c.post(f"{base}/api/jobs", headers={"authorization": f"Bearer {wtok}"}, **EVAL).status_code == 403  # eval = admin
    v = s.login("viewer@x.io")
    assert _api(v, "POST", f"{base}/api/jobs", f"{base}/", **EXP).status_code == 403
    m = s.login("member@x.io")
    assert _api(m, "POST", f"{base}/api/jobs", f"{base}/", **EXP).status_code == 202
    assert _api(m, "POST", f"{base}/api/jobs", f"{base}/", **EVAL).status_code == 403
    a = s.login("admin@x.io")
    assert _api(a, "POST", f"{base}/api/jobs", f"{base}/", **EVAL).status_code != 403


# 8. cookie-authenticated API writes need X-CSRF-Token
def test_api_write_with_cookie_needs_csrf(tmp_path):
    s, base, _ = _setup(tmp_path)
    m = s.login("member@x.io", api_csrf=False)
    r = m.post(f"{base}/api/jobs", **EXP)
    assert r.status_code == 403 and "CSRF" in r.text
    assert m.post(f"{base}/api/jobs", headers={"X-CSRF-Token": "bad"}, **EXP).status_code == 403


# 2. netguard
@pytest.mark.parametrize("ip", ["64:ff9b::a00:1", "2002:a00:1::1", "100.64.0.1", "168.63.129.16"])
def test_extra_ranges_blocked(ip):
    host = f"[{ip}]" if ":" in ip else ip
    with pytest.raises(netguard.Blocked):
        netguard.check_url(f"http://{host}/")


def test_block_private_default_follows_server_mode(monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_AUTH", "1")
    with pytest.raises(netguard.Blocked):
        netguard.check_url("http://127.0.0.1:9/")
    monkeypatch.setenv("OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE", "0")  # explicit wins
    netguard.check_url("http://127.0.0.1:9/")
    monkeypatch.delenv("OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE")
    monkeypatch.setenv("OPENLOGFIRE_OUTBOUND_ALLOW", "127.0.0.1")  # allow-list opens an internal host, not metadata
    netguard.check_url("http://127.0.0.1:9/")
    monkeypatch.setenv("OPENLOGFIRE_OUTBOUND_ALLOW", "169.254.169.254")
    with pytest.raises(netguard.Blocked):
        netguard.check_url("http://169.254.169.254/")


def test_local_mode_keeps_private_allowed(monkeypatch):
    monkeypatch.delenv("OPENLOGFIRE_AUTH", raising=False)
    netguard.check_url("http://127.0.0.1:9/")


# 3. limiter
def test_limiter_per_ip_and_global_bounded():
    lim = LoginLimiter(max_fail=5, window_s=900)
    for i in range(lim.ip_max):
        lim.fail((f"u{i}@x.io", "1.2.3.4"))
    assert lim.blocked(("fresh@x.io", "1.2.3.4"))  # same ip, new email
    assert not lim.blocked(("fresh@x.io", "5.6.7.8"))
    lim2 = LoginLimiter()
    for i in range(lim2.global_max):
        lim2.fail((f"u{i}", f"10.0.{i // 250}.{i % 250}"))
    assert lim2.blocked(("a", "9.9.9.9"))
    lim3 = LoginLimiter()
    for i in range(30_000):
        lim3.fail((f"x{i}", f"ip{i}"))
    assert len(lim3._f) <= 10_001 and len(lim3._ip) <= 10_001 and len(lim3._g) <= lim3.global_max + 1


# 4. Host / Origin
def test_local_mode_rejects_foreign_host_and_origin(tmp_path):
    app = create_app(Config(db_path=str(tmp_path / "l.db")))
    for host in ("localhost:8080", "127.0.0.1", "[::1]:9000"):
        assert TestClient(app, base_url=f"http://{host}").get("/healthz").status_code == 200
    assert TestClient(app, base_url="http://evil.example").get("/healthz").status_code == 400
    c = TestClient(app)
    r = c.post("/api/jobs", json={"kind": "export_traces"}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    r = c.post("/api/jobs", json={"kind": "export_traces"}, headers={"Origin": "http://localhost"})
    assert r.status_code != 403


def test_server_mode_public_url_origin(tmp_path):
    s, base, _ = _setup(tmp_path, public_url="https://logs.example.com")
    m = s.login("member@x.io")
    h = {"X-CSRF-Token": csrf_of(m.get(f"{base}/").text)}
    ok = m.post(f"{base}/api/jobs", headers={**h, "Origin": "https://logs.example.com"}, **EXP)
    assert ok.status_code == 202
    assert m.post(f"{base}/api/jobs", headers={**h, "Origin": "https://evil.example"}, **EXP).status_code == 403
    # behind a proxy: a foreign Host is fine in server mode
    assert TestClient(s.app, base_url="http://logs.example.com").get("/healthz").status_code == 200


# 5. startup warnings
def test_startup_warnings(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    create_app(Config(db_path=str(tmp_path / "w.db"), auth=True, secret_key="change-me"))
    assert "OPENLOGFIRE_COOKIE_SECURE" in caplog.text and "SECRET_KEY" in caplog.text
    caplog.clear()
    create_app(Config(db_path=str(tmp_path / "w2.db")))
    assert "COOKIE_SECURE" not in caplog.text


# 6. CSV formula escape
def test_csv_export_escapes_formulas(tmp_path):
    class T:
        def __init__(self):
            for c in CSV_COLS:
                setattr(self, c, None)
            self.trace_id, self.root_name, self.service_name, self.start_ns = b"\x01" * 16, '=HYPERLINK("http://x")', "@cmd", 5

    pages = [[T()], []]

    class FakeStore:
        def list_traces(self, *a):
            return pages.pop(0)

    out = tmp_path / "o.csv"
    export_traces(FakeStore(), 1, {"format": "csv", "include_spans": False, "error_only": False}, str(out), lambda n: None)
    body = out.read_text()
    assert "'=HYPERLINK" in body and "'@cmd" in body


# 7. headers
def test_security_headers(tmp_path):
    s, base, _ = _setup(tmp_path)
    m = s.login("member@x.io")
    r = m.get(f"{base}/")
    assert r.headers["referrer-policy"] == "same-origin"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    csp = r.headers["content-security-policy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp and "script-src 'self'" in csp
    assert "x-content-type-options" in m.get("/healthz").headers


def test_embed_keeps_frame_ancestors(tmp_path):
    s, base, pid = _setup(tmp_path, embed_origins=("https://app.example",))
    _, rtok = s.acc.create_token(pid, "read", "r")
    r = s.client().get(f"{base}/sessions/abc/embed?token={rtok}")
    assert "frame-ancestors https://app.example" in r.headers["content-security-policy"]
    assert "x-frame-options" not in r.headers


# 9. member_add uniform
def test_member_add_uniform_response(tmp_path):
    s, base, _ = _setup(tmp_path)
    s.user("other@x.io", org="elsewhere")
    o = s.login("owner@x.io")
    page = "/o/acme/settings/members"
    r1 = s.post(o, page, page, email="other@x.io", role="member")
    r2 = s.post(o, page, page, email="brandnew@x.io", role="member")
    assert r1.status_code == r2.status_code == 303 and r1.headers["location"] == r2.headers["location"]
    assert ("set-cookie" in r1.headers) == ("set-cookie" in r2.headers)


# 10. SSO needs public url in server mode
def test_sso_requires_public_url(tmp_path):
    s, base, _ = _setup(tmp_path, oidc_issuer="https://idp.example", oidc_client_id="c", oidc_client_secret="s")
    r = s.client().get("/auth/oidc/login")
    assert r.status_code >= 400 and "OPENLOGFIRE_PUBLIC_URL" in r.text
