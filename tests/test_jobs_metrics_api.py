"""HTTP seam for the metrics rollups and the job queue, including authorization (IDOR)."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, span
from traceviewer import tenancy


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture
def world(tmp_path):
    s = Server(tmp_path)
    s.user("alice@a.test", "acme")
    s.user("bob@b.test", "bravo")
    s.pa, s.pb = s.project("acme", "alpha"), s.project("bravo", "beta")
    now = int(time.time() * 1e9)
    for pid, n in ((s.pa, 3), (s.pb, 1)):
        spans = [span(i, trace=i) for i in range(1, n + 1)]
        for sp_ in spans:
            sp_.start_ns, sp_.end_ns, sp_.tokens_in, sp_.model = now - i_ns(sp_), now - i_ns(sp_) + 10**9, 10, "m"
        s.store.upsert_spans(pid, spans)
    s.ra = s.acc.create_token(s.pa, "read")[1]
    s.rb = s.acc.create_token(s.pb, "read")[1]
    s.wa = s.acc.create_token(s.pa, "write")[1]
    yield s
    s.app.state.ingest.stop()


def i_ns(sp_):
    return int.from_bytes(sp_.span_id, "big") * 10**9


def wait(c, url, secs=10):
    end = time.time() + secs
    while time.time() < end:
        j = c.get(url).json()
        if j["status"] in ("done", "error"):
            return j
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_metrics_series_from_rollups(world):
    c = world.client()
    r = c.get("/api/metrics", params={"token": world.ra, "group_by": "model", "interval": "day"})
    assert r.status_code == 200
    body = r.json()
    assert body["group_by"] == ["model"] and len(body["latency_edges_ms"]) == 11
    assert sum(p["spans"] for p in body["series"]) == 3 and sum(p["tokens_in"] for p in body["series"]) == 30
    assert all(p["group"] == {"model": "m"} for p in body["series"])
    other = c.get("/api/metrics", params={"token": world.rb}).json()
    assert sum(p["spans"] for p in other["series"]) == 1  # project isolation


def test_metrics_validates_input(world):
    c = world.client()
    for q in ({"group_by": "nope"}, {"interval": "week"}, {"from": "yesterday"}, {"from": "100", "to": "50"},
              {"from": "0", "to": "99999999999", "interval": "hour"}):
        assert c.get("/api/metrics", params={"token": world.ra, **q}).status_code == 422, q
    assert world.client().get("/api/metrics").status_code == 401


def test_metrics_path_scoped_for_members_only(world):
    alice = world.login("alice@a.test")
    assert alice.get("/o/acme/p/alpha/api/metrics").status_code == 200
    assert alice.get("/o/bravo/p/beta/api/metrics").status_code == 404  # not a member
    assert alice.get("/o/acme/p/beta/api/metrics").status_code == 404


def test_cursor_pagination_over_http(world):
    c = world.client()
    p1 = c.get("/api/traces", params={"token": world.ra, "limit": 2}).json()
    assert len(p1["items"]) == 2 and p1["next_cursor"] and p1["total"] is None
    p2 = c.get("/api/traces", params={"token": world.ra, "limit": 2, "cursor": p1["next_cursor"]}).json()
    assert len(p2["items"]) == 1 and p2["next_cursor"] is None
    assert c.get("/api/traces", params={"token": world.ra, "cursor": "junk"}).status_code == 422


def test_job_lifecycle_download_and_isolation(world):
    c = world.client()
    h = {"content-type": "application/json"}
    job = {"kind": "export_traces", "params": {"format": "csv"}}
    assert c.post("/api/jobs", params={"token": world.ra}, json=job).status_code == 403  # a read token may not start jobs
    r = c.post("/api/jobs", headers={"Authorization": f"Bearer {world.wa}"}, json=job)
    assert r.status_code == 202, r.text
    jid = r.json()["id"]
    done = wait(c, f"/api/jobs/{jid}?token={world.ra}")
    assert done["status"] == "done" and done["progress"] == 3 and done["result_ready"]
    csv = c.get(f"/api/jobs/{jid}/result", params={"token": world.ra})
    assert csv.status_code == 200 and len(csv.text.strip().splitlines()) == 4
    # another project's token: same job id is a 404 for status, result and in its list
    assert c.get(f"/api/jobs/{jid}", params={"token": world.rb}).status_code == 404
    assert c.get(f"/api/jobs/{jid}/result", params={"token": world.rb}).status_code == 404
    assert c.get("/api/jobs", params={"token": world.rb}).json() == []
    assert [j["id"] for j in c.get("/api/jobs", params={"token": world.ra}).json()] == [jid]
    # no credentials / not a member of the org
    assert c.get(f"/api/jobs/{jid}").status_code == 401
    assert c.post("/api/jobs", json={"kind": "export_traces"}).status_code == 401
    bob = world.login("bob@b.test")
    assert bob.get(f"/o/acme/p/alpha/api/jobs/{jid}").status_code == 404
    assert bob.post("/o/acme/p/alpha/api/jobs", json={"kind": "export_traces"}).status_code == 404
    assert world.login("alice@a.test").get(f"/o/acme/p/alpha/api/jobs/{jid}").status_code == 200
    assert h  # silence unused


def test_job_request_validation(world):
    c = world.client()
    t = {"headers": {"Authorization": f"Bearer {world.wa}"}}
    assert c.post("/api/jobs", **t, json={"kind": "nope"}).status_code == 422
    assert c.post("/api/jobs", **t, json={"kind": "export_traces", "params": {"format": "xml"}}).status_code == 422
    assert c.post("/api/jobs", content=b"kind=export_traces", headers={**t["headers"], "content-type": "application/x-www-form-urlencoded"}).status_code == 415
    assert c.post("/api/jobs", content=b"{", headers={**t["headers"], "content-type": "application/json"}).status_code == 400
    assert c.get("/api/jobs/not-a-job/result", params={"token": world.ra}).status_code == 404
