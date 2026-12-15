"""Gateway credentials and models, per project (the LiteLLM way: save a provider credential once, then add models that use it).

A credential is a provider + base URL + API key. The key is encrypted at rest with ``crypto`` (bound to its project and name) and
is never returned: lists show only its last four characters. A model is a name callers use, the provider's model id, a credential,
optional prices and fallbacks. Several models with one name share the load. Adding a model with an inline ``url``/``key`` creates its
credential for you.
"""

from __future__ import annotations

import json
import logging
import re
import time
from urllib.parse import urlsplit

from . import crypto, netguard
from .store import Store

logger = logging.getLogger(__name__)
NAME_OK = re.compile(r"[A-Za-z0-9._:/\-]{1,80}\Z")
MAX_MODELS, MAX_CREDENTIALS = 50, 20

# Base URLs of providers that expose an OpenAI-compatible API. From the providers' documentation as remembered: check them before relying on one.
PRESETS = {
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "together": "https://api.together.xyz/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "mistral": "https://api.mistral.ai/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://localhost:11434/v1",
    "custom": "",
}


class ModelError(Exception):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


_source = None  # bytes, or a function returning bytes (so the key file is only created when a credential is first used)
_master: bytes | None = None


def configure_secret(source) -> None:
    """Set the key that protects stored provider keys: bytes, or a function that returns them (called when the app is created)."""
    global _source, _master
    _source, _master = source, None


def _key_bytes() -> bytes | None:
    global _master
    if _master is None and _source is not None:
        _master = _source() if callable(_source) else _source
    return _master


def _aad(project_id: int, name: str) -> bytes:
    return f"gateway-credential|{project_id}|{name}".encode()


def _hint(key: str) -> str:
    return "..." + key[-4:] if len(key) >= 12 else ("set" if key else "none")


def _name(v, what: str) -> str:
    v = str(v or "").strip()
    if not NAME_OK.match(v):
        raise ModelError(f"{what}: 1-80 letters, digits or . _ : / -")
    return v


def _num(v, what: str):
    if v in (None, ""):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ModelError(f"{what} must be a number") from None
    if not 0 <= f <= 1_000_000:
        raise ModelError(f"{what} must be between 0 and 1000000")
    return f


# -- credentials ----------------------------------------------------------------------------------------------
def list_credentials(store: Store, project_id: int, admin: bool = False) -> list[dict]:
    with store.catalog() as c:
        rows = c.execute("SELECT c.id, c.name, c.provider, c.base_url, c.key_hint, c.created_at, "
                         "(SELECT COUNT(*) FROM gateway_models m WHERE m.credential_id = c.id) AS models "
                         "FROM gateway_credentials c WHERE c.project_id = ? ORDER BY c.id", (project_id,)).fetchall()
    return [{**dict(r), "base_url": r["base_url"] if admin else (urlsplit(r["base_url"]).hostname or "")} for r in rows]


