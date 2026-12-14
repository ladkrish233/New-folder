import gzip
import json

import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)

from traceviewer.app import create_app
from traceviewer.config import Config
from traceviewer.store import Store

TID = bytes(range(1, 17))
SID = bytes(range(1, 9))


def _proto_request(trace_id=TID, span_id=SID) -> ExportTraceServiceRequest:
    req = ExportTraceServiceRequest()
    rs = req.resource_spans.add()
    kv = rs.resource.attributes.add()
    kv.key = "service.name"
    kv.value.string_value = "svc"
    ss = rs.scope_spans.add()
    ss.scope.name = "scope1"
    sp = ss.spans.add()
    sp.trace_id, sp.span_id = trace_id, span_id
    sp.name = "op"
    sp.kind = 2
    sp.start_time_unix_nano = 1_700_000_000_000_000_000
    sp.end_time_unix_nano = 1_700_000_000_500_000_000
    sp.status.code = 2
    a = sp.attributes.add()
    a.key = "k"
    a.value.int_value = 7
    return req


def _json_body() -> bytes:
    return json.dumps(
        {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "svc"}}
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "scope1"},
                            "spans": [
                                {
                                    "traceId": TID.hex(),
                                    "spanId": SID.hex(),
                                    "name": "op",
                                    "kind": 2,
                                    "startTimeUnixNano": "1700000000000000000",
                                    "endTimeUnixNano": "1700000000500000000",
                                    "status": {"code": 2},
                                    "attributes": [
                                        {"key": "k", "value": {"intValue": "7"}}
                                    ],
                                }
                            ],
                        }
                    ],
                }
            ]
        }
    ).encode()


@pytest.fixture
def env(tmp_path):
    db = str(tmp_path / "t.db")
    app = create_app(Config(db_path=db))
    with TestClient(app) as client:
        yield client, app, db


def _spans(app, db):
    app.state.ingest.flush()
    with Store(db) as s:
        return s.get_trace(1, TID)


def _check(spans):
    assert len(spans) == 1
    sp = spans[0]
    assert (sp.span_id, sp.name, sp.kind, sp.status) == (SID, "op", 2, 2)
    assert sp.start_ns == 1_700_000_000_000_000_000
    assert sp.service_name == "svc" and sp.scope_name == "scope1"
    assert sp.error is True
    assert json.loads(sp.attributes) == {"k": 7}
    assert json.loads(sp.resource) == {"service.name": "svc"}


@pytest.mark.parametrize("gz", [False, True])
def test_protobuf_post(env, gz):
    client, app, db = env
    body = _proto_request().SerializeToString()
    headers = {"Content-Type": "application/x-protobuf"}
    if gz:
        body, headers["Content-Encoding"] = gzip.compress(body), "gzip"
    r = client.post("/v1/traces", content=body, headers=headers)
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/x-protobuf"
    ExportTraceServiceResponse().ParseFromString(r.content)
    _check(_spans(app, db))


@pytest.mark.parametrize("gz", [False, True])
def test_json_post(env, gz):
    client, app, db = env
    body = _json_body()
    headers = {"Content-Type": "application/json"}
    if gz:
        body, headers["Content-Encoding"] = gzip.compress(body), "gzip"
    r = client.post("/v1/traces", content=body, headers=headers)
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/json"
    assert r.json() == {}
    _check(_spans(app, db))


def test_duplicate_post_is_idempotent(env):
    client, app, db = env
    h = {"Content-Type": "application/json"}
    for _ in range(2):
        assert client.post("/v1/traces", content=_json_body(), headers=h).status_code == 200
    assert len(_spans(app, db)) == 1


def test_malformed_is_400(env):
    client, *_ = env
    for ct, body in [
        ("application/x-protobuf", b"\xff\xff\xff"),
        ("application/json", b"{nope"),
    ]:
        assert client.post("/v1/traces", content=body, headers={"Content-Type": ct}).status_code == 400
    r = client.post(
        "/v1/traces",
        content=b"notgzip",
        headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
    )
    assert r.status_code == 400


def test_oversize_is_413(tmp_path):
    app = create_app(Config(db_path=str(tmp_path / "t.db"), max_request_bytes=100))
    with TestClient(app) as client:
        h = {"Content-Type": "application/x-protobuf"}
        assert client.post("/v1/traces", content=b"x" * 200, headers=h).status_code == 413
        # gzip bomb: small on the wire, large decompressed
        h["Content-Encoding"] = "gzip"
        assert client.post("/v1/traces", content=gzip.compress(b"\0" * 10_000), headers=h).status_code == 413


def test_invalid_ids_partial_success(env):
    client, app, db = env
    req = _proto_request()
    bad = req.resource_spans[0].scope_spans[0].spans.add()
    bad.trace_id, bad.span_id = b"short", b"x"
    r = client.post(
        "/v1/traces",
        content=req.SerializeToString(),
        headers={"Content-Type": "application/x-protobuf"},
    )
    assert r.status_code == 200
    resp = ExportTraceServiceResponse()
    resp.ParseFromString(r.content)
    assert resp.partial_success.rejected_spans == 1
    _check(_spans(app, db))


def test_full_queue_returns_429(tmp_path):
    app = create_app(Config(db_path=str(tmp_path / "t.db"), ingest_queue_size=1))
    with TestClient(app) as client:
        ing = app.state.ingest
        ing.pause_writer()  # test hook: writer stops draining
        h = {"Content-Type": "application/json"}
        codes = [client.post("/v1/traces", content=_json_body(), headers=h).status_code for _ in range(4)]
        assert 429 in codes
        ing.resume_writer()


def test_normalizer_hook_is_applied(tmp_path):
    from traceviewer.ingest import to_spans

    spans = to_spans(_proto_request(), 1, normalize=lambda s, raw: setattr(s, "semantic_kind", "llm") or s)
    assert spans[0][0].semantic_kind == "llm"
