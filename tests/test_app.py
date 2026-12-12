from fastapi.testclient import TestClient

from traceviewer.app import create_app
from traceviewer.config import load_config


def test_healthz_returns_200():
    app = create_app(load_config(env={}))
    client = TestClient(app)
    response = client.get("/healthz")
    assert response.status_code == 200


def test_healthz_body_reports_ok():
    app = create_app(load_config(env={}))
    client = TestClient(app)
    response = client.get("/healthz")
    assert response.json()["status"] == "ok"
