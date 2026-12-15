"""SSRF guard for every request the viewer makes on someone's behalf (judge endpoint, webhooks, OIDC).

Always blocked: non-http(s) schemes, URLs with credentials, and link-local / cloud-metadata / unspecified /
multicast addresses (checked on every address the host resolves to, at connect time, so DNS rebinding cannot swap
one in). Redirects are never followed. Policy from the environment, read per call:
  OPENLOGFIRE_OUTBOUND_ALLOW         comma list of hosts (``*.example.org`` allowed): only these may be called, and they may
                                     resolve to private ranges (never to link-local/metadata)
  OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE 1/0 = block/allow loopback, private, CGNAT, NAT64 and 6to4 ranges. Default: on in
                                     server mode (OPENLOGFIRE_AUTH=1), off in local mode so a local model server works.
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

_METADATA = [ipaddress.ip_address(a) for a in ("100.100.100.200", "fd00:ec2::254", "168.63.129.16")]  # alibaba, aws ipv6, azure wireserver
# translation prefixes can smuggle an internal IPv4 past the checks; CGNAT is internal address space (allow-list it if needed)
_TRANSLATION = [ipaddress.ip_network(n) for n in ("64:ff9b::/96", "2002::/16")]
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


class Blocked(ValueError):
    """The URL is not allowed by the outbound policy (message is safe to show to an admin)."""


def _allow() -> list[str]:
    return [h.strip().lower() for h in os.environ.get("OPENLOGFIRE_OUTBOUND_ALLOW", "").split(",") if h.strip()]


def _block_private() -> bool:
    """Explicit OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE wins; otherwise on in server mode (OPENLOGFIRE_AUTH=1), off locally."""
    v = os.environ.get("OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE")
    if v is None or not v.strip():
        v = os.environ.get("OPENLOGFIRE_AUTH", "")
    return v.strip().lower() in ("1", "true", "yes", "on")


def _bad_ip(ip, allowed: bool = False) -> str | None:
    """``allowed``: the host is on OPENLOGFIRE_OUTBOUND_ALLOW, so private ranges are the admin's explicit choice."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip in _METADATA:
        return "link-local, metadata, unspecified and multicast addresses are blocked"
    if allowed:
        return None
    if any(ip in n for n in _TRANSLATION) or ip in _CGNAT:
        return "NAT64, 6to4 and carrier-grade NAT addresses are blocked (list the host in OPENLOGFIRE_OUTBOUND_ALLOW to permit it)"
    if _block_private() and (ip.is_private or ip.is_loopback):
        return "private and loopback addresses are blocked (list the host in OPENLOGFIRE_OUTBOUND_ALLOW to permit it)"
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
        why = _bad_ip(ipaddress.ip_address(a.split("%")[0]), bool(allow))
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


def open_stream(url: str, data: bytes | None, headers: dict | None = None, timeout: float = 120.0):
    """(status, response) of one guarded POST whose body is read by the caller (``read1``/``read``), for streamed replies.
    Raises Blocked, or OSError on network failure. The caller closes the response."""
    check_url(url)
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST")
    try:
        r = _opener().open(req, timeout=timeout)
        return r.status, r
    except urllib.error.HTTPError as e:
        return e.code, e
    except urllib.error.URLError as e:
        if isinstance(e.reason, Blocked):
            raise e.reason from None
        raise OSError(str(e.reason)) from None
