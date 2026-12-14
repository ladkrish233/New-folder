"""Configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

DEFAULT_OTLP_LISTEN_ADDR = ":4318"
DEFAULT_UI_LISTEN_ADDR = ":8080"
DEFAULT_DB_PATH = "/data/traces.db"
DEV_FALLBACK_DB_PATH = "traces.db"
DEFAULT_MAX_REQUEST_BYTES = 64 * 1024 * 1024
DEFAULT_INGEST_QUEUE_SIZE = 1000


def _parse_listen_addr(addr: str) -> tuple[str, int]:
    host, sep, port = addr.rpartition(":")
    if not sep:
        raise ValueError(f"invalid listen address: {addr!r}")
    host = host or "127.0.0.1"
    return host, int(port)


def _optional_int(env: Mapping[str, str], key: str) -> int | None:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return None
    return int(raw)


def _flag(env: Mapping[str, str], key: str) -> bool:
    return env.get(key, "").strip().lower() in ("1", "true", "yes", "on")


def _default_db_path() -> str:
    data_dir = Path(DEFAULT_DB_PATH).parent
    if data_dir.is_dir():
        return DEFAULT_DB_PATH
    return DEV_FALLBACK_DB_PATH


@dataclass(frozen=True)
class Config:
    otlp_listen_addr: str = DEFAULT_OTLP_LISTEN_ADDR
    ui_listen_addr: str = DEFAULT_UI_LISTEN_ADDR
    db_path: str = DEFAULT_DB_PATH
    retention_days: int | None = None
    max_bytes: int | None = None
    retention_error_days: int | None = None  # RETENTION_ERROR_DAYS: error traces outlive normal ones (>= RETENTION_DAYS)
    job_ttl_s: int = 86_400  # JOB_TTL_S: finished export jobs and their result files are removed after this
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES
    ingest_queue_size: int = DEFAULT_INGEST_QUEUE_SIZE
    embed_origins: tuple[str, ...] = ()
    auth: bool = False  # OPENLOGFIRE_AUTH=1: server mode (login, tokens, org/project scoping)
    cookie_secure: bool = False  # OPENLOGFIRE_COOKIE_SECURE=1: Secure flag on cookies (set behind HTTPS)
    secret_key: str = ""  # OPENLOGFIRE_SECRET_KEY; empty = generated once into <data dir>/secret.key

    @property
    def otlp_host(self) -> str:
        return _parse_listen_addr(self.otlp_listen_addr)[0]

    @property
    def otlp_port(self) -> int:
        return _parse_listen_addr(self.otlp_listen_addr)[1]

    @property
    def ui_host(self) -> str:
        return _parse_listen_addr(self.ui_listen_addr)[0]

    @property
    def ui_port(self) -> int:
        return _parse_listen_addr(self.ui_listen_addr)[1]


def load_config(env: Mapping[str, str] | None = None) -> Config:
    if env is None:
        env = os.environ

    return Config(
        otlp_listen_addr=env.get("OTLP_LISTEN_ADDR", DEFAULT_OTLP_LISTEN_ADDR),
        ui_listen_addr=env.get("UI_LISTEN_ADDR", DEFAULT_UI_LISTEN_ADDR),
        db_path=env.get("DB_PATH") or _default_db_path(),
        retention_days=_optional_int(env, "RETENTION_DAYS"),
        max_bytes=_optional_int(env, "MAX_BYTES"),
        retention_error_days=_optional_int(env, "RETENTION_ERROR_DAYS"),
        job_ttl_s=_optional_int(env, "JOB_TTL_S") or 86_400,
        max_request_bytes=_optional_int(env, "MAX_REQUEST_BYTES") or DEFAULT_MAX_REQUEST_BYTES,
        ingest_queue_size=_optional_int(env, "INGEST_QUEUE_SIZE") or DEFAULT_INGEST_QUEUE_SIZE,
        embed_origins=tuple(env.get("EMBED_ORIGINS", "").replace(",", " ").split()),
        auth=_flag(env, "OPENLOGFIRE_AUTH"),
        cookie_secure=_flag(env, "OPENLOGFIRE_COOKIE_SECURE"),
        secret_key=env.get("OPENLOGFIRE_SECRET_KEY", ""),
    )
