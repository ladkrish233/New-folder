"""LLM gateway. The provider is a local FAKE OpenAI-compatible server: nothing here talks to a real provider."""

import http.server
import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, csrf_of
from traceviewer import alerts, gateway, tenancy
from traceviewer.scheduler import Scheduler

PROVIDER_KEY = "sk-provider-SECRET-1"


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)
    for k in ("OPENLOGFIRE_GATEWAY_URL", "OPENLOGFIRE_GATEWAY_KEY", "OPENLOGFIRE_GATEWAY_CONFIG", "OPENLOGFIRE_GATEWAY_RPM",
              "OPENLOGFIRE_GATEWAY_DAILY_BUDGET_USD", "OPENLOGFIRE_GATEWAY_CACHE_TTL_S", "OPENLOGFIRE_JUDGE_URL", "OPENLOGFIRE_JUDGE_KEY",
              "OPENLOGFIRE_GATEWAY_MODEL", "OPENLOGFIRE_GATEWAY_HEALTH_HOURS", "OPENLOGFIRE_GATEWAY_HEALTH_NOTIFY"):
        monkeypatch.delenv(k, raising=False)


class Up:
    """A fake provider. ``status`` != 200 makes it fail; ``stream`` bodies are answered as server-sent events."""

    def __init__(self, status=200):
        self.status, self.seen = status, []
        up = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                up.seen.append((self.path, self.headers.get("authorization"), body))
                if up.status != 200:
                    self.send_response(up.status)
                    self.send_header("content-type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": {"message": f"boom {up.status}"}}).encode())
                    return
                self.send_response(200)
                if body.get("stream"):
                    self.send_header("content-type", "text/event-stream")
                    self.end_headers()
                    for d in ({"choices": [{"delta": {"content": "Hel"}}]}, {"choices": [{"delta": {"content": "lo"}}]},
                              {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}):
                        self.wfile.write(b"data: " + json.dumps(d).encode() + b"\n\n")
                        self.wfile.flush()
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
                self.send_header("content-type", "application/json")
                self.end_headers()
                if self.path.endswith("/embeddings"):
                    out = {"data": [{"embedding": [0.1, 0.2]}], "usage": {"prompt_tokens": 2, "total_tokens": 2}}
                else:
                    out = {"model": body["model"], "choices": [{"message": {"role": "assistant", "content": "Hello"}}],
                           "usage": {"prompt_tokens": 7, "completion_tokens": 3}}
                self.wfile.write(json.dumps(out).encode())

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self):
        self.server.shutdown()


@pytest.fixture
def up():
    made = []

    def make(status=200):
        u = Up(status)
        made.append(u)
        return u

    yield make
    for u in made:
        u.close()


class World:
    def __init__(self, tmp_path):
        self.srv = Server(tmp_path)
        self.srv.user("a@x.io", "acme")
        self.srv.user("b@x.io", "beta")
        self.srv.user("m@x.io", "acme", "member")
        self.pid = self.srv.project("acme", "app")
        self.pid_b = self.srv.project("beta", "app")
        self.tok = self.srv.acc.create_token(self.pid, "write")[1]
        self.read = self.srv.acc.create_token(self.pid, "read")[1]
        self.tok_b = self.srv.acc.create_token(self.pid_b, "write")[1]
        self.c = self.srv.client()
        self.base = "/o/acme/p/app/gateway/v1"

    def post(self, payload, path="/chat/completions", tok=None, **headers):
        h = {"authorization": f"Bearer {tok or self.tok}", "content-type": "application/json", **headers}
        return self.c.post(self.base + path, content=json.dumps(payload), headers=h)

    def traces(self, pid=None):
        self.srv.app.state.ingest.flush()
        return self.srv.store.list_traces(pid or self.pid, None, 50)


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def chat(model="gpt-4o", **kw):
    return {"model": model, "messages": [{"role": "user", "content": "say hi"}], **kw}


def models_file(tmp_path, monkeypatch, models, **extra):
    p = tmp_path / "gw.json"
    p.write_text(json.dumps({"models": models, **extra}))
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_CONFIG", str(p))


