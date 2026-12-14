"""FastAPI application factory."""

from __future__ import annotations

import logging

from fastapi import FastAPI

from .api import router as api_router
from .config import Config, load_config
from .store import Store

logger = logging.getLogger(__name__)


def create_app(config: Config | None = None, store: Store | None = None) -> FastAPI:
    config = config or load_config()
    app = FastAPI(title="traceviewer")
    app.state.config, app.state.store = config, store
    app.include_router(api_router)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    logger.info("traceviewer UI configured for %s", config.ui_listen_addr)
    return app
