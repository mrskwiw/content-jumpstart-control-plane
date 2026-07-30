"""CP-e — POST /claim endpoint (composes run_claim over the app)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.db import create_all
from controlplane.main import app, configure
from controlplane.plans import seed_plans
from controlplane.registry import RegistryService
from provisioning.types import CertStatus, InstanceRecord


class FakeWriter:
    def seed_admin(self, *, email, password, user_id=None, must_change_password=True):  # type: ignore[no-untyped-def]
        return "admin-uid"

    def set_instance_config(self, key, value):  # type: ignore[no-untyped-def]
        ...

    def grant_credits(self, *, user_id, amount, source, expires_at=None):  # type: ignore[no-untyped-def]
        return "lot"


def _provision(reg: RegistryService, slot_id: str, sub: str) -> None:
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn=sub, slot_id=slot_id
    )
    rec = InstanceRecord(
        slot_id=slot_id,
        db_provider="supabase",
        db_ref=f"r-{slot_id}",
        db_region="us-west-1",
        db_connection_string="postgresql://x",
        render_service_id=f"srv-{slot_id}",
        render_service_url=f"https://{slot_id}.onrender.com",
        subdomain_fqdn=sub,
        cert_status=CertStatus.ISSUED,
    )
    reg.record_provisioned(inst.id, rec, secret_ref=f"secret://{slot_id}")


@pytest.fixture
def client(available_slots=1):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)
    with factory() as s:
        seed_plans(s)
        reg = RegistryService(s)
        _provision(reg, "slot-a", "a.app.cj.com")
        _provision(reg, "slot-b", "b.app.cj.com")
    configure(app, session_factory=factory, writer_for=lambda _inst: FakeWriter())
    return TestClient(app)


def _body(**over):
    b = {
        "idempotency_key": "sess_1",
        "org_name": "Acme",
        "admin_email": "op@acme.com",
        "plan_id": "starter",
    }
    b.update(over)
    return b


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_claim_success(client):
    resp = client.post("/claim", json=_body())
    assert resp.status_code == 200
    data = resp.json()
    assert data["workspace_url"] == "https://a.app.cj.com"
    assert data["admin_email"] == "op@acme.com"
    assert data["temp_password"]  # issued on first claim
    assert data["organization_id"]


def test_claim_replay_omits_password(client):
    first = client.post("/claim", json=_body()).json()
    replay = client.post("/claim", json=_body()).json()  # same idempotency_key
    assert replay["temp_password"] is None
    assert replay["organization_id"] == first["organization_id"]


def test_claim_unknown_plan_400(client):
    resp = client.post("/claim", json=_body(plan_id="nope", idempotency_key="sess_x"))
    assert resp.status_code == 400


def test_claim_pool_exhausted_503(client):
    # consume both slots, then a third claim finds none
    client.post("/claim", json=_body(idempotency_key="k1"))
    client.post("/claim", json=_body(idempotency_key="k2"))
    resp = client.post("/claim", json=_body(idempotency_key="k3"))
    assert resp.status_code == 503
