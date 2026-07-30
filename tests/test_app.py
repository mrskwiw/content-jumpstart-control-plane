"""CP-a — FastAPI app skeleton."""

from __future__ import annotations

from fastapi.testclient import TestClient

from controlplane.main import app


def test_health() -> None:
    resp = TestClient(app).get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
