"""Outbound-request guard (SSRF): used by judge calls, webhooks and OIDC."""

import http.server
import threading

import pytest

from traceviewer import netguard


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest/meta-data", "http://[fe80::1]/", "http://0.0.0.0/",
                                 "http://[::ffff:169.254.169.254]/", "file:///etc/passwd", "ftp://example.com/", "http://user:pw@127.0.0.1/",
                                 "http://100.100.100.200/", "http://[fd00:ec2::254]/"])
def test_blocked_by_default(url):
    with pytest.raises(netguard.Blocked):
        netguard.check_url(url)


def test_loopback_allowed_by_default_but_not_with_block_private(monkeypatch):
    netguard.check_url("http://127.0.0.1:9/")
    monkeypatch.setenv("OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE", "1")
    for u in ("http://127.0.0.1/", "http://10.1.2.3/", "http://192.168.0.5/"):
        with pytest.raises(netguard.Blocked):
            netguard.check_url(u)


def test_allowlist_restricts_hosts(monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_OUTBOUND_ALLOW", "127.0.0.1, *.example.org")
    netguard.check_url("http://127.0.0.1:1/")
    with pytest.raises(netguard.Blocked):
        netguard.check_url("http://localhost:1/")
    with pytest.raises(netguard.Blocked):
        netguard.check_url("http://evilexample.org/")


class _H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path == "/redir":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/")
            self.end_headers()
            return
        n = int(self.headers["content-length"])
        body = self.rfile.read(n)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body[::-1])

    def log_message(self, *a):
        pass


@pytest.fixture
def srv():
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()


def test_post_roundtrip_and_redirects_are_not_followed(srv):
    status, body = netguard.request(srv + "/x", b"abc")
    assert (status, body) == (200, b"cba")
    status, _ = netguard.request(srv + "/redir", b"abc")
    assert status == 302  # surfaced, never followed to the metadata address


def test_request_refuses_blocked_target():
    with pytest.raises(netguard.Blocked):
        netguard.request("http://169.254.169.254/", b"x")
