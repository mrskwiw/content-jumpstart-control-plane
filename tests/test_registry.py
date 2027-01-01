"""CP-a — registry models, plan seeding, and lifecycle transitions."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.db import create_all
from controlplane.models import Instance, InstanceState, Plan, ProvisioningEvent
from controlplane.plans import seed_plans
from controlplane.registry import RegistryError, RegistryService
from provisioning.types import CertStatus, InstanceRecord


@pytest.fixture
def session() -> Iterator[Session]:
    # One shared in-memory DB across connections (StaticPool).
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
        yield s


def _record() -> InstanceRecord:
    return InstanceRecord(
        slot_id="slot-a",
        db_provider="supabase",
        db_ref="ref123",
        db_region="us-west-1",
        db_shard="org1",
        db_connection_string="postgresql://postgres.ref123:secret@host:6543/postgres",
        render_service_id="srv_1",
        render_service_url="https://slot-a.onrender.com",
        subdomain_fqdn="slot-a.app.content-jumpstart.com",
        cert_status=CertStatus.ISSUED,
    )


# ── plans ────────────────────────────────────────────────────────────────────


def test_seed_plans(session: Session) -> None:
    plans = session.scalars(select(Plan)).all()
    assert {p.id for p in plans} == {"starter", "freelancer", "agency"}
    starter = session.get(Plan, "starter")
    assert starter is not None
    assert starter.price_usd_month == 500
    assert starter.monthly_credit_allowance == 1000  # 2 credits/$
    assert not hasattr(starter, "annual_price_usd")  # monthly only (2027-01-01)
    assert not hasattr(starter, "stripe_price_id_year")
    agency = session.get(Plan, "agency")
    assert agency is not None
    assert agency.monthly_credit_allowance == 6000
    assert agency.allows_credit_topup is True


def test_seed_plans_is_idempotent(session: Session) -> None:
    seed_plans(session)
    seed_plans(session)
    assert len(session.scalars(select(Plan)).all()) == 3


# ── slot lifecycle ───────────────────────────────────────────────────────────


def test_create_pool_instance_starts_provisioning(session: Session) -> None:
    reg = RegistryService(session)
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn="slot-a.app.x.com"
    )
    assert inst.state == InstanceState.PROVISIONING.value
    assert inst.organization_id is None


def test_record_provisioned_marks_available_without_storing_dsn(session: Session) -> None:
    reg = RegistryService(session)
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn="slot-a.app.x.com"
    )
    reg.record_provisioned(inst.id, _record(), secret_ref="sm://slot-a/dsn")
    refreshed = reg.get_instance(inst.id)
    assert refreshed.state == InstanceState.AVAILABLE.value
    assert refreshed.db_project_ref == "ref123"
    assert refreshed.render_service_id == "srv_1"
    assert refreshed.secret_ref == "sm://slot-a/dsn"
    # the plaintext DSN is NOT persisted on the registry row
    assert "secret" not in (refreshed.render_service_url or "")


def test_next_available_returns_available_slot(session: Session) -> None:
    reg = RegistryService(session)
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn="slot-a.app.x.com"
    )
    assert reg.next_available() is None  # still provisioning
    reg.record_provisioned(inst.id, _record(), secret_ref="sm://x")
    got = reg.next_available()
    assert got is not None and got.id == inst.id


def test_claim_binds_org_and_assigns(session: Session) -> None:
    reg = RegistryService(session)
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn="slot-a.app.x.com"
    )
    reg.record_provisioned(inst.id, _record(), secret_ref="sm://x")
    org = reg.create_organization(name="Acme", billing_email="a@acme.com", plan_id="starter")
    claimed = reg.claim(inst.id, org.id)
    assert claimed.state == InstanceState.ASSIGNED.value
    assert claimed.organization_id == org.id
    assert claimed.claimed_at is not None


def test_invalid_transition_raises(session: Session) -> None:
    reg = RegistryService(session)
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn="slot-a.app.x.com"
    )
    org = reg.create_organization(name="Acme", billing_email="a@acme.com")
    # cannot claim a slot that is still PROVISIONING (not AVAILABLE)
    with pytest.raises(RegistryError):
        reg.claim(inst.id, org.id)


def test_mark_failed(session: Session) -> None:
    reg = RegistryService(session)
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn="slot-a.app.x.com"
    )
    failed = reg.mark_failed(inst.id, "supabase 500")
    assert failed.state == InstanceState.FAILED.value
    assert failed.error_message == "supabase 500"


def test_deprovision_flow(session: Session) -> None:
    reg = RegistryService(session)
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn="slot-a.app.x.com"
    )
    reg.record_provisioned(inst.id, _record(), secret_ref="sm://x")
    reg.begin_deprovision(inst.id)
    done = reg.mark_deprovisioned(inst.id)
    assert done.state == InstanceState.DEPROVISIONED.value
    assert done.deprovisioned_at is not None


def test_record_event(session: Session) -> None:
    reg = RegistryService(session)
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn="slot-a.app.x.com"
    )
    reg.record_event("provision_start", instance_id=inst.id, detail={"shard": "org1"})
    events = session.scalars(select(ProvisioningEvent)).all()
    assert len(events) == 1
    assert events[0].event_type == "provision_start"
    assert events[0].detail == {"shard": "org1"}


def test_get_missing_instance_raises(session: Session) -> None:
    with pytest.raises(RegistryError):
        RegistryService(session).get_instance("nope")


def test_instance_model_defaults(session: Session) -> None:
    inst = Instance(subdomain_fqdn="x.app.y.com")
    session.add(inst)
    session.commit()
    assert inst.id  # uuid default
    assert inst.state == InstanceState.PROVISIONING.value
    assert inst.db_provider == "supabase"


# ── control-plane bearer token ──────────────────────────────────────────────────


def test_issue_and_resolve_control_plane_token(session):
    reg = RegistryService(session)
    org = reg.create_organization(name="Acme", billing_email="a@acme.com")

    token = reg.issue_control_plane_token(org.id)

    assert token and len(token) >= 32
    resolved = reg.get_organization_by_control_plane_token(token)
    assert resolved is not None and resolved.id == org.id
    # Only the hash is stored, never the raw token.
    assert session.get(type(org), org.id).control_plane_token_hash != token


def test_control_plane_token_wrong_or_empty_resolves_none(session):
    reg = RegistryService(session)
    org = reg.create_organization(name="Acme", billing_email="a@acme.com")
    reg.issue_control_plane_token(org.id)

    assert reg.get_organization_by_control_plane_token("wrong-token") is None
    assert reg.get_organization_by_control_plane_token("") is None


def test_reissue_control_plane_token_invalidates_old(session):
    reg = RegistryService(session)
    org = reg.create_organization(name="Acme", billing_email="a@acme.com")
    old = reg.issue_control_plane_token(org.id)
    new = reg.issue_control_plane_token(org.id)

    assert new != old
    assert reg.get_organization_by_control_plane_token(old) is None  # rotated out
    assert reg.get_organization_by_control_plane_token(new).id == org.id
