"""OpenID Connect single sign-on (authorization-code flow with PKCE), stdlib only.

Configured by environment (see ``Config``): OIDC_ISSUER, OIDC_CLIENT_ID, OIDC_CLIENT_SECRET, OPENLOGFIRE_PUBLIC_URL,
OIDC_DEFAULT_ORG / OIDC_DEFAULT_ROLE (auto-provisioning), OIDC_ALLOWED_DOMAINS. Server mode only; password login keeps working.

What is checked on the way back: the signed login cookie (binds the flow to the browser that started it), ``state``, the ID
token's RS256 signature against the issuer's JWKS, ``iss``, ``aud`` (and ``azp`` for several audiences), ``exp``/``nbf`` with
60 s leeway, and ``nonce``. Only RS256 is accepted (``none``, HS* and EC algorithms are refused): the verify is a public-key
operation, so plain big-integer arithmetic does it with no dependency, and the padded block is compared whole (no parsing of
the padding, so no Bleichenbacher-style leniency). Keys under 2048 bits are refused. An account is matched by (issuer, sub),
then by email, and only for ``email_verified: true``, so an IdP user cannot claim someone else's address.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse

from . import netguard
from .admin import _page, _safe_next, _set_session
from .auth import Auth, get_auth, home_url
from .tenancy import ROLES, Conflict, valid_email

router = APIRouter()
STATE_COOKIE = "olf_oidc"
FLOW_TTL_S = 600
LEEWAY_S = 60
MIN_RSA_BITS = 2048
DISCOVERY_TTL_S, JWKS_TTL_S, JWKS_REFETCH_MIN_S = 3600, 600, 30
_SHA256_INFO = bytes.fromhex("3031300d060960864801650304020105000420")  # DER DigestInfo prefix for SHA-256
PROVISION_ROLES = ("admin", "member", "viewer")


class SSOError(Exception):
    """A failed sign-in. The message is safe to show on the login page."""


# -- JWT (RS256) ------------------------------------------------------------------------------------------
def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64d(s: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except (ValueError, TypeError):
        raise SSOError("malformed token") from None


def verify_rs256(signing_input: bytes, sig: bytes, jwk: dict) -> bool:
    try:
        n, e = int.from_bytes(b64d(jwk["n"]), "big"), int.from_bytes(b64d(jwk["e"]), "big")
    except (KeyError, SSOError):
        return False
    k = (n.bit_length() + 7) // 8
    if n.bit_length() < MIN_RSA_BITS or e < 3 or e % 2 == 0 or len(sig) != k:
        return False
    s = int.from_bytes(sig, "big")
    if s >= n:
        return False
    t = _SHA256_INFO + hashlib.sha256(signing_input).digest()
    want = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(pow(s, e, n).to_bytes(k, "big"), want)


def _pick_key(keys: list[dict], kid: str | None) -> dict | None:
    rsa = [k for k in keys if isinstance(k, dict) and k.get("kty") == "RSA" and k.get("use", "sig") == "sig"]
    if kid is not None:
        return next((k for k in rsa if k.get("kid") == kid), None)
    return rsa[0] if len(rsa) == 1 else None


def _claims_of(token: str) -> tuple[dict, dict, bytes, bytes]:
    parts = token.split(".")
    if len(parts) != 3:
        raise SSOError("malformed ID token")
    try:
        header, claims = json.loads(b64d(parts[0])), json.loads(b64d(parts[1]))
    except ValueError:
        raise SSOError("malformed ID token") from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise SSOError("malformed ID token")
    return header, claims, f"{parts[0]}.{parts[1]}".encode(), b64d(parts[2])


def verify_id_token(token: str, keys_for, issuer: str, client_id: str, nonce: str, now: float | None = None) -> dict:
    """Validated claims of an ID token. ``keys_for(kid)`` returns the JWK to check the signature against (or None)."""
    now = now if now is not None else time.time()
    header, claims, signing_input, sig = _claims_of(token)
    if header.get("alg") != "RS256":
        raise SSOError("ID token is not signed with RS256")
    jwk = keys_for(header.get("kid"))
    if jwk is None or not verify_rs256(signing_input, sig, jwk):
        raise SSOError("ID token signature is not valid")
    if claims.get("iss") != issuer:
        raise SSOError("ID token issuer does not match")
    aud = claims.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if client_id not in auds or (len(auds) > 1 and claims.get("azp") != client_id):
        raise SSOError("ID token audience does not match this client")
    exp, nbf = claims.get("exp"), claims.get("nbf")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or exp < now - LEEWAY_S:
        raise SSOError("ID token has expired")
    if nbf is not None and (isinstance(nbf, bool) or not isinstance(nbf, (int, float)) or nbf > now + LEEWAY_S):
        raise SSOError("ID token is not valid yet")
    if not isinstance(claims.get("nonce"), str) or not hmac.compare_digest(claims["nonce"], nonce):
        raise SSOError("ID token nonce does not match")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise SSOError("ID token has no subject")
    return claims


# -- the IdP ----------------------------------------------------------------------------------------------
def _secure_url(url: str, what: str) -> str:
    u = urlsplit(url)
    if u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1")):
        return url
    raise SSOError(f"{what} must be https")


class OIDC:
    """One configured issuer: discovery document and JWKS, cached. Blocking (urllib): call from a worker thread."""

    def __init__(self, config):
        self.cfg = config
        self._disc: tuple[float, dict] | None = None
        self._jwks: tuple[float, list] | None = None

    def _get_json(self, url: str) -> dict:
        try:
            status, body = netguard.request(url, headers={"Accept": "application/json"}, timeout=10, method="GET")
            if status != 200:
                raise SSOError(f"identity provider answered HTTP {status}")
            out = json.loads(body)
        except netguard.Blocked as e:
            raise SSOError(f"identity provider URL refused: {e}") from None
        except (OSError, ValueError) as e:
            raise SSOError(f"identity provider unreachable: {str(e)[:150]}") from None
        if not isinstance(out, dict):
            raise SSOError("identity provider sent an unexpected document")
        return out

    def discovery(self) -> dict:
        if self._disc is None or time.monotonic() - self._disc[0] > DISCOVERY_TTL_S:
            iss = _secure_url(self.cfg.oidc_issuer, "OIDC_ISSUER")
            d = self._get_json(iss.rstrip("/") + "/.well-known/openid-configuration")
            if d.get("issuer") != self.cfg.oidc_issuer:
                raise SSOError("discovery document issuer does not match OIDC_ISSUER")
            for k in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not isinstance(d.get(k), str):
                    raise SSOError(f"discovery document has no {k}")
                _secure_url(d[k], k)
            self._disc = (time.monotonic(), d)
        return self._disc[1]

    def key_for(self, kid: str | None) -> dict | None:
        """The signing key for ``kid``; an unknown kid triggers one JWKS refetch (key rotation), rate limited."""
        now = time.monotonic()
        if self._jwks is not None and now - self._jwks[0] < JWKS_TTL_S:
            k = _pick_key(self._jwks[1], kid)
            if k is not None or now - self._jwks[0] < JWKS_REFETCH_MIN_S:
                return k
        keys = self._get_json(self.discovery()["jwks_uri"]).get("keys")
        self._jwks = (now, keys if isinstance(keys, list) else [])
        return _pick_key(self._jwks[1], kid)

    def authorize_url(self, redirect_uri: str, state: str, nonce: str, verifier: str) -> str:
        q = {"response_type": "code", "client_id": self.cfg.oidc_client_id, "redirect_uri": redirect_uri, "scope": self.cfg.oidc_scopes,
             "state": state, "nonce": nonce, "code_challenge": b64u(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256"}
        return self.discovery()["authorization_endpoint"] + ("&" if "?" in self.discovery()["authorization_endpoint"] else "?") + urlencode(q)

    def exchange(self, code: str, redirect_uri: str, verifier: str) -> str:
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri, "client_id": self.cfg.oidc_client_id, "code_verifier": verifier}
        if self.cfg.oidc_client_secret:
            form["client_secret"] = self.cfg.oidc_client_secret
        try:
            status, body = netguard.request(self.discovery()["token_endpoint"], urlencode(form).encode(),
                                            {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, timeout=10)
            out = json.loads(body)
        except netguard.Blocked as e:
            raise SSOError(f"identity provider URL refused: {e}") from None
        except (OSError, ValueError) as e:
            raise SSOError(f"identity provider unreachable: {str(e)[:150]}") from None
        if status != 200 or not isinstance(out, dict) or not isinstance(out.get("id_token"), str):
            raise SSOError("the identity provider did not accept the sign-in")  # its error body is not echoed
        return out["id_token"]

    def verify(self, id_token: str, nonce: str) -> dict:
        return verify_id_token(id_token, self.key_for, self.cfg.oidc_issuer, self.cfg.oidc_client_id, nonce)


def configured(config) -> bool:
    return bool(config.oidc_issuer and config.oidc_client_id)


def _oidc(a: Auth) -> OIDC:
    if not hasattr(a, "_oidc"):
        a._oidc = OIDC(a.config)  # cached on the app's Auth: discovery and JWKS are reused across logins
    return a._oidc


# -- account mapping --------------------------------------------------------------------------------------
def resolve_user(a: Auth, claims: dict) -> int:
    """User id for verified ID-token claims: known identity, else matching verified email (linked), else auto-provisioned."""
    cfg, acc, iss = a.config, a.accounts, a.config.oidc_issuer
    email = claims.get("email")
    if not isinstance(email, str) or not valid_email(email.strip().lower()):
        raise SSOError("the identity provider sent no email address; make sure the 'email' scope is granted")
    email = email.strip().lower()
    if cfg.oidc_allowed_domains and email.rsplit("@", 1)[1] not in cfg.oidc_allowed_domains:
        raise SSOError("this email domain is not allowed to sign in")
    ident = acc.user_by_identity(iss, claims["sub"])
    if ident is not None:
        user = ident
    else:
        if claims.get("email_verified") is not True:
            raise SSOError("the identity provider has not verified this email address")
        user = acc.user_by_email(email)
        if user is None:
            org = acc.org_by_slug(cfg.oidc_default_org) if cfg.oidc_default_org else None
            if org is None or cfg.oidc_default_role not in PROVISION_ROLES:
                raise SSOError("no account exists for this email; ask an administrator to add you")
            try:
                uid = acc.create_sso_user(email, iss, claims["sub"], org["id"], cfg.oidc_default_role)
            except Conflict:
                raise SSOError("could not create the account") from None
            return uid
        acc.link_identity(iss, claims["sub"], user["id"])
    if not user["is_active"]:
        raise SSOError("this account is disabled")
    return user["id"]


# -- flow cookie ------------------------------------------------------------------------------------------
def _seal(a: Auth, payload: dict) -> str:
    raw = b64u(json.dumps(payload).encode())
    return raw + "." + hmac.new(a.secret, b"oidc|" + raw.encode(), hashlib.sha256).hexdigest()


def _unseal(a: Auth, value: str) -> dict | None:
    raw, _, mac = value.partition(".")
    if not raw or not hmac.compare_digest(mac, hmac.new(a.secret, b"oidc|" + raw.encode(), hashlib.sha256).hexdigest()):
        return None
    try:
        d = json.loads(b64d(raw))
    except (ValueError, SSOError):
        return None
    return d if isinstance(d, dict) and d.get("exp", 0) > time.time() else None


class NoPublicUrl(SSOError):
    pass


def _redirect_uri(request: Request, a: Auth) -> str:
    """Built from OPENLOGFIRE_PUBLIC_URL: the Host header is attacker-influenced, so it never makes the redirect URI."""
    if not a.config.public_url:
        raise NoPublicUrl("SSO needs OPENLOGFIRE_PUBLIC_URL (the external base URL of this viewer, e.g. https://logs.example.com)")
    return a.config.public_url + "/auth/oidc/callback"


def _sso_or_404(request: Request) -> Auth:
    a = get_auth(request)
    if a.local or not configured(a.config):
        raise HTTPException(404, "not found")
    return a


def _fail(request: Request, msg: str, status: int = 400) -> HTMLResponse:
    resp = _page(request, "login.html", {"error": msg, "title": "Sign in"}, status)
    resp.delete_cookie(STATE_COOKIE, path="/")
    return resp


@router.get("/auth/oidc/login")
async def oidc_login(request: Request, next: str = ""):
    a = _sso_or_404(request)
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    try:
        url = await run_in_threadpool(_oidc(a).authorize_url, _redirect_uri(request, a), state, nonce, verifier)
    except SSOError as e:
        return _fail(request, str(e), 502)
    resp = RedirectResponse(url, status_code=303)
    resp.set_cookie(STATE_COOKIE, _seal(a, {"s": state, "n": nonce, "v": verifier, "next": _safe_next(next) or "", "exp": time.time() + FLOW_TTL_S}),
                    max_age=FLOW_TTL_S, httponly=True, samesite="lax", path="/", secure=a.config.cookie_secure)
    return resp


@router.get("/auth/oidc/callback")
async def oidc_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    a = _sso_or_404(request)
    flow = _unseal(a, request.cookies.get(STATE_COOKIE, ""))
    if flow is None:
        return _fail(request, "The sign-in session expired or did not start here. Start again.")
    if not state or not hmac.compare_digest(state, flow["s"]):
        return _fail(request, "Sign-in state did not match. Start again.")
    if error or not code:
        return _fail(request, "The identity provider did not complete the sign-in.", 401)
    oidc = _oidc(a)
    try:
        id_token = await run_in_threadpool(oidc.exchange, code, _redirect_uri(request, a), flow["v"])
        claims = await run_in_threadpool(oidc.verify, id_token, flow["n"])
        uid = await run_in_threadpool(resolve_user, a, claims)
    except SSOError as e:
        return _fail(request, str(e), 401)
    resp = RedirectResponse(flow.get("next") or home_url(a, a.accounts.user_by_id(uid)), status_code=303)
    _set_session(request, resp, a, uid)  # fresh session id: no fixation
    resp.delete_cookie(STATE_COOKIE, path="/")
    return resp
