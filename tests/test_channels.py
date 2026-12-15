"""Notification channels (Slack, Teams, email, org admins) and the per-project health-check interval.
Receivers are local FAKES: an HTTP capture server and a tiny SMTP server. Nothing here talks to Slack, Teams, Outlook or a real mail relay."""

import http.server
import json
import socketserver
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, csrf_of
from traceviewer import alerts, gateway, mailer, tenancy
from traceviewer.scheduler import Scheduler

SMTP_ENV = ("OPENLOGFIRE_SMTP_HOST", "OPENLOGFIRE_SMTP_PORT", "OPENLOGFIRE_SMTP_SECURITY", "OPENLOGFIRE_SMTP_USER", "OPENLOGFIRE_SMTP_PASSWORD",
            "OPENLOGFIRE_SMTP_PASSWORD_FILE", "OPENLOGFIRE_SMTP_FROM")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)
    for k in (*SMTP_ENV, "OPENLOGFIRE_GATEWAY_URL", "OPENLOGFIRE_GATEWAY_CONFIG", "OPENLOGFIRE_GATEWAY_HEALTH_HOURS", "OPENLOGFIRE_GATEWAY_HEALTH_NOTIFY"):
        monkeypatch.delenv(k, raising=False)


class Catcher(http.server.BaseHTTPRequestHandler):
    got: list = []

    def do_POST(self):
        type(self).got.append((self.headers, json.loads(self.rfile.read(int(self.headers["content-length"])))))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture
def http_url():
    Catcher.got = []
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Catcher)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}/hook"
    s.shutdown()


class FakeSMTP(socketserver.StreamRequestHandler):
    mail: list = []

    def handle(self):
        w = lambda s: self.wfile.write((s + "\r\n").encode())  # noqa: E731
        w("220 fake ESMTP")
        data, buf, rcpts = False, [], []
        for raw in self.rfile:
            line = raw.decode().rstrip("\r\n")
            if data:
                if line == ".":
                    data = False
                    type(self).mail.append({"rcpt": rcpts, "data": "\n".join(buf)})
                    buf, rcpts = [], []
                    w("250 queued")
                else:
                    buf.append(line)
                continue
            cmd = line.upper()
            if cmd.startswith(("EHLO", "HELO")):
                w("250 fake")
            elif cmd.startswith("RCPT"):
                rcpts.append(line.split(":", 1)[1].strip().strip("<>"))
                w("250 ok")
            elif cmd == "DATA":
                data = True
                w("354 go")
            elif cmd.startswith("QUIT"):
                w("221 bye")
                return
            else:
                w("250 ok")


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.mail = []
    s = socketserver.ThreadingTCPServer(("127.0.0.1", 0), FakeSMTP)
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
    for k, v in (("HOST", "127.0.0.1"), ("PORT", str(s.server_address[1])), ("SECURITY", "none"), ("FROM", "openlogfire@example.com")):
        monkeypatch.setenv(f"OPENLOGFIRE_SMTP_{k}", v)
    yield FakeSMTP
    s.shutdown()


class Provider:
    """A fake LLM provider answering every request with ``status``; counts the calls."""

    def __init__(self, status=200):
        self.calls, self.status = 0, status
        me = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                me.calls += 1
                self.send_response(me.status)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"bad key"}}' if me.status != 200 else b"{}")

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"


@pytest.fixture
def provider():
    made = []

    def make(status=200):
        p = Provider(status)
        made.append(p)
        return p

    yield make
    for p in made:
        p.server.shutdown()


@pytest.fixture
def srv(tmp_path):
    s = Server(tmp_path)
    s.user("a@x.io", "acme")
    s.user("adm@x.io", "acme", "admin")
    s.user("m@x.io", "acme", "member")
    s.user("v@x.io", "acme", "viewer")
    s.user("off@x.io", "acme", "admin")
    s.user("b@x.io", "beta")
    s.pid = s.project("acme", "app")
    s.pid_b = s.project("beta", "app")
    with s.store.catalog() as c:
        c.execute("UPDATE users SET is_active = 0 WHERE email = 'off@x.io'")
    return s


