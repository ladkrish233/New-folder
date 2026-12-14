"""FastAPI application factory."""

from __future__ import annotations

import logging
import queue
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from google.protobuf import json_format
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceResponse,
)

from .api import router as api_router
from .config import Config, load_config
from .ingest import DecodeError, Ingestor, TooLarge, decode_request, inflate
from .store import Store
from .ui import router as ui_router, static as ui_static

logger = logging.getLogger(__name__)


def create_app(config: Config | None = None, store: Store | None = None) -> FastAPI:
    config = config or load_config()
    ingest = Ingestor(config.db_path, config.ingest_queue_size)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        ingest.stop()

    app = FastAPI(title="traceviewer", lifespan=lifespan)
    app.state.ingest = ingest
    app.state.config, app.state.store = config, store
    app.include_router(api_router)
    app.include_router(ui_router)
    app.mount("/static", ui_static, name="static")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/traces")
    async def traces(request: Request) -> Response:
        limit = config.max_request_bytes
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype not in ("application/json", "application/x-protobuf"):
            return Response("unsupported content type", status_code=415)
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            return Response("request too large", status_code=413)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > limit:
                return Response("request too large", status_code=413)
        try:
            enc = request.headers.get("content-encoding", "identity").strip().lower()
            if enc == "gzip":
                body = inflate(bytes(body), limit)
            elif enc != "identity":
                raise DecodeError(f"unsupported content-encoding {enc}")
            is_json = ctype == "application/json"
            rejected = ingest.submit(decode_request(bytes(body), is_json))
        except TooLarge:
            return Response("request too large", status_code=413)
        except DecodeError as e:
            return Response(str(e), status_code=400)
        except queue.Full:
            return Response("ingest queue full", status_code=429, headers={"Retry-After": "1"})
        resp = ExportTraceServiceResponse()
        if rejected:
            resp.partial_success.rejected_spans = rejected
            resp.partial_success.error_message = "spans with invalid trace/span id rejected"
        if is_json:
            return Response(json_format.MessageToJson(resp), media_type="application/json")
        return Response(resp.SerializeToString(), media_type="application/x-protobuf")

    logger.info("traceviewer UI configured for %s", config.ui_listen_addr)
    return app
