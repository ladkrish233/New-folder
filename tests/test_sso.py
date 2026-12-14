"""OIDC SSO against a local FAKE identity provider (tests/fake_idp.py). Not tested against any real IdP (Okta, Entra, Google...)."""

import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_idp import E, KEYS, FakeIdP, jwt
from tenancy_helpers import Server, csrf_of
from traceviewer import sso, tenancy


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture
def idp():
    p = FakeIdP()
    yield p
    p.close()


def make(tmp_path, idp, **cfg):
    kw = dict(oidc_issuer=idp.url, oidc_client_id="cid", oidc_client_secret="csec", public_url="http://testserver",
              oidc_default_org="acme", oidc_default_role="viewer")
    s = Server(tmp_path, **{**kw, **cfg})
    s.user("owner@x.io", "acme")
    return s


def sso_login(s, idp, state_override=None, c=None, next=None):
    c = c or s.client()
    r = c.get("/auth/oidc/login" + (f"?next={next}" if next else ""))
    assert r.status_code == 303, r.text
    code, state = idp.authorize(r.headers["location"])
    return c, c.get(f"/auth/oidc/callback?code={code}&state={state_override or state}")


def signed_in(c) -> bool:
    return c.get("/account").status_code == 200


def test_login_provisions_user_into_default_org_with_default_role(tmp_path, idp):
    s = make(tmp_path, idp)
    c, r = sso_login(s, idp)
    assert r.status_code == 303 and signed_in(c)
    u = s.acc.user_by_email("sso@x.io")
    assert s.acc.role_of(u["id"], s.acc.org_by_slug("acme")["id"]) == "viewer"
    assert idp.token_calls[0]["code_verifier"] and idp.token_calls[0]["client_secret"] == "csec"
    c2, r2 = sso_login(s, idp)  # second login: same identity, no duplicate
    assert r2.status_code == 303 and signed_in(c2) and len(s.acc.members(s.acc.org_by_slug("acme")["id"])) == 2
    # an unusable password: SSO-created users cannot password-login
    assert s.client().post("/login", data={"email": "sso@x.io", "password": "!sso", "csrf": csrf_of(s.client().get("/login").text)}).status_code in (401, 403)


def test_existing_user_is_matched_by_verified_email_and_keeps_password_login(tmp_path, idp):
    s = make(tmp_path, idp)
    idp.claims["email"] = "owner@x.io"
    c, r = sso_login(s, idp)
    assert r.status_code == 303 and signed_in(c)
    assert s.acc.role_of(s.acc.user_by_email("owner@x.io")["id"], s.acc.org_by_slug("acme")["id"]) == "owner"  # untouched
    assert signed_in(s.login("owner@x.io"))  # password login still works


def test_unverified_email_cannot_claim_an_existing_account(tmp_path, idp):
    s = make(tmp_path, idp)
    idp.claims.update(email="owner@x.io", email_verified=False)
    c, r = sso_login(s, idp)
    assert r.status_code == 401 and "verified" in r.text and not signed_in(c)
    idp.override["email_verified"] = None  # claim missing: same
    c, r = sso_login(s, idp)
    assert r.status_code == 401 and not signed_in(c)


@pytest.mark.parametrize("name,setup,needle", [
    ("expired", lambda i: i.override.update(exp=int(time.time()) - 3600), "expired"),
    ("wrong audience", lambda i: i.override.update(aud="someone-else"), "audience"),
    ("audience list without azp", lambda i: i.override.update(aud=["cid", "other"]), "audience"),
    ("wrong issuer", lambda i: i.override.update(iss="https://evil.example"), "issuer"),
    ("bad nonce", lambda i: i.override.update(nonce="not-the-nonce"), "nonce"),
    ("missing nonce", lambda i: i.override.update(nonce=None), "nonce"),
    ("bad signature (other key, same kid)", lambda i: setattr(i, "sign_with", "k2"), "signature"),
    ("alg none", lambda i: setattr(i, "alg", "none"), "RS256"),
    ("alg HS256", lambda i: setattr(i, "alg", "HS256"), "RS256"),
    ("not yet valid", lambda i: i.override.update(nbf=int(time.time()) + 3600), "valid yet"),
    ("no subject", lambda i: i.override.update(sub=None), "subject"),
])
def test_bad_id_tokens_are_rejected_and_nobody_signs_in(tmp_path, idp, name, setup, needle):
    s = make(tmp_path, idp)
    setup(idp)
    c, r = sso_login(s, idp)
    assert r.status_code == 401 and needle in r.text, name
    assert not signed_in(c) and s.acc.user_by_email("sso@x.io") is None


def test_state_and_flow_cookie_checks(tmp_path, idp):
    s = make(tmp_path, idp)
    c, r = sso_login(s, idp, state_override="forged")
    assert r.status_code == 400 and not signed_in(c) and idp.token_calls == []  # no code is exchanged on a bad state
    # no flow cookie (callback opened in another browser): refused
    code, state = idp.authorize(s.client().get("/auth/oidc/login").headers["location"])
    r = s.client().get(f"/auth/oidc/callback?code={code}&state={state}")
    assert r.status_code == 400 and idp.token_calls == []
    # a tampered cookie fails its signature
    c = s.client()
    url = c.get("/auth/oidc/login").headers["location"]
    code, state = idp.authorize(url)
    bad = c.cookies["olf_oidc"][:-4] + "0000"
    c.cookies.clear()
    assert c.get(f"/auth/oidc/callback?code={code}&state={state}", headers={"cookie": f"olf_oidc={bad}"}).status_code == 400
    # the flow cookie cannot be replayed once used
    c, r = sso_login(s, idp)
    assert r.status_code == 303
    assert c.get(f"/auth/oidc/callback?code=x&state=y").status_code == 400