def fire(store, pid, text="[openlogfire] something happened", event="alert.fired", **extra):
    now = int(time.time())
    alerts._enqueue(store, pid, None, event, {"event": event, "text": text, "fired_at": now, **extra}, now)
    alerts.process_deliveries(store, now)
    return alerts.deliveries(store, pid)


# -- Slack, Teams, signed webhook --------------------------------------------------------------------------------
def test_slack_teams_and_webhook_payloads(srv, http_url):
    for kind in ("slack", "teams", "webhook"):
        alerts.create_webhook(srv.store, srv.pid, kind, http_url, kind)
    delivered = fire(srv.store, srv.pid, text="[openlogfire] LLM gateway health check FAILED")
    assert sorted(d["status"] for d in delivered) == ["ok", "ok", "ok"]
    by = {}
    for h, body in Catcher.got:
        by["webhook" if h.get("X-OpenLogfire-Signature") else "teams" if "attachments" in body else "slack"] = body
    assert by["slack"] == {"text": "[openlogfire] LLM gateway health check FAILED"}  # nothing but text for Slack
    card = by["teams"]["attachments"][0]
    assert card["contentType"] == "application/vnd.microsoft.card.adaptive" and card["content"]["body"][0]["text"].startswith("[openlogfire] LLM")
    assert by["webhook"]["event"] == "alert.fired"


def test_only_a_webhook_has_a_signing_secret(srv, http_url):
    assert alerts.create_webhook(srv.store, srv.pid, "w", http_url)["secret"].startswith("whsec_")
    assert alerts.create_webhook(srv.store, srv.pid, "s", http_url, "slack")["secret"] is None
    with pytest.raises(alerts.AlertError):
        alerts.create_webhook(srv.store, srv.pid, "x", http_url, "carrier-pigeon")


# -- email -------------------------------------------------------------------------------------------------------
def test_email_channel_sends_through_smtp(srv, smtp):
    alerts.create_webhook(srv.store, srv.pid, "ops", "ops@example.com, oncall@example.com", "email")
    delivered = fire(srv.store, srv.pid, text="[openlogfire] LLM gateway health check FAILED (acme/app): fast@api.example: HTTP 401",
                     results=[{"target": "fast@api.example", "ok": False, "error": "HTTP 401"}])
    assert [d["status"] for d in delivered] == ["ok"]
    m = smtp.mail[0]
    assert m["rcpt"] == ["ops@example.com", "oncall@example.com"]
    assert "Subject: [openlogfire] LLM gateway health check FAILED" in m["data"] and "fast@api.example: FAILED (HTTP 401)" in m["data"]
    assert "From: openlogfire@example.com" in m["data"]


def test_email_needs_smtp_and_valid_addresses(srv, smtp, monkeypatch):
    for bad in ("", "not-an-address", "a@b.co\nBcc: evil@x.io", "a@b.co, " + ", ".join(f"u{i}@x.io" for i in range(11)), "Name <a@b.co>"):
        with pytest.raises(alerts.AlertError):
            alerts.create_webhook(srv.store, srv.pid, "ops", bad, "email")
    monkeypatch.delenv("OPENLOGFIRE_SMTP_HOST")
    for kind in ("email", "admins"):
        with pytest.raises(alerts.AlertError, match="SMTP"):
            alerts.create_webhook(srv.store, srv.pid, "ops", "a@b.co", kind)


def test_admins_channel_emails_active_owners_and_admins_of_that_org_only(srv, smtp):
    alerts.create_webhook(srv.store, srv.pid, "admins", "", "admins")
    fire(srv.store, srv.pid)
    assert sorted(smtp.mail[0]["rcpt"]) == ["a@x.io", "adm@x.io"]  # not the member, the viewer, the deactivated admin, or the other org
    assert alerts.list_webhooks(srv.store, srv.pid)[0]["url"] == ""


