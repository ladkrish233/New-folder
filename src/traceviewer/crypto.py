"""Authenticated encryption for secrets kept in the database (provider API keys), standard library only.

Construction: encrypt-then-MAC. Keys are derived from the master key with HMAC-SHA256 (separate encryption and MAC keys); the
keystream is HMAC-SHA256(enc_key, nonce || counter) in counter mode with a random 16-byte nonce per message; the tag is
HMAC-SHA256(mac_key, version || aad || nonce || ciphertext), compared in constant time. ``aad`` binds a ciphertext to the row it
belongs to, so it cannot be copied to another project. HMAC-SHA256 is a PRF, which makes this a standard stream-cipher-plus-MAC
design, but it is not AES and has not been externally reviewed: if your policy requires a specific vetted cipher, replace
``encrypt``/``decrypt`` with ``cryptography``'s Fernet or AES-GCM (the stored format is versioned for that).

The master key is ``OPENLOGFIRE_SECRET_KEY`` or a random key generated once into ``<data dir>/secret.key`` (mode 0600). Keep it
out of the database backup (a database copy alone cannot decrypt the keys) but back it up separately: losing it means the stored
keys must be entered again. Changing it has the same effect.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path

VERSION = b"v1"


class CryptoError(ValueError):
    pass


def master_key(db_path: str, env_secret: str = "") -> bytes:
    """The persistent master key (see module docstring). Unlike the CSRF secret it must survive restarts in every mode."""
    if env_secret:
        return env_secret.encode()
    path = Path(db_path).resolve().parent / "secret.key"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_bytes().strip()
    with os.fdopen(fd, "wb") as f:
        key = secrets.token_hex(32).encode()
        f.write(key)
    return key


def _derive(master: bytes, label: bytes) -> bytes:
    return hmac.new(master, b"openlogfire|" + label, hashlib.sha256).digest()


def _stream(enc_key: bytes, nonce: bytes, n: int) -> bytes:
    out, i = bytearray(), 0
    while len(out) < n:
        out += hmac.new(enc_key, nonce + i.to_bytes(8, "big"), hashlib.sha256).digest()
        i += 1
    return bytes(out[:n])


def encrypt(master: bytes, plaintext: str, aad: bytes = b"") -> str:
    data = plaintext.encode()
    nonce = secrets.token_bytes(16)
    ct = bytes(a ^ b for a, b in zip(data, _stream(_derive(master, b"enc"), nonce, len(data))))
    tag = hmac.new(_derive(master, b"mac"), VERSION + b"|" + aad + b"|" + nonce + ct, hashlib.sha256).digest()
    return VERSION.decode() + "." + base64.urlsafe_b64encode(nonce + ct + tag).decode()


def decrypt(master: bytes, token: str, aad: bytes = b"") -> str:
    try:
        version, _, body = token.partition(".")
        raw = base64.urlsafe_b64decode(body.encode())
    except (ValueError, UnicodeError):
        raise CryptoError("malformed secret") from None
    if version != VERSION.decode() or len(raw) < 16 + 32:
        raise CryptoError("malformed secret")
    nonce, ct, tag = raw[:16], raw[16:-32], raw[-32:]
    want = hmac.new(_derive(master, b"mac"), VERSION + b"|" + aad + b"|" + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, want):
        raise CryptoError("secret cannot be decrypted (wrong key, or the value was changed)")
    return bytes(a ^ b for a, b in zip(ct, _stream(_derive(master, b"enc"), nonce, len(ct)))).decode()
