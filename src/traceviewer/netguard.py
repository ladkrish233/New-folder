"""SSRF guard for every request the viewer makes on someone's behalf (judge endpoint, webhooks, OIDC).

Always blocked: non-http(s) schemes, URLs with credentials, and link-local / cloud-metadata / unspecified /
multicast addresses (checked on every address the host resolves to, at connect time, so DNS rebinding cannot swap
one in). Redirects are never followed. Policy from the environment, read per call:
  OPENLOGFIRE_OUTBOUND_ALLOW         comma list of hosts (``*.example.org`` allowed): only these may be called
  OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE 1 = also block loopback and private ranges
Loopback/private stay allowed by default so a self-hosted model server works.
"""

from __future__ import annotations

import fnmatch
import http.client
import ipaddress
import os
import socket
import urllib.error
import urllib.request
from urllib.parse import urlsplit

_METADATA = [ipaddress.ip_address(a) for a in ("100.100.100.200", "fd00:ec2::254")]  # alibaba, aws ipv6


class Blocked(ValueError):
    """The URL is not allowed by the outbound policy (message is safe to show to an admin)."""


def _allow() -> list[str]:
    return [h.strip().lower() for h in os.environ.get("OPENLOGFIRE_OUTBOUND_ALLOW", "").split(",") if h.strip()]


def _bad_ip(ip) -> str | None:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip in _METADATA:
        return "link-local, metadata, unspecified and multicast addresses are blocked"
    if os.environ.get("OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE", "").lower() in ("1", "true", "yes", "on") and (ip.is_private or ip.is_loopback):
        return "private and loopback addresses are blocked (OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE)"
    return None


def _resolve(host: str, port: int) -> list[str]:
    try:
        return sorted({i[4][0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})
    except socket.gaierror:
        raise Blocked(f"cannot resolve host {host!r}") from None


def check_host(host: str, port: int) -> list[str]:
    allow = _allow()
    if allow and not any(fnmatch.fnmatchcase(host.lower(), a) for a in allow):
        raise Blocked(f"host {host!r} is not in OPENLOGFIRE_OUTBOUND_ALLOW")
    ips = _resolve(host, port)
    for a in ips:
        why = _bad_ip(ipaddress.ip_address(a.split("%")[0]))
        if why:
            raise Blocked(f"{host}: {why}")
    return ips


def check_url(url: str) -> str:
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise Blocked("URL must be http(s) with a host")
    if u.username or u.password:
        raise Blocked("credentials in the URL are not allowed")
    try:
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        raise Blocked("bad port") from None
    check_host(u.hostname, port)
    return url


def _connect(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    host, port = address
    ip = check_host(host, port)[0]  # connect to the address we just checked, not a second lookup
    return socket.create_connection((ip, port), timeout, source_address)


class _HTTP(http.client.HTTPConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = _connect


class _HTTPS(http.client.HTTPSConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = _connect


class _H(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTP, req)


class _S(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPS, req)


def _opener() -> urllib.request.OpenerDirector:
    o = urllib.request.OpenerDirector()  # no ProxyHandler (a proxy would bypass the check), no redirect handler
    for h in (_H(), _S(), urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
        o.add_handler(h)
    return o


def request(url: str, data: bytes | None = None, headers: dict | None = None, timeout: float = 10.0, method: str | None = None,
            max_bytes: int = 1_000_000) -> tuple[int, bytes]:
    """(status, body) of one guarded request. 3xx is returned as is. Raises Blocked, or OSError on network failure."""
    check_url(url)
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method or ("POST" if data is not None else "GET"))
    try:
        with _opener().open(req, timeout=timeout) as r:
            return r.status, r.read(max_bytes)
    except urllib.error.HTTPError as e:
        return e.code, e.read(max_bytes)
    except urllib.error.URLError as e:
        if isinstance(e.reason, Blocked):
            raise e.reason from None
        raise OSError(str(e.reason)) from None
