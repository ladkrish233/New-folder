"""LLM-as-judge evals. The judge is a local FAKE OpenAI-compatible server: nothing here talks to a real provider."""

import http.server
import json
import logging
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, csrf_of
from traceviewer import datasets, evals, tenancy
from traceviewer.jobs import BadJob, JobRunner
from traceviewer.models import Span
from traceviewer.scheduler import Scheduler
from traceviewer.store import Store

SECRET = "sk-test-SECRET-KEY-123"
OLD = time.time_ns() - 3600 * 10**9


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


class Judge(http.server.BaseHTTPRequestHandler):
    seen: list = []
    reply = "0.8"
    status = 200

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        type(self).seen.append((self.path, self.headers.get("authorization"), body))
        self.send_response(type(self).status)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"choices": [{"message": {"role": "assistant", "content": type(self).reply}}]}).encode())

    def log_message(self, *a):
        pass


@pytest.fixture
def judge(monkeypatch):
    Judge.seen, Judge.reply, Judge.status = [], "0.8", 200
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Judge)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    monkeypatch.setenv("OPENLOGFIRE_JUDGE_URL", f"http://127.0.0.1:{s.server_address[1]}/v1")
    monkeypatch.setenv("OPENLOGFIRE_JUDGE_KEY", SECRET)
    monkeypatch.setenv("OPENLOGFIRE_JUDGE_MODEL", "fake-judge")
    yield
    s.shutdown()


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "t.db") as st:
        yield st


def trace(i, pid=1, inp="2+2?", out="4", start=OLD, store=None):
    sp = Span(trace_id=i.to_bytes(16, "big"), span_id=i.to_bytes(8, "big"), name="agent", start_ns=start + i, end_ns=start + i + 10**6,
              service_name="svc", attributes="{}", content=json.dumps({"input": inp, "output": out}))
    store.upsert_spans(pid, [sp])
    return i.to_bytes(16, "big")


def new_eval(store, pid=1, **kw):
    ev = evals.create(store, pid, {"name": "helpful", "judge_prompt": "Q: {{input}}\nA: {{output}}", "score_type": "numeric", **kw})
    with store.catalog() as c:
        c.execute("UPDATE evals SET cursor_ns = 0 WHERE id = ?", (ev["id"],))  # judge the seeded (old) traces
    return ev


def run(store, params, pid=1, tmp=None):
    out = str(Path(tmp or "/tmp") / "o.json")
    evals.run(store, pid, evals.validate_run(params), out, lambda n: None)
    return json.load(open(out))


def test_judge_config_env_per_project_and_key_file(store, monkeypatch, tmp_path):
    assert evals.judge_config(store, 1) is None
    monkeypatch.setenv("OPENLOGFIRE_JUDGE_URL", "http://h/v1")
    assert evals.judge_config(store, 1)["url"] == "http://h/v1/chat/completions"
    monkeypatch.setenv("OPENLOGFIRE_JUDGE_URL__DEFAULT", "http://p/v1/chat/completions")
    assert evals.judge_config(store, 1)["url"] == "http://p/v1/chat/completions"  # project 1 is `default`
    kf = tmp_path / "key"
    kf.write_text("filekey\n")
    monkeypatch.setenv("OPENLOGFIRE_JUDGE_KEY_FILE", str(kf))
    assert evals.judge_config(store, 1)["key"] == "filekey"


def test_create_validation(store):
    base = {"name": "e", "judge_prompt": "{{output}}", "score_type": "numeric"}
    for bad in ({"judge_prompt": "no vars"}, {"score_type": "x"}, {"sample_rate": 0}, {"sample_rate": 2}, {"filter": {"bad": 1}}, {"name": ""}):
        with pytest.raises(evals.EvalError):
            evals.create(store, 1, {**base, **bad})
    evals.create(store, 1, base)
    with pytest.raises(evals.EvalError):
        evals.create(store, 1, base)  # duplicate name


def test_new_traces_are_judged_once_and_scores_carry_source_eval(store, judge, tmp_path):
    t = trace(1, store=store)
    ev = new_eval(store)
    assert run(store, {"eval_id": ev["id"]}, tmp=tmp_path) == {"scored": 1, "skipped": 0, "errors": 0, "last_error": None}
    path, auth, body = Judge.seen[0]
    assert path == "/v1/chat/completions" and auth == f"Bearer {SECRET}" and body["model"] == "fake-judge"
    assert body["messages"][1]["content"] == "Q: 2+2?\nA: 4"
    [s] = store.list_scores(1, t)
    assert (s["name"], s["source"], s["value"], s["author"], s["data_type"]) == ("helpful", "eval", 0.8, "eval:helpful", "numeric")
    assert run(store, {"eval_id": ev["id"]}, tmp=tmp_path)["scored"] == 0  # cursor moved past it
    trace(2, store=store)
    assert run(store, {"eval_id": ev["id"]}, tmp=tmp_path)["scored"] == 1


