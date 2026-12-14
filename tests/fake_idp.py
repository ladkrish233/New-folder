"""A fake OpenID Connect provider for tests (NOT a real IdP): discovery, JWKS, token endpoint with PKCE, RS256 signing.

The two RSA keys below are throw-away test keys generated for this file; they protect nothing. ``authorize(url)`` plays the
user's browser at the IdP: it reads the authorization request and returns (code, state) as the redirect back would carry them.
"""

import hashlib
import http.server
import json
import threading
import time
from urllib.parse import parse_qs, urlsplit

from traceviewer.sso import b64u

KEYS = {
    "k1": (0xdbdd67d8a53ba0998e60e49ca18b7e45b15153e719ee8c62ea66d609b3c7e4bcacfd39f5aad3d4d4c22240cec4fd8592203cec04044d97364c7c5c54dcf3d6b6465eaeffa738f69c31f6164311bdfc4510cd4ad26ad18676040fe14f40e3cf3304bc26088c05e1f427d164390c33ea68e8137480a401f49d8cebe0623aa44b01b1f846a01b676c582b512919f9eaa54b95b7eb27972cdb31edd7029f0c135a828e872392cc8b9a5878f48c156dbd4081c03e18c8ad8cd79190a2c2a7908cdfce21651cba94ead57ca4d97f5720021f2ff5207b9a4bdbbde05d05f614d05c54197b975211ddeb61bc13e001c88ba1ae14f3b6bc0f77c3051f879dcee6bf632fd1,
           0x6a90dce597e8d7c5b5c9e6e4b83419670433ec1be668c628a77e629ddf42b2ee745664825b634314406843cb3495c0e8fbb12ba022c9ccd1e7ae9b3e12be2942bdc6e4c14b3703e8df1a6cdde33a978c8e4142d3cc2c7424bd8148ee9600150ca06de56d5d18f8d4d37bdd3cfd5a2872e29193754a891c1c45128af6717ff24e210d4a60c3a30a525e7c55d8b809afcd363939da3228078c24dec5f71c1083338a2e4e335c1f69f248ee43fd3c2a8c8e91981f9fd28bc39cc23dbeb3e76dedce1ab6130542d558504284ec74bb4288696bbf9fee0f1541172e112c07897e9f8db51c2b9ade1f43519a7021cfd95a28730841ffc804c30059eb3681b344411d45),
    "k2": (0xe18bbb86cfa9f378fdb8a28350a2ad18772f4e874133939dcc05c850cfb4890b5fec26537c33a7cf98ca00fd0e9f32a9d09a15bacdfa7572a607e675f242b15caf7147c488709ed624e6267d94437a1439307b16c5ad4436be5dca4520ce01af9b67e440181f98405e7dcbb75493a21fb115a6a43ac2bd3c3ccb0426b491dc4e24d217b0e1bf472a4f16551a26ddfd6e4418359c0ec401acfe5b352744df23d666f919a2954c92d937b4f7ee362226c92d0f7d15aedd5a3204eb6b5d32989364195905394367b84cb90141212a103645b262543bb2dd348724b76da6a1bd62e1873b2cc72322e3ad8409a0a5b2ebdd8bc0ac3ccc748d57f2f6cc5da6f89bc1c3,
           0x522dfeb2fd21587422464ef877bdfe41e6d356d293603e8e0553aa0c3fd1f10932f73173c3d27277829d3fc4f4b9eed4cf0c0594de0e3f12fa09f0dfd2d89815445b8b21c1f0fefed9ccfe034dad5462dfff9929cff6f4ded97805063110beae847a53414348e7c9b4643380e61130c64958b1322fb2db0e82bc1a141c40f53ad88242084857e5aa744c7052c3330eb40df8ff2cd129decc4822e5c5d9b7c8e2d5c18e3c3af448381ead07be547dd97a5d1b81cce78edbfcf7ad0d1466923815a63b4e437c7ebbce26830a7d22ce340b4c7da05918aceadffc2994fbe6357b90a91c79b950a60a5a873c8671423f1debd6e02ddd2c894f024d50141b931179c9),
}
E = 65537
_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def rs256(signing_input: bytes, key_id: str) -> bytes:
    n, d = KEYS[key_id]
    k = (n.bit_length() + 7) // 8
    t = _INFO + hashlib.sha256(signing_input).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")