def test_idp_error_response_and_token_endpoint_failure_do_not_echo(tmp_path, idp):
    s = make(tmp_path, idp)
    c = s.client()
    c.get("/auth/oidc/login")
    assert c.get("/auth/oidc/callback?error=access_denied&state=x").status_code == 400
    idp.token_status = 500
    c, r = sso_login(s, idp)
    assert r.status_code == 401 and "do-not-echo" not in r.text and not signed_in(c)


def test_no_auto_provision_without_default_org_and_domain_allowlist_and_disabled_user(tmp_path, idp):
    s = make(tmp_path, idp, oidc_default_org="")
    c, r = sso_login(s, idp)
    assert r.status_code == 401 and "administrator" in r.text and s.acc.user_by_email("sso@x.io") is None
    s2 = make(tmp_path / "2", idp, oidc_allowed_domains=("corp.com",))
    assert sso_login(s2, idp)[1].status_code == 401
    s3 = make(tmp_path / "3", idp)
    uid = s3.acc.create_user("sso@x.io", "correct horse battery")
    s3.acc._exec("UPDATE users SET is_active = 0 WHERE id = ?", (uid,))
    assert sso_login(s3, idp)[1].status_code == 401


def test_key_rotation_refetches_jwks_for_an_unknown_kid(tmp_path, idp, monkeypatch):
    s = make(tmp_path, idp)
    assert sso_login(s, idp)[1].status_code == 303
    idp.kid = "k2"  # the IdP rotates its signing key
    c, r = sso_login(s, idp)
    assert r.status_code == 401  # JWKS refetch is rate limited right after the last fetch
    monkeypatch.setattr(sso, "JWKS_REFETCH_MIN_S", 0)
    c, r = sso_login(s, idp)
    assert r.status_code == 303 and signed_in(c)


def test_next_is_kept_only_when_local(tmp_path, idp):
    s = make(tmp_path, idp)
    c, r = sso_login(s, idp, next="/o/acme/settings")
    assert r.headers["location"] == "/o/acme/settings"
    c, r = sso_login(s, idp, next="//evil.example")
    assert not urlsplit(r.headers["location"]).netloc


def test_sso_is_off_unless_configured_and_login_page_shows_the_button(tmp_path, idp):
    off = Server(tmp_path / "off")
    assert off.client().get("/auth/oidc/login").status_code == 404 and "SSO" not in off.client().get("/login").text
    on = make(tmp_path, idp)
    assert "Sign in with SSO" in on.client().get("/login").text
    local = Server(tmp_path / "local", auth=False, oidc_issuer=idp.url, oidc_client_id="cid")
    assert local.client().get("/auth/oidc/login").status_code == 404


def test_org_can_require_sso_owner_keeps_break_glass(tmp_path, idp):
    s = make(tmp_path, idp)
    s.user("m@x.io", "acme", "member")
    owner, member = s.login("owner@x.io"), s.login("m@x.io")
    page = owner.get("/o/acme/settings/organization")
    assert "Require SSO" in page.text
    tok = csrf_of(page.text)
    assert member.post("/o/acme/settings/organization/sso", data={"csrf": csrf_of(member.get("/o/acme/settings/organization").text), "require_sso": "1"}).status_code == 403
    assert owner.post("/o/acme/settings/organization/sso", data={"csrf": "bad", "require_sso": "1"}).status_code == 403
    assert owner.post("/o/acme/settings/organization/sso", data={"csrf": tok, "require_sso": "1"}).status_code == 303
    assert s.acc.require_sso(s.acc.org_by_slug("acme")["id"])
    c = s.client()
    r = c.post("/login", data={"email": "m@x.io", "password": "correct horse battery", "csrf": csrf_of(c.get("/login").text)})
    assert r.status_code == 403 and "requires single sign-on" in r.text
    assert signed_in(s.login("owner@x.io"))  # owner: password still works
    idp.claims["email"] = "m@x.io"
    c, r = sso_login(s, idp)
    assert r.status_code == 303 and signed_in(c)  # the member gets in through SSO
    other = Server(tmp_path / "other", oidc_issuer="")  # SSO not configured: cannot be turned on
    other.user("o@x.io", "zed")
    oc = other.login("o@x.io")
    r = oc.post("/o/zed/settings/organization/sso", data={"csrf": csrf_of(oc.get("/o/zed/settings/organization").text), "require_sso": "1"})
    assert r.status_code == 400 and "not configured" in r.text


def test_rs256_verifier_unit_checks():
    n, _ = KEYS["k1"]
    jwk = {"kty": "RSA", "n": sso.b64u(n.to_bytes(256, "big")), "e": sso.b64u(E.to_bytes(3, "big"))}
    tok = jwt({"a": 1})
    head, body, sig = tok.split(".")
    assert sso.verify_rs256(f"{head}.{body}".encode(), sso.b64d(sig), jwk)
    assert not sso.verify_rs256(f"{head}.{body}x".encode(), sso.b64d(sig), jwk)
    assert not sso.verify_rs256(f"{head}.{body}".encode(), sso.b64d(sig)[:-1], jwk)  # wrong length
    assert not sso.verify_rs256(f"{head}.{body}".encode(), (n + 1).to_bytes(256, "big"), jwk)  # >= modulus
    small = {**jwk, "n": sso.b64u((2**1500 + 1).to_bytes(188, "big"))}
    assert not sso.verify_rs256(b"x", b"\x00" * 188, small)  # under 2048 bits
