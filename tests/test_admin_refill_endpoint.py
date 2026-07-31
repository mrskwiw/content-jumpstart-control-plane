"""CP-c wiring — the admin-only warm-pool refill trigger (``POST /admin/refill``)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.db import create_all
from controlplane.main import app, configure

_ADMIN = "admin-secret-token"


def _factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    create_all(engine)
    return sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)


@pytest.fixture
def client_with_runner():
    """App wired with a fake refill runner that records its target and returns it."""
    calls: list[int] = []

    def runner(target: int) -> int:
        calls.append(target)
        return target  # pretend we added exactly `target` slots

    configure(
        app,
        session_factory=_factory(),
        writer_for=lambda _i: None,  # type: ignore[arg-type,return-value]
        refill_runner=runner,
        admin_token=_ADMIN,
    )
    return TestClient(app), calls


def _hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_refill_authed_runs_and_returns_added(client_with_runner):
    client, calls = client_with_runner
    r = client.post("/admin/refill", json={"target": 3}, headers=_hdr(_ADMIN))
    assert r.status_code == 200, r.text
    assert r.json() == {"added": 3, "target": 3}
    assert calls == [3]  # the runner actually fired


def test_refill_missing_token_is_401(client_with_runner):
    client, calls = client_with_runner
    r = client.post("/admin/refill", json={"target": 1})
    assert r.status_code == 401
    assert calls == []  # never ran without auth


def test_refill_bad_token_is_401(client_with_runner):
    client, calls = client_with_runner
    r = client.post("/admin/refill", json={"target": 1}, headers=_hdr("wrong"))
    assert r.status_code == 401
    assert calls == []


def test_refill_negative_target_is_400(client_with_runner):
    client, calls = client_with_runner
    r = client.post("/admin/refill", json={"target": -1}, headers=_hdr(_ADMIN))
    assert r.status_code == 400
    assert calls == []


def test_refill_no_admin_token_configured_is_503():
    # No admin token set ⇒ endpoint is closed (fail safe), not open.
    configure(
        app,
        session_factory=_factory(),
        writer_for=lambda _i: None,  # type: ignore[arg-type,return-value]
        refill_runner=lambda t: t,
        admin_token="",
    )
    client = TestClient(app)
    r = client.post("/admin/refill", json={"target": 1}, headers=_hdr(_ADMIN))
    assert r.status_code == 503


def test_refill_provisioning_unconfigured_is_503():
    # Admin token present but no runner (no cloud creds) ⇒ 503 provisioning-not-configured.
    configure(
        app,
        session_factory=_factory(),
        writer_for=lambda _i: None,  # type: ignore[arg-type,return-value]
        refill_runner=None,
        admin_token=_ADMIN,
    )
    client = TestClient(app)
    r = client.post("/admin/refill", json={"target": 1}, headers=_hdr(_ADMIN))
    assert r.status_code == 503