def single(monkeypatch, u, key=PROVIDER_KEY):
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_URL", u.url)
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_KEY", key)


# -- proxy and trace --------------------------------------------------------------------------------------
def test_proxy_forwards_with_the_provider_key_and_records_a_trace(w, up, monkeypatch):
    u = up()
    single(monkeypatch, u)
    r = w.post(chat(), **{"x-openlogfire-user": "alice"})
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "Hello"
    path, auth, body = u.seen[0]
    assert path == "/v1/chat/completions" and auth == f"Bearer {PROVIDER_KEY}" and w.tok not in json.dumps(u.seen)
    t = w.traces()
    assert len(t) == 1 and t[0].tokens_in == 7 and t[0].tokens_out == 3 and t[0].service_name == "llm-gateway" and t[0].user_id == "alice"
    sp = w.srv.store.get_trace(w.pid, t[0].trace_id)[0]
    content = w.srv.store.get_span_content(w.pid, sp.trace_id, sp.span_id) or ""
    assert "say hi" in content and "Hello" in content and sp.model == "gpt-4o"
    assert t[0].cost == pytest.approx((7 * 2.5 + 3 * 10) / 1e6)  # built-in price table


def test_auth_and_tenancy(w, up, monkeypatch):
    single(monkeypatch, up())
    assert w.c.post(w.base + "/chat/completions", json=chat()).status_code in (401, 303)
    assert w.post(chat(), tok=w.read).status_code in (401, 403)
    assert w.post(chat(), tok=w.tok_b).status_code == 404  # beta's token on acme's path
    assert w.traces() == []


def test_not_configured_and_bad_requests(w, up, monkeypatch):
    assert w.post(chat()).status_code == 503
    single(monkeypatch, up())
    assert w.post({"messages": []}).status_code == 400
    assert w.post({"model": "x"}).status_code == 400
    assert w.c.post(w.base + "/chat/completions", content=b"{", headers={"authorization": f"Bearer {w.tok}", "content-type": "application/json"}).status_code == 400


def test_aliases_rewrite_the_model_and_unknown_models_are_404(w, up, monkeypatch, tmp_path):
    u = up()
    models_file(tmp_path, monkeypatch, [{"name": "fast", "url": u.url, "key": "k1", "model": "real-mini"}])
    assert w.post(chat("fast")).status_code == 200 and u.seen[0][2]["model"] == "real-mini" and u.seen[0][1] == "Bearer k1"
    r = w.post(chat("nope"))
    assert r.status_code == 404 and "not configured" in r.json()["error"]["message"]


def test_key_from_env_var_and_custom_price(w, up, monkeypatch, tmp_path):
    u = up()
    monkeypatch.setenv("MY_PROVIDER_KEY", "from-env")
    models_file(tmp_path, monkeypatch, [{"name": "cheap", "url": u.url, "key_env": "MY_PROVIDER_KEY", "price": [1.0, 2.0]}])
    assert w.post(chat("cheap")).status_code == 200 and u.seen[0][1] == "Bearer from-env"
    assert w.traces()[0].cost == pytest.approx((7 * 1.0 + 3 * 2.0) / 1e6)


# -- balancing, retries, fallbacks -------------------------------------------------------------------------
def test_retry_next_deployment_and_cooldown(w, up, monkeypatch, tmp_path):
    bad, good = up(500), up()
    models_file(tmp_path, monkeypatch, [{"name": "m", "url": bad.url}, {"name": "m", "url": good.url}], retries=1, cooldown_s=300)
    for _ in range(4):
        assert w.post(chat("m")).status_code == 200
    assert len(bad.seen) == 1 and len(good.seen) == 4  # the failing deployment is skipped while it cools down


def test_round_robin_spreads_load(w, up, monkeypatch, tmp_path):
    a, b = up(), up()
    models_file(tmp_path, monkeypatch, [{"name": "m", "url": a.url}, {"name": "m", "url": b.url}])
    for _ in range(6):
        w.post(chat("m"))
    assert len(a.seen) == 3 and len(b.seen) == 3


