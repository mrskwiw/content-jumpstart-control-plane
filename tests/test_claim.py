"""CP-e core — claim_slot composes registry + instance-write into a full claim."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.claim import (
    ClaimResult,
    NoAvailableSlotError,
    claim_slot,
    claim_slot_idempotent,
)
from controlplane.db import create_all
from controlplane.models import Instance, InstanceState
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
        yield RegistryService(s)


class FakeWriter:
    def __init__(self) -> None:
        self.admin: dict | None = None
        self.config: dict[str, str] = {}
        self.grants: list[dict] = []

    def seed_admin(self, *, email, password, user_id=None, must_change_password=True):  # type: ignore[no-untyped-def]
        self.admin = {"email": email, "must_change_password": must_change_password}
        return "admin-uid"

    def set_instance_config(self, key, value):  # type: ignore[no-untyped-def]
        self.config[key] = value

    def grant_credits(self, *, user_id, amount, source, expires_at=None):  # type: ignore[no-untyped-def]
        self.grants.append(
            {"user_id": user_id, "amount": amount, "source": source, "expires_at": expires_at}
        )
        return "lot-id"


def _provision_available_slot(reg: RegistryService, subdomain="slot-a.app.cj.com") -> Instance:
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn=subdomain, slot_id="slot-a"
    )
    rec = InstanceRecord(
        slot_id="slot-a",
        db_provider="supabase",
        db_ref="ref1",
        db_region="us-west-1",
        db_connection_string="postgresql://x",
        render_service_id="srv1",
        render_service_url="https://slot-a.onrender.com",
        subdomain_fqdn=subdomain,
        cert_status=CertStatus.ISSUED,
    )
    reg.record_provisioned(inst.id, rec, secret_ref="secret://slot-a")
    return inst


def _claim(reg, writer, **over):  # type: ignore[no-untyped-def]
    kwargs = dict(
        org_name="Acme",
        billing_email="a@acme.com",
        admin_email="op@acme.com",
        admin_password="temp-value-1",
        plan_id="starter",
        monthly_allowance=1000,
        writer_for=lambda _inst: writer,
    )
    kwargs.update(over)
    return claim_slot(reg, **kwargs)


def test_claim_happy_path_active(registry):
    _provision_available_slot(registry)
    writer = FakeWriter()
    result = _claim(registry, writer)

    assert isinstance(result, ClaimResult)
    assert result.workspace_url == "https://slot-a.app.cj.com"
    # slot bound + ASSIGNED
    inst = registry.get_instance(result.instance_id)
    assert inst.state == InstanceState.ASSIGNED.value
    assert inst.organization_id == result.organization_id
    # admin seeded with forced reset
    assert writer.admin == {"email": "op@acme.com", "must_change_password": True}
    # instance config written
    assert writer.config["plan_id"] == "starter"
    assert writer.config["account_state"] == "active"
    assert writer.config["monthly_credit_allowance"] == "1000"
    assert writer.config["canonical_domain"] == "slot-a.app.cj.com"
    # monthly allowance granted with a 30-day expiry
    assert len(writer.grants) == 1
    grant = writer.grants[0]
    assert grant["source"] == "allowance" and grant["amount"] == 1000
    assert grant["expires_at"] is not None


def test_claim_trial(registry):
    _provision_available_slot(registry)
    writer = FakeWriter()
    _claim(registry, writer, trial=True, trial_credits=3000)

    assert writer.config["account_state"] == "trial"
    assert len(writer.grants) == 1
    grant = writer.grants[0]
    assert grant["source"] == "trial" and grant["amount"] == 3000
    assert grant["expires_at"] is None  # trial grant doesn't expire in-window


def test_claim_trial_records_the_end_date(registry):
    # The trial is bounded by TIME, not credits — the instance's entitlement gate
    # reads this key to know when to close. A missing value means the gate fails
    # OPEN, i.e. an unbounded free trial, so writing it is the whole boundary.
    from datetime import UTC, datetime

    _provision_available_slot(registry)
    writer = FakeWriter()
    _claim(registry, writer, trial=True, trial_credits=3000)

    raw = writer.config.get("trial_ends_at")
    assert raw, "no trial end recorded — the trial would never expire"
    ends = datetime.fromisoformat(raw)
    days = (ends - datetime.now(UTC)).total_seconds() / 86400
    assert 29.9 < days < 30.1, f"expected a 30-day window, got {days:.2f} days"


def test_claim_non_trial_records_no_end_date(registry):
    # A paid account is bounded by credits, not by a clock; an end date here would
    # expire a paying customer.
    _provision_available_slot(registry)
    writer = FakeWriter()
    _claim(registry, writer)

    assert "trial_ends_at" not in writer.config


def test_claim_no_available_slot_raises(registry):
    writer = FakeWriter()
    with pytest.raises(NoAvailableSlotError):
        _claim(registry, writer)


def test_claim_consumes_the_slot(registry):
    _provision_available_slot(registry)
    writer = FakeWriter()
    _claim(registry, writer)
    # pool now empty → a second claim finds nothing
    assert registry.next_available() is None
    with pytest.raises(NoAvailableSlotError):
        _claim(registry, FakeWriter())


def test_claim_records_event(registry):
    from controlplane.models import ProvisioningEvent

    _provision_available_slot(registry)
    _claim(registry, FakeWriter())
    events = registry.session.query(ProvisioningEvent).all()
    assert any(e.event_type == "claim_complete" for e in events)


def test_idempotent_claim_replay_returns_cached_without_second_slot(registry):
    # two slots available; a replayed key must consume only ONE.
    _provision_available_slot(registry, subdomain="slot-a.app.cj.com")
    reg2 = registry.create_pool_instance(
        db_provider="supabase",
        db_org_shard="org1",
        subdomain_fqdn="slot-b.app.cj.com",
        slot_id="slot-b",
    )
    rec = InstanceRecord(
        slot_id="slot-b",
        db_provider="supabase",
        db_ref="ref2",
        db_region="us-west-1",
        db_connection_string="postgresql://y",
        render_service_id="srv2",
        render_service_url="https://slot-b.onrender.com",
        subdomain_fqdn="slot-b.app.cj.com",
        cert_status=CertStatus.ISSUED,
    )
    registry.record_provisioned(reg2.id, rec, secret_ref="secret://slot-b")

    first = claim_slot_idempotent(
        registry,
        idempotency_key="stripe_sess_1",
        org_name="Acme",
        billing_email="a@acme.com",
        admin_email="op@acme.com",
        admin_password="temp-value-1",
        plan_id="starter",
        monthly_allowance=1000,
        writer_for=lambda _inst: FakeWriter(),
    )
    replay = claim_slot_idempotent(
        registry,
        idempotency_key="stripe_sess_1",  # same key
        org_name="Acme",
        billing_email="a@acme.com",
        admin_email="op@acme.com",
        admin_password="temp-value-1",
        plan_id="starter",
        monthly_allowance=1000,
        writer_for=lambda _inst: FakeWriter(),
    )
    assert replay == first  # same result, no new claim
    # exactly one slot consumed; the other is still available
    remaining = registry.next_available()
    assert remaining is not None


def test_claim_issues_control_plane_token_to_instance(registry):
    _provision_available_slot(registry)
    writer = FakeWriter()
    result = _claim(registry, writer)

    # The token is written into the instance's own config for it to use as bearer...
    token = writer.config["control_plane_token"]
    assert token
    # ...and resolves back to the claimed org (only its hash is stored in the registry).
    org = registry.get_organization_by_control_plane_token(token)
    assert org is not None and org.id == result.organization_id