def add_credential(store: Store, project_id: int, b: dict) -> dict:
    if _key_bytes() is None:
        raise ModelError("the encryption key is not configured on this server", 503)
    name = _name(b.get("name"), "name")
    provider = str(b.get("provider") or "custom").strip().lower()
    if provider not in PRESETS:
        raise ModelError(f"provider must be one of: {', '.join(PRESETS)}")
    url = str(b.get("base_url") or b.get("url") or PRESETS[provider]).strip()
    if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
        raise ModelError("base URL must be an http(s) URL, e.g. https://api.openai.com/v1")
    try:
        netguard.check_url(url)
    except netguard.Blocked as e:
        raise ModelError(f"base URL is not allowed: {e}") from None
    key = str(b.get("key") or "")
    if len(key) > 500:
        raise ModelError("key is too long")
    with store.catalog() as c:
        if c.execute("SELECT COUNT(*) FROM gateway_credentials WHERE project_id = ?", (project_id,)).fetchone()[0] >= MAX_CREDENTIALS:
            raise ModelError(f"at most {MAX_CREDENTIALS} credentials per project")
        if c.execute("SELECT 1 FROM gateway_credentials WHERE project_id = ? AND name = ?", (project_id, name)).fetchone():
            raise ModelError("a credential with that name already exists", 409)
        cid = c.execute("INSERT INTO gateway_credentials (project_id, name, provider, base_url, key_enc, key_hint, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (project_id, name, provider, url, crypto.encrypt(_key_bytes(), key, _aad(project_id, name)) if key else "", _hint(key), int(time.time()))).lastrowid
    return next(x for x in list_credentials(store, project_id, True) if x["id"] == cid)


def rotate_credential(store: Store, project_id: int, cid: int, key: str) -> bool:
    if _key_bytes() is None:
        raise ModelError("the encryption key is not configured on this server", 503)
    key = str(key or "")
    if len(key) > 500:
        raise ModelError("key is too long")
    with store.catalog() as c:
        r = c.execute("SELECT name FROM gateway_credentials WHERE id = ? AND project_id = ?", (cid, project_id)).fetchone()
        if r is None:
            return False
        c.execute("UPDATE gateway_credentials SET key_enc = ?, key_hint = ? WHERE id = ?",
                  (crypto.encrypt(_key_bytes(), key, _aad(project_id, r["name"])) if key else "", _hint(key), cid))
    return True


def remove_credential(store: Store, project_id: int, cid: int) -> bool:
    with store.catalog() as c:
        if c.execute("SELECT 1 FROM gateway_credentials WHERE id = ? AND project_id = ?", (cid, project_id)).fetchone() is None:
            return False
        if c.execute("SELECT 1 FROM gateway_models WHERE credential_id = ?", (cid,)).fetchone():
            raise ModelError("models still use this credential: remove them first", 409)
        c.execute("DELETE FROM gateway_credentials WHERE id = ?", (cid,))
    return True


# -- models ---------------------------------------------------------------------------------------------------
def project_models(store: Store, project_id: int) -> list[dict]:
    """The project's enabled models as deployments (url and decrypted key resolved) ready for routing."""
    with store.catalog() as c:
        rows = c.execute("SELECT m.id, m.name, m.model, m.price_in, m.price_out, m.fallbacks, c.name AS cname, c.provider, c.base_url, c.key_enc "
                         "FROM gateway_models m JOIN gateway_credentials c ON c.id = m.credential_id "
                         "WHERE m.project_id = ? AND m.enabled = 1 ORDER BY m.id", (project_id,)).fetchall()
    out = []
    for r in rows:
        key = ""
        if r["key_enc"]:
            try:
                key = crypto.decrypt(_key_bytes() or b"", r["key_enc"], _aad(project_id, r["cname"]))
            except crypto.CryptoError:
                logger.warning("gateway: the key of credential %r cannot be decrypted (the encryption key changed?); enter it again", r["cname"])
        d = {"id": r["id"], "name": r["name"], "url": r["base_url"], "key": key, "credential": r["cname"], "provider": r["provider"]}
        if r["model"]:
            d["model"] = r["model"]
        if r["price_in"] is not None and r["price_out"] is not None:
            d["price"] = [r["price_in"], r["price_out"]]
        if fb := json.loads(r["fallbacks"] or "[]"):
            d["fallbacks"] = fb
        out.append(d)
    return out


def list_models(store: Store, project_id: int, admin: bool = False) -> list[dict]:
    with store.catalog() as c:
        rows = c.execute("SELECT m.id, m.name, m.model, m.price_in, m.price_out, m.fallbacks, m.enabled, m.created_at, m.credential_id, "
                         "c.name AS credential, c.provider, c.base_url, c.key_hint FROM gateway_models m "
                         "JOIN gateway_credentials c ON c.id = m.credential_id WHERE m.project_id = ? ORDER BY m.id", (project_id,)).fetchall()
    return [{"id": r["id"], "name": r["name"], "model": r["model"] or r["name"], "credential_id": r["credential_id"], "credential": r["credential"],
             "provider": r["provider"], "key": r["key_hint"], "price_in": r["price_in"], "price_out": r["price_out"],
             "fallbacks": json.loads(r["fallbacks"] or "[]"), "enabled": bool(r["enabled"]), "created_at": r["created_at"],
             "url": r["base_url"] if admin else (urlsplit(r["base_url"]).hostname or "")} for r in rows]


def add_model(store: Store, project_id: int, b: dict) -> dict:
    name = _name(b.get("name"), "name")
    model = str(b.get("model") or "").strip()
    if len(model) > 200:
        raise ModelError("model is too long")
    pin, pout = _num(b.get("price_in"), "price_in"), _num(b.get("price_out"), "price_out")
    if (pin is None) != (pout is None):
        raise ModelError("set both prices or neither")
    fb = b.get("fallbacks") or []
    if isinstance(fb, str):
        fb = [x for x in re.split(r"[,\s]+", fb) if x]
    if not isinstance(fb, list) or len(fb) > 5 or not all(isinstance(x, str) and NAME_OK.match(x) for x in fb):
        raise ModelError("fallbacks: up to 5 model names")
    cid = b.get("credential_id")
    if cid in (None, ""):
        if not (b.get("url") or b.get("base_url")) and str(b.get("provider") or "custom") == "custom":
            raise ModelError("choose a credential, or give a base URL and key")
        with store.catalog() as c:
            if c.execute("SELECT 1 FROM gateway_models m JOIN gateway_credentials k ON k.id = m.credential_id "
                         "WHERE m.project_id = ? AND m.name = ? AND m.model = ? AND k.base_url = ?",
                         (project_id, name, model, str(b.get("url") or b.get("base_url") or "").strip())).fetchone():
                raise ModelError("that model is already added", 409)
        base = name
        with store.catalog() as c:
            taken = {r[0] for r in c.execute("SELECT name FROM gateway_credentials WHERE project_id = ?", (project_id,))}
        n, cname = 1, base
        while cname in taken:
            n, cname = n + 1, f"{base}-{n + 1}"
        cid = add_credential(store, project_id, {**b, "name": cname})["id"]
    else:
        try:
            cid = int(cid)
        except (TypeError, ValueError):
            raise ModelError("credential_id must be a number") from None
    with store.catalog() as c:
        if c.execute("SELECT 1 FROM gateway_credentials WHERE id = ? AND project_id = ?", (cid, project_id)).fetchone() is None:
            raise ModelError("credential not found", 404)
        if c.execute("SELECT COUNT(*) FROM gateway_models WHERE project_id = ?", (project_id,)).fetchone()[0] >= MAX_MODELS:
            raise ModelError(f"at most {MAX_MODELS} models per project")
        if c.execute("SELECT 1 FROM gateway_models WHERE project_id = ? AND name = ? AND credential_id = ? AND model = ?", (project_id, name, cid, model)).fetchone():
            raise ModelError("that model is already added", 409)
        mid = c.execute("INSERT INTO gateway_models (project_id, name, model, credential_id, price_in, price_out, fallbacks, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (project_id, name, model, cid, pin, pout, json.dumps(fb), int(time.time()))).lastrowid
    return next(m for m in list_models(store, project_id, True) if m["id"] == mid)


def remove_model(store: Store, project_id: int, model_id: int) -> bool:
    with store.catalog() as c:
        return c.execute("DELETE FROM gateway_models WHERE id = ? AND project_id = ?", (model_id, project_id)).rowcount > 0