def test_smtp_down_is_retried_then_reported(srv, monkeypatch):
    for k, v in (("HOST", "127.0.0.1"), ("PORT", "9"), ("SECURITY", "none"), ("FROM", "o@example.com")):
        monkeypatch.setenv(f"OPENLOGFIRE_SMTP_{k}", v)
    alerts.create_webhook(srv.store, srv.pid, "ops", "ops@example.com", "email")
    d = fire(srv.store, srv.pid)[0]
    assert d["status"] == "pending" and d["attempts"] == 1 and "ConnectionRefusedError" in d["error"]  # transient: retried later


def test_mail_headers_cannot_be_injected_and_the_password_never_leaks(monkeypatch):
    for k, v in (("HOST", "127.0.0.1"), ("PORT", "9"), ("SECURITY", "none"), ("FROM", "o@example.com"), ("USER", "user"), ("PASSWORD", "hunter2-secret")):
        monkeypatch.setenv(f"OPENLOGFIRE_SMTP_{k}", v)
    with pytest.raises(mailer.MailError) as e:
        mailer.send(["a@b.co"], "subject\r\nBcc: evil@x.io", "body")
    assert "hunter2-secret" not in str(e.value)
    with pytest.raises(mailer.MailError):
        mailer.send(["a@b.co\r\nBcc: evil@x.io"], "s", "b")


# -- gateway health reaches the channels ----------------------------------------------------------------------------
def test_gateway_health_failure_emails_the_admins(srv, smtp, provider, monkeypatch, tmp_path):
    bad = provider(401)
    cfg = tmp_path / "gw.json"
    cfg.write_text(json.dumps({"models": [{"name": "m", "url": bad.url}]}))
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_CONFIG", str(cfg))
    alerts.create_webhook(srv.store, srv.pid, "admins", "", "admins")
    gateway.check_health(srv.store, notify_projects=[srv.pid])
    alerts.process_deliveries(srv.store)
    assert sorted(smtp.mail[0]["rcpt"]) == ["a@x.io", "adm@x.io"] and "bad key" in smtp.mail[0]["data"]


# -- health interval per project -----------------------------------------------------------------------------------
def test_health_interval_is_per_project_and_validated(srv, provider):
    ok = provider()
    a, m, b = srv.login("a@x.io"), srv.login("m@x.io"), srv.login("b@x.io")
    url = "/o/acme/p/app/api/gateway/settings"
    assert a.get(url).json() == {"health_hours": 24.0}
    assert a.post("/o/acme/p/app/api/gateway/models", json={"name": "m1", "url": ok.url}).status_code == 201
    assert a.post(url, json={"health_hours": 6}).json() == {"health_hours": 6.0}
    for bad in (0.5, 200, "x", None, -1):
        assert a.post(url, json={"health_hours": bad}).status_code == 422, bad
    assert m.post(url, json={"health_hours": 1}).status_code == 403 and b.get(url).status_code == 404
    s, now = Scheduler(srv.store, lambda: None), time.time()
    s.tick(now)
    s.tick(now + 3 * 3600)
    assert ok.calls == 1  # 3 h < 6 h
    s.tick(now + 7 * 3600)
    assert ok.calls == 2
    assert a.post(url, json={"health_hours": 0}).json() == {"health_hours": 0.0}
    s.tick(now + 100 * 3600)
    assert ok.calls == 2  # off


def test_settings_form_and_page(srv):
    a = srv.login("a@x.io")
    page = a.get("/o/acme/p/app/gateway/health")
    assert 'name="health_hours"' in page.text
    r = a.post("/o/acme/p/app/gateway/settings", data={"csrf": csrf_of(page.text), "health_hours": "12"})
    assert r.status_code == 303 and 'value="12"' in a.get("/o/acme/p/app/gateway/health").text
    assert a.post("/o/acme/p/app/gateway/settings", data={"csrf": "bad", "health_hours": "12"}).status_code == 403