def test_recent_traces_wait_to_settle_and_filter_and_sampling(store, judge, tmp_path, monkeypatch):
    trace(1, store=store, start=time.time_ns())  # still arriving
    ev = new_eval(store)
    assert run(store, {"eval_id": ev["id"]}, tmp=tmp_path)["scored"] == 0
    ev2 = evals.create(store, 1, {"name": "f", "judge_prompt": "{{output}}", "score_type": "numeric", "filter": {"service": "other"}})
    with store.catalog() as c:
        c.execute("UPDATE evals SET cursor_ns = 0 WHERE id = ?", (ev2["id"],))
    trace(5, store=store)
    assert run(store, {"eval_id": ev2["id"]}, tmp=tmp_path)["scored"] == 0
    ev3 = evals.create(store, 1, {"name": "s", "judge_prompt": "{{output}}", "score_type": "numeric", "sample_rate": 0.1})
    with store.catalog() as c:
        c.execute("UPDATE evals SET cursor_ns = 0 WHERE id = ?", (ev3["id"],))
    monkeypatch.setattr("random.random", lambda: 0.99)
    assert run(store, {"eval_id": ev3["id"]}, tmp=tmp_path)["scored"] == 0 and Judge.seen == []


@pytest.mark.parametrize("stype,reply,want", [("boolean", "True.", (1.0, None)), ("boolean", "no", (0.0, None)), ("categorical", "  'Good'\nbecause", (None, "Good")),
                                              ("numeric", "Score: 0.35 out of 1", (0.35, None))])
def test_verdict_parsing(stype, reply, want):
    v = evals.parse_verdict(stype, reply)
    assert (None if v["value"] is None else float(v["value"]), v["label"]) == want


def test_unparseable_replies(store, judge, tmp_path):
    for stype, reply in (("numeric", "great"), ("boolean", "maybe"), ("categorical", "  ")):
        with pytest.raises(evals.EvalError):
            evals.parse_verdict(stype, reply)


def test_dataset_run_scores_item_traces_and_skips_dead_ones(store, judge, tmp_path):
    t = trace(1, store=store, out="the answer")
    ds = datasets.create(store, 1, "d")
    datasets.add_item(store, 1, ds["id"], t, None)
    datasets.add_item(store, 1, ds["id"], None, None, "free input", "free output")  # no trace to attach a score to
    ev = new_eval(store)
    r = run(store, {"eval_id": ev["id"], "dataset_id": ds["id"]}, tmp=tmp_path)
    assert (r["scored"], r["skipped"]) == (1, 1)
    assert store.list_scores(1, t)[0]["source"] == "eval"
    with pytest.raises(BadJob):
        run(store, {"eval_id": ev["id"], "dataset_id": 999}, tmp=tmp_path)


def test_judge_failures_keep_the_cursor_and_never_leak_the_key(store, judge, tmp_path, caplog):
    trace(1, store=store)
    ev = new_eval(store)
    Judge.status = 500
    caplog.set_level(logging.DEBUG)
    with pytest.raises(BadJob) as e:
        run(store, {"eval_id": ev["id"]}, tmp=tmp_path)
    assert "HTTP 500" in str(e.value) and SECRET not in str(e.value)
    assert evals.get(store, 1, ev["id"])["cursor_ns"] == 0
    Judge.status = 200
    assert run(store, {"eval_id": ev["id"]}, tmp=tmp_path)["scored"] == 1  # retried
    assert SECRET not in caplog.text and SECRET not in json.dumps(evals.list_all(store, 1))


def test_judge_url_ssrf_guard(store, monkeypatch, tmp_path):
    trace(1, store=store)
    ev = new_eval(store)
    monkeypatch.setenv("OPENLOGFIRE_JUDGE_URL", "http://169.254.169.254/latest/meta-data")
    monkeypatch.setenv("OPENLOGFIRE_JUDGE_KEY", SECRET)
    with pytest.raises(BadJob) as e:
        run(store, {"eval_id": ev["id"]}, tmp=tmp_path)
    assert "refused" in str(e.value) and SECRET not in str(e.value)
    monkeypatch.setenv("OPENLOGFIRE_JUDGE_URL", "http://localhost:9/v1")
    monkeypatch.setenv("OPENLOGFIRE_OUTBOUND_ALLOW", "judge.internal")  # allowlist: only that host
    with pytest.raises(BadJob) as e:
        run(store, {"eval_id": ev["id"]}, tmp=tmp_path)
    assert "ALLOW" in str(e.value)


