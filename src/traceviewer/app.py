"""FastAPI application factory."""

from __future__ import annotations

import logging

from fastapi import FastAPI

from .config import Config, load_config

logger = logging.getLogger(__name__)


def create_app(config: Config | None = None) -> FastAPI:
    config = config or load_config()
    app = FastAPI(title="traceviewer")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    logger.info("traceviewer UI configured for %s", config.ui_listen_addr)
    return app
