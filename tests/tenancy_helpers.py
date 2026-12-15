"""Shared helpers for the tenancy tests (imported, not a conftest, to leave existing fixtures alone)."""

import json
import re

from fastapi.testclient import TestClient

from traceviewer.app import create_app
from traceviewer.config import Config
from traceviewer.models import Span
from traceviewer.store import Store


def span(n: int, trace: int = 1, parent: int | None = None, content: str | None = None, session: str | None = None) -> Span:
    return Span(trace_id=trace.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"),
                parent_span_id=parent.to_bytes(8, "big") if parent else None, name=f"span-{n}", kind=1,
                start_ns=1_000_000_000 + n, end_ns=2_000_000_000 + n, status=0, service_name="svc",
                session_id=session, attributes="{}", resource="{}", content=content, received_at=1)


def tid(n: int = 1) -> str:
    return n.to_bytes(16, "big").hex()


def sid(n: int) -> str:
    return n.to_bytes(8, "big").hex()


def otlp(trace: int = 1, spanid: int = 1, name: str = "op") -> dict:
    return {"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "svc"}}]},
            "scopeSpans": [{"scope": {"name": "t"}, "spans": [{"traceId": tid(trace), "spanId": sid(spanid), "name": name, "kind": 1,
            "startTimeUnixNano": "1000000000", "endTimeUnixNano": "2000000000", "status": {}}]}]}]}


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([0-9a-f]+)"', html)
    assert m, "no csrf field in page"
    return m.group(1)


class Server:
    """A server-mode (or local) app over a temp database plus helpers to act as different users."""

    def __init__(self, tmp_path, auth=True, **cfg):
        self.db = str(tmp_path / "t.db")
        self.config = Config(db_path=self.db, auth=auth, secret_key="test-secret", **cfg)
        self.app = create_app(self.config)
        self.acc = self.app.state.auth.accounts
        self.store = Store(self.db)

    def client(self, **kw) -> TestClient:
        return TestClient(self.app, follow_redirects=False, **kw)

    def user(self, email: str, org: str | None = None, role: str = "owner", password: str = "correct horse battery"):
        """Create a user (owner of a new org named `org`, or a member of an existing org slug)."""
        uid = self.acc.create_user(email, password)
        if org and role == "owner" and self.acc.org_by_slug(org) is None:
            self.acc.create_org(org, uid)
        elif org:
            self.acc.add_member(self.acc.org_by_slug(org)["id"], uid, role)
        return uid

    def login(self, email: str, password: str = "correct horse battery", api_csrf: bool = True) -> TestClient:
        """Sign in. With ``api_csrf`` the client sends X-CSRF-Token on JSON writes, as the page's JS does."""
        c = self.client()
        page = c.get("/login")
        r = c.post("/login", data={"email": email, "password": password, "csrf": csrf_of(page.text)})
        assert r.status_code == 303, r.text
        if api_csrf:
            tok = csrf_of(c.get("/account").text)

            def add(req):
                if req.method not in ("GET", "HEAD") and ("/api" in req.url.path or "/gateway/" in req.url.path) and "x-csrf-token" not in req.headers:
                    req.headers["X-CSRF-Token"] = tok

            c.event_hooks["request"].append(add)
        return c

    def project(self, org_slug: str, name: str) -> int:
        return self.acc.create_project(self.acc.org_by_slug(org_slug)["id"], name)["id"]

    def post(self, c: TestClient, url: str, page_url: str, **data):
        """POST a form the way a browser would: fetch a page for its CSRF token first."""
        tok = csrf_of(c.get(page_url).text)
        return c.post(url, data={"csrf": tok, **data})

    def ingest(self, token: str | None, payload: dict | None = None, headers: dict | None = None):
        h = {"content-type": "application/json", **(headers or {})}
        if token:
            h["authorization"] = f"Bearer {token}"
        r = self.client().post("/v1/traces", content=json.dumps(payload or otlp()), headers=h)
        self.app.state.ingest.flush()
        return r