def jwt(claims: dict, kid: str = "k1", sign_with: str | None = None, alg: str = "RS256", header_kid: str | None = None) -> str:
    head = b64u(json.dumps({"alg": alg, "typ": "JWT", "kid": header_kid or kid}).encode())
    body = b64u(json.dumps(claims).encode())
    if alg == "none":
        return f"{head}.{body}."
    sig = rs256(f"{head}.{body}".encode(), sign_with or kid) if alg == "RS256" else b"x" * 32
    return f"{head}.{body}.{b64u(sig)}"


class FakeIdP:
    def __init__(self, client_id="cid", client_secret="csec"):
        self.client_id, self.client_secret = client_id, client_secret
        self.claims = {"sub": "user-1", "email": "sso@x.io", "email_verified": True}  # merged into the ID token
        self.override: dict = {}  # replaces/adds claims after the defaults (None deletes a claim)
        self.kid, self.sign_with, self.alg, self.header_kid = "k1", None, "RS256", None
        self.codes: dict[str, dict] = {}
        self.token_calls: list[dict] = []
        self.token_status = 200
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def _json(self, obj, status=200):
                body = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/.well-known/openid-configuration":
                    self._json({"issuer": outer.url, "authorization_endpoint": outer.url + "/authorize", "token_endpoint": outer.url + "/token",
                                "jwks_uri": outer.url + "/jwks"})
                elif self.path == "/jwks":
                    n, _ = KEYS[outer.kid]
                    self._json({"keys": [{"kty": "RSA", "kid": outer.kid, "use": "sig", "alg": "RS256", "e": b64u(E.to_bytes(3, "big")),
                                          "n": b64u(n.to_bytes((n.bit_length() + 7) // 8, "big"))}]})
                else:
                    self._json({}, 404)

            def do_POST(self):
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers["content-length"])).decode()).items()}
                outer.token_calls.append(form)
                req = outer.codes.pop(form.get("code"), None)
                challenge_ok = req and b64u(hashlib.sha256(form.get("code_verifier", "").encode()).digest()) == req["challenge"]
                if (self.path != "/token" or outer.token_status != 200 or not req or not challenge_ok or form.get("redirect_uri") != req["redirect_uri"]
                        or form.get("client_id") != outer.client_id or form.get("client_secret") != outer.client_secret
                        or form.get("grant_type") != "authorization_code"):
                    return self._json({"error": "invalid_grant", "secret_hint": "do-not-echo"}, 400 if outer.token_status == 200 else outer.token_status)
                now = int(time.time())
                claims = {"iss": outer.url, "aud": outer.client_id, "iat": now, "exp": now + 300, "nonce": req["nonce"], **outer.claims}
                for k, v in outer.override.items():
                    claims.pop(k, None) if v is None else claims.__setitem__(k, v)
                self._json({"access_token": "at", "token_type": "Bearer",
                            "id_token": jwt(claims, outer.kid, outer.sign_with, outer.alg, outer.header_kid)})

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def authorize(self, url: str) -> tuple[str, str]:
        """The browser's trip to the IdP: validate the authorization request, return (code, state)."""
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert urlsplit(url).path == "/authorize" and q["response_type"] == "code" and q["client_id"] == self.client_id
        assert q["code_challenge_method"] == "S256" and q["scope"] == "openid email" and q["state"] and q["nonce"]
        code = "code-" + q["state"][:8]
        self.codes[code] = {"nonce": q["nonce"], "challenge": q["code_challenge"], "redirect_uri": q["redirect_uri"]}
        return code, q["state"]

    def close(self):
        self.server.shutdown()
