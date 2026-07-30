"""CP-e — claim service: plan lookup + temp password + idempotent replay semantics."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.claim_service import UnknownPlanError, run_claim
from controlplane.db import create_all
from controlplane.models import InstanceState
from controlplane.plans import seed_plans
from controlplane.registry import RegistryService
from provisioning.types import CertStatus, InstanceRecord


@pytest.fixture
def registry() -> Iterator[RegistryService]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)
    with factory() as s:
        seed_plans(s)  # Starter/Freelancer/Agency
        yield RegistryService(s)


class FakeWriter:
    def __init__(self) -> None:
        self.seeded_password: str | None = None
        self.config: dict[str, str] = {}
        self.grants: list[dict] = []

    def seed_admin(self, *, email, password, user_id=None, must_change_password=True):  # type: ignore[no-untyped-def]
        self.seeded_password = password
        return "admin-uid"

    def set_instance_config(self, key, value):  # type: ignore[no-untyped-def]
        self.config[key] = value

    def grant_credits(self, *, user_id, amount, source, expires_at=None):  # type: ignore[no-untyped-def]
        self.grants.append({"amount": amount, "source": source})
        return "lot"


def _provision(reg: RegistryService, slot_id: str, sub: str) -> None:
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn=sub, slot_id=slot_id
    )
    rec = InstanceRecord(
        slot_id=slot_id,
        db_provider="supabase",
        db_ref=f"ref-{slot_id}",
        db_region="us-west-1",
        db_connection_string="postgresql://x",
        render_service_id=f"srv-{slot_id}",
        render_service_url=f"https://{slot_id}.onrender.com",
        subdomain_fqdn=sub,
        cert_status=CertStatus.ISSUED,
    )
    reg.record_provisioned(inst.id, rec, secret_ref=f"secret://{slot_id}")


def test_first_claim_returns_temp_password_and_uses_plan_allowance(registry):
    _provision(registry, "slot-a", "a.app.cj.com")
    writer = FakeWriter()
    res = run_claim(
        registry,
        idempotency_key="sess_1",
        org_name="Acme",
        admin_email="op@acme.com",
        plan_id="agency",  # 6000 monthly credits
        writer_for=lambda _inst: writer,
    )
    assert res.temp_password and len(res.temp_password) > 10
    assert res.claim.workspace_url == "https://a.app.cj.com"
    # the seeded admin password is exactly the returned temp password
    assert writer.seeded_password == res.temp_password
    # allowance grant comes from the plan (Agency = 6000)
    assert writer.grants == [{"amount": 6000, "source": "allowance"}]
    assert writer.config["plan_id"] == "agency"


def test_trial_grants_3000(registry):
    _provision(registry, "slot-a", "a.app.cj.com")
    writer = FakeWriter()
    res = run_claim(
        registry,
        idempotency_key="sess_t",
        org_name="Acme",
        admin_email="op@acme.com",
        plan_id="starter",
        writer_for=lambda _inst: writer,
        trial=True,
    )
    assert res.claim is not None
    assert writer.config["account_state"] == "trial"
    assert writer.grants == [{"amount": 3000, "source": "trial"}]


def test_replay_returns_cached_no_password_no_second_slot(registry):
    _provision(registry, "slot-a", "a.app.cj.com")
    _provision(registry, "slot-b", "b.app.cj.com")

    first = run_claim(
        registry,
        idempotency_key="sess_1",
        org_name="Acme",
        admin_email="op@acme.com",
        plan_id="starter",
        writer_for=lambda _inst: FakeWriter(),
    )
    replay = run_claim(
        registry,
        idempotency_key="sess_1",  # same
        org_name="Acme",
        admin_email="op@acme.com",
        plan_id="starter",
        writer_for=lambda _inst: FakeWriter(),
    )
    assert replay.claim == first.claim
    assert replay.temp_password is None  # not re-issued
    # only one slot consumed
    assert registry.get_instance(first.claim.instance_id).state == InstanceState.ASSIGNED.value
    assert registry.next_available() is not None


def test_unknown_plan_raises(registry):
    _provision(registry, "slot-a", "a.app.cj.com")
    with pytest.raises(UnknownPlanError):
        run_claim(
            registry,
            idempotency_key="sess_x",
            org_name="Acme",
            admin_email="op@acme.com",
            plan_id="nonexistent",
            writer_for=lambda _inst: FakeWriter(),
        )