def test_no_judge_configured_fails_clearly(store, tmp_path):
    ev = new_eval(store)
    with pytest.raises(BadJob, match="OPENLOGFIRE_JUDGE_URL"):
        run(store, {"eval_id": ev["id"]}, tmp=tmp_path)


def test_foreign_eval_is_not_found(store, judge, tmp_path):
    ev = new_eval(store, pid=1)
    with pytest.raises(BadJob, match="not found"):
        run(store, {"eval_id": ev["id"]}, pid=2, tmp=tmp_path)
    assert evals.get(store, 2, ev["id"]) is None and not evals.delete(store, 2, ev["id"])
    assert evals.set_enabled(store, 2, ev["id"], False) is None


def test_scheduler_submits_runs_once_and_backs_off_after_failure(store, judge):
    trace(1, store=store)
    new_eval(store)
    jobs = JobRunner(store)
    s = Scheduler(store, lambda: jobs)
    assert s.sweep_evals(time.time()) == 1
    deadline = time.time() + 10
    while time.time() < deadline and jobs.list(1)[0]["status"] in ("queued", "running"):
        time.sleep(0.05)
    assert jobs.list(1)[0]["status"] == "done" and len(Judge.seen) == 1
    trace(2, store=store)
    Judge.status = 500
    assert s.sweep_evals(time.time()) == 1
    while time.time() < deadline and jobs.list(1)[0]["status"] in ("queued", "running"):
        time.sleep(0.05)
    assert jobs.list(1)[0]["status"] == "error"
    assert s.sweep_evals(time.time()) == 0  # waits EVAL_RETRY_S after a failure
    jobs.shutdown()


# -- HTTP --------------------------------------------------------------------------------------------------

def test_api_and_ui_roles_isolation_and_job_run(tmp_path, judge):
    s = Server(tmp_path)
    s.user("a@x.io", "acme")
    s.user("b@x.io", "beta")
    s.user("m@x.io", "acme", "member")
    pid = s.project("acme", "app")
    s.project("beta", "app")
    a, b, m = s.login("a@x.io"), s.login("b@x.io"), s.login("m@x.io")
    base = "/o/acme/p/app"
    body = {"name": "helpful", "judge_prompt": "{{input}} {{output}}", "score_type": "numeric"}
    J = lambda c, method, url, js=None: c.request(method, url, content=json.dumps(js) if js is not None else None, headers={"content-type": "application/json"})  # noqa: E731
    assert J(m, "POST", base + "/api/evals", body).status_code == 403
    r = J(a, "POST", base + "/api/evals", body)
    assert r.status_code == 201
    eid = r.json()["id"]
    listing = a.get(base + "/api/evals").json()
    assert listing["judge_configured"] is True and SECRET not in json.dumps(listing)
    for method, url, js in [("GET", base + "/api/evals", None), ("PATCH", base + f"/api/evals/{eid}", {"enabled": False}), ("DELETE", base + f"/api/evals/{eid}", None)]:
        assert J(b, method, url, js).status_code == 404
    assert J(b, "PATCH", f"/o/beta/p/app/api/evals/{eid}", {"enabled": False}).status_code == 404  # same id, other project
    # on demand over a dataset through the jobs API
    t = trace(1, pid=pid, store=s.store)
    ds = datasets.create(s.store, pid, "d")
    datasets.add_item(s.store, pid, ds["id"], t, None)
    job = J(a, "POST", base + "/api/jobs", {"kind": "run_eval", "params": {"eval_id": eid, "dataset_id": ds["id"]}}).json()
    deadline = time.time() + 10
    while time.time() < deadline and a.get(base + f"/api/jobs/{job['id']}").json()["status"] in ("queued", "running"):
        time.sleep(0.05)
    assert a.get(base + f"/api/jobs/{job['id']}").json()["status"] == "done"
    assert a.get(base + f"/api/jobs/{job['id']}/result").json()["scored"] == 1
    assert a.get(base + f"/api/traces/{t.hex()}/scores").json()[0]["source"] == "eval"
    # UI
    page = a.get(base + "/evals")
    assert page.status_code == 200 and "helpful" in page.text and SECRET not in page.text
    tok = csrf_of(page.text)
    assert a.post(base + f"/evals/{eid}/toggle", data={"csrf": "bad", "enabled": "0"}).status_code == 403
    assert a.post(base + f"/evals/{eid}/toggle", data={"csrf": tok, "enabled": "0"}).status_code == 303
    assert m.post(base + "/evals", data={"csrf": csrf_of(m.get(base + "/evals").text), **body}).status_code == 403
    assert b.get(base + "/evals").status_code == 404
    assert a.post(base + f"/evals/{eid}/delete", data={"csrf": tok}).status_code == 303