def test_fallback_model(w, up, monkeypatch, tmp_path):
    bad, good = up(503), up()
    models_file(tmp_path, monkeypatch, [{"name": "main", "url": bad.url, "fallbacks": ["backup"]}, {"name": "backup", "url": good.url}], retries=0)
    r = w.post(chat("main"))
    assert r.status_code == 200 and len(bad.seen) == 1 and good.seen[0][2]["model"] == "backup"


def test_client_errors_are_relayed_not_retried(w, up, monkeypatch, tmp_path):
    bad, good = up(400), up()
    models_file(tmp_path, monkeypatch, [{"name": "m", "url": bad.url}, {"name": "m", "url": good.url}])
    r = w.post(chat("m"))
    assert r.status_code == 400 and r.json()["error"]["message"] == "boom 400" and len(bad.seen) + len(good.seen) == 1
    assert w.traces()[0].error_count == 1


def test_unreachable_provider_is_502_and_traced_as_error(w, monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_URL", "http://127.0.0.1:9/v1")
    r = w.post(chat())
    assert r.status_code == 502 and "could not be reached" in r.json()["error"]["message"]
    assert w.traces()[0].error_count == 1


def test_provider_url_is_ssrf_guarded(w, monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_URL", "http://169.254.169.254/v1")
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_KEY", PROVIDER_KEY)
    r = w.post(chat())
    assert r.status_code == 502 and PROVIDER_KEY not in r.text


# -- limits, cache ----------------------------------------------------------------------------------------
def test_rate_limit_per_project(w, up, monkeypatch):
    single(monkeypatch, up())
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_RPM", "2")
    assert [w.post(chat()).status_code for _ in range(3)] == [200, 200, 429]
    assert int(w.post(chat()).headers["retry-after"]) >= 1


def test_daily_budget_stops_spending(w, up, monkeypatch):
    single(monkeypatch, up())
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_DAILY_BUDGET_USD", "0.00001")
    assert w.post(chat()).status_code == 200  # (7*2.5 + 3*10) / 1e6 = 0.0000475 > the budget
    r = w.post(chat())
    assert r.status_code == 429 and "budget" in r.json()["error"]["message"]


def test_cache_answers_repeats_without_calling_the_provider(w, up, monkeypatch):
    u = up()
    single(monkeypatch, u)
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_CACHE_TTL_S", "60")
    first, second = w.post(chat()), w.post(chat())
    assert "x-openlogfire-cache" not in first.headers and second.headers["x-openlogfire-cache"] == "hit"
    assert len(u.seen) == 1 and first.json() == second.json()
    assert sorted(t.cost for t in w.traces()) == [0.0, pytest.approx((7 * 2.5 + 3 * 10) / 1e6)]  # the hit is traced but free
    assert w.post(chat(temperature=1)).status_code == 200 and len(u.seen) == 2


# -- streaming, embeddings, models, trace context ------------------------------------------------------------
def test_streaming_is_relayed_and_recorded(w, up, monkeypatch):
    single(monkeypatch, up())
    r = w.post(chat(stream=True))
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.text.count("data:") == 4 and "[DONE]" in r.text
    t = w.traces()
    assert t[0].tokens_in == 7 and t[0].tokens_out == 3
    sp = w.srv.store.get_trace(w.pid, t[0].trace_id)[0]
    assert "Hello" in (w.srv.store.get_span_content(w.pid, sp.trace_id, sp.span_id) or "")


def test_embeddings_and_models(w, up, monkeypatch, tmp_path):
    u = up()
    models_file(tmp_path, monkeypatch, [{"name": "embed-small", "url": u.url}, {"name": "fast", "url": u.url}])
    r = w.post({"model": "embed-small", "input": "hello"}, path="/embeddings")
    assert r.status_code == 200 and u.seen[0][0] == "/v1/embeddings" and r.json()["data"][0]["embedding"]
    m = w.c.get(w.base + "/models", headers={"authorization": f"Bearer {w.tok}"}).json()
    assert [x["id"] for x in m["data"]] == ["embed-small", "fast"]


def test_traceparent_joins_the_callers_trace(w, up, monkeypatch):
    single(monkeypatch, up())
    tid, sid = "ab" * 16, "cd" * 8
    assert w.post(chat(), traceparent=f"00-{tid}-{sid}-01").status_code == 200
    t = w.traces()
    assert t[0].trace_id.hex() == tid
    assert w.srv.store.get_trace(w.pid, t[0].trace_id)[0].parent_span_id.hex() == sid


# -- health check ------------------------------------------------------------------------------------------
def webhook(w):
    return alerts.create_webhook(w.srv.store, w.pid, "ops", "http://127.0.0.1:9/hook")


def events(w):
    return [d["event"] for d in alerts.deliveries(w.srv.store, w.pid)]


def test_health_failure_and_recovery_notify_webhooks(w, up, monkeypatch, tmp_path):
    healthy, flaky = up(), up(500)
    single(monkeypatch, healthy)
    webhook(w)
    assert w.post(chat()).status_code == 200  # a project that has used the gateway is the one notified
    models_file(tmp_path, monkeypatch, [{"name": "m", "url": flaky.url}])
    assert gateway.check_health(w.srv.store)[0]["ok"] is False
    assert events(w) == ["gateway.unhealthy"]
    flaky.status = 200
    assert gateway.check_health(w.srv.store)[0]["ok"] is True
    assert events(w)[0] == "gateway.recovered"
    assert [r["ok"] for r in gateway.health_rows(w.srv.store)] == [1, 0]


def test_health_is_quiet_when_all_is_well_unless_asked(w, up, monkeypatch, tmp_path):
    u = up()
    single(monkeypatch, u)
    webhook(w)
    w.post(chat())
    models_file(tmp_path, monkeypatch, [{"name": "m", "url": u.url}])
    gateway.check_health(w.srv.store)
    assert events(w) == []
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_HEALTH_NOTIFY", "always")
    gateway.check_health(w.srv.store)
    assert events(w) == ["gateway.healthy"]


def test_scheduler_runs_the_health_check_once_a_day(w, up, monkeypatch, tmp_path):
    u = up()
    models_file(tmp_path, monkeypatch, [{"name": "m", "url": u.url}])
    s = Scheduler(w.srv.store, lambda: None)
    now = time.time()
    s.tick(now)
    s.tick(now + 3600)
    assert len(u.seen) == 1  # second tick: checked less than 24h ago
    s.tick(now + 25 * 3600)
    assert len(u.seen) == 2
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_HEALTH_HOURS", "0")
    s.tick(now + 90 * 3600)
    assert len(u.seen) == 2


def test_probe_never_leaks_the_provider_key(w, up, monkeypatch, tmp_path):
    u = up(401)
    models_file(tmp_path, monkeypatch, [{"name": "m", "url": u.url, "key": PROVIDER_KEY}])
    rows = gateway.check_health(w.srv.store)
    assert rows[0]["ok"] is False and PROVIDER_KEY not in json.dumps(rows) and PROVIDER_KEY not in json.dumps(gateway.health_rows(w.srv.store))


# -- page and API ------------------------------------------------------------------------------------------
def test_health_api_page_and_check_now_permissions(w, up, monkeypatch, tmp_path):
    u = up()
    models_file(tmp_path, monkeypatch, [{"name": "m", "url": u.url}])
    a, m, b = w.srv.login("a@x.io"), w.srv.login("m@x.io"), w.srv.login("b@x.io")
    url = "/o/acme/p/app/api/gateway/health"
    assert a.post(url + "/check", json={}).status_code == 200 and len(u.seen) == 1
    assert m.post(url + "/check", json={}).status_code == 403
    assert b.get(url).status_code == 404  # another tenant
    assert "@" in a.get(url).json()[0]["target"] and "@" not in m.get(url).json()[0]["target"]  # hosts are for admins
    page = a.get("/o/acme/p/app/gateway")
    assert page.status_code == 200 and "LLM gateway" in page.text and "Check now" in page.text and "m@127.0.0.1" in page.text
    assert "Check now" not in m.get("/o/acme/p/app/gateway").text
    tok = csrf_of(page.text)
    assert a.post("/o/acme/p/app/gateway/check", data={"csrf": "bad"}).status_code == 403
    assert a.post("/o/acme/p/app/gateway/check", data={"csrf": tok}).status_code == 303 and len(u.seen) == 2
