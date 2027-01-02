"""BUGS #372: a subscription must update the workspace's own plan, trial and state.

Claim writes ``account_state`` / ``plan_id`` / ``trial_ends_at`` into the instance's
``instance_config``, and the instance's entitlement gate reads only those. Billing used
to update the registry alone, so a trial customer who subscribed kept their trial
deadline and was locked out when it passed.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.billing import BillingRetryError, BillingService, instance_sync_for
from controlplane.db import create_all
from controlplane.instance_writer import InstanceWriter
from controlplane.models import Instance, Organization, Plan
from controlplane.plans import seed_plans
from controlplane.registry import RegistryService

_INSTANCE_SCHEMA = [
    """CREATE TABLE instance_config (
        key TEXT PRIMARY KEY, value TEXT, is_encrypted BOOLEAN,
        created_at TIMESTAMP, updated_at TIMESTAMP)""",
]
TRIAL_END = "2027-01-31T00:00:00+00:00"


@pytest.fixture
def registry() -> Iterator[RegistryService]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)
    with factory() as s:
        seed_plans(s)
        s.get(Plan, "agency").stripe_price_id_month = "price_agency"  # type: ignore[union-attr]
        s.get(Plan, "starter").stripe_price_id_month = "price_starter"  # type: ignore[union-attr]
        s.commit()
        yield RegistryService(s)


@pytest.fixture
def workspace() -> Engine:
    """The instance DB, as claim left it for a trial."""
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    with eng.begin() as conn:
        for ddl in _INSTANCE_SCHEMA:
            conn.execute(text(ddl))
    writer = InstanceWriter("sqlite://", engine=eng)
    writer.set_instance_config("account_state", "trial")
    writer.set_instance_config("plan_id", "starter")
    writer.set_instance_config("monthly_credit_allowance", "1000")
    writer.set_instance_config("trial_ends_at", TRIAL_END)
    return eng


def _config(eng: Engine) -> dict[str, str]:
    with eng.begin() as conn:
        rows = conn.execute(text("SELECT key, value FROM instance_config")).all()
    return {k: v for k, v in rows}


class _Stripe:
    def __init__(self) -> None:
        self.event: dict[str, Any] = {}

    def construct_event(self, payload: bytes, sig_header: str) -> dict[str, Any]:
        return self.event


class _Grant:
    def __call__(
        self, instance: Instance, amount: int, source: str, expires_at: Any, *, key: str = ""
    ) -> str:
        return "lot"


@pytest.fixture
def org(registry: RegistryService) -> str:
    o = registry.create_organization(name="Acme", billing_email="a@acme.com", plan_id="starter")
    inst = registry.create_pool_instance(
        db_provider="neon",
        db_org_shard="org1",
        subdomain_fqdn="slot-a.app.cj.com",
        slot_id="slot-a",
    )
    inst.organization_id = o.id
    o.stripe_customer_id = "cus_1"
    registry.session.commit()
    return o.id


@pytest.fixture
def bill(registry: RegistryService, workspace: Engine):
    """Deliver one event through a BillingService whose instance writes hit ``workspace``."""
    stripe = _Stripe()
    writer = InstanceWriter("sqlite://", engine=workspace)
    svc = BillingService(
        registry=registry,
        stripe=stripe,
        grant_credits=_Grant(),
        sync_instance=instance_sync_for(lambda inst: writer),
        now=lambda: datetime(2027, 1, 5, tzinfo=UTC),
    )

    def deliver(event: dict[str, Any]) -> dict[str, Any]:
        stripe.event = event
        return svc.handle_webhook(b"", "")

    return deliver


def _sub_event(
    event_id: str,
    etype: str,
    status: str,
    *,
    created: int,
    price: str = "price_agency",
    sub_id: str = "sub_1",
) -> dict[str, Any]:
    return {
        "id": event_id,
        "type": etype,
        "created": created,
        "data": {
            "object": {
                "id": sub_id,
                "customer": "cus_1",
                "status": status,
                "items": {"data": [{"price": {"id": price}}]},
            }
        },
    }


def test_subscribing_ends_the_trial_on_the_workspace(bill, workspace, org, registry):
    bill(_sub_event("evt_1", "customer.subscription.created", "active", created=100))
    cfg = _config(workspace)
    assert cfg["account_state"] == "active"
    assert cfg["plan_id"] == "agency"
    agency = registry.session.get(Plan, "agency")
    assert agency is not None
    assert cfg["monthly_credit_allowance"] == str(agency.monthly_credit_allowance)
    assert cfg["trial_ends_at"] == ""  # the trial deadline no longer applies


@pytest.mark.parametrize("status", ["past_due", "unpaid"])
def test_a_failing_subscription_blocks_spending_on_the_workspace(bill, workspace, org, status):
    bill(_sub_event("evt_1", "customer.subscription.created", "active", created=100))
    bill(_sub_event("evt_2", "customer.subscription.updated", status, created=200))
    assert _config(workspace)["account_state"] == "past_due"


@pytest.mark.parametrize("status", ["incomplete", "incomplete_expired"])
def test_an_unfinished_first_payment_leaves_the_trial_alone(bill, workspace, org, status):
    bill(_sub_event("evt_1", "customer.subscription.created", status, created=100))
    cfg = _config(workspace)
    assert cfg["account_state"] == "trial" and cfg["trial_ends_at"] == TRIAL_END


def test_a_late_older_event_never_undoes_a_newer_one(bill, workspace, org):
    # Stripe doesn't guarantee order: the past_due snapshot from t=100 lands after active at t=200.
    bill(_sub_event("evt_new", "customer.subscription.updated", "active", created=200))
    result = bill(_sub_event("evt_old", "customer.subscription.updated", "past_due", created=100))
    assert result["status"] == "stale"
    assert _config(workspace)["account_state"] == "active"


def test_cancelling_lets_the_workspace_spend_down_what_it_bought(bill, workspace, org):
    bill(_sub_event("evt_1", "customer.subscription.created", "active", created=100))
    bill(_sub_event("evt_2", "customer.subscription.deleted", "canceled", created=200))
    # "expired": no live subscription; purchased credits stay spendable until zero.
    assert _config(workspace)["account_state"] == "expired"


def test_deleting_an_old_subscription_leaves_the_current_one_alone(bill, workspace, org, registry):
    bill(
        _sub_event(
            "evt_1", "customer.subscription.created", "active", created=100, sub_id="sub_new"
        )
    )
    result = bill(
        _sub_event(
            "evt_2", "customer.subscription.deleted", "canceled", created=200, sub_id="sub_old"
        )
    )
    assert result["status"] == "not_current_subscription"
    assert _config(workspace)["account_state"] == "active"
    assert registry.session.get(Organization, org).stripe_subscription_id == "sub_new"


def test_a_failed_workspace_write_is_retried_not_recorded(registry, org):
    class Down:
        def apply_billing_state(
            self, values: dict[str, str], *, as_of: datetime, event_id: str
        ) -> str:
            raise OSError("instance DB unreachable")

    stripe = _Stripe()
    stripe.event = _sub_event("evt_1", "customer.subscription.created", "active", created=100)
    svc = BillingService(
        registry=registry,
        stripe=stripe,
        grant_credits=_Grant(),
        sync_instance=instance_sync_for(lambda inst: Down()),  # type: ignore[arg-type,return-value]
    )
    with pytest.raises(BillingRetryError):
        svc.handle_webhook(b"", "")
    assert registry.get_idempotency("evt_1") is None  # Stripe's redelivery is applied afresh


def test_a_deprovisioned_workspace_is_skipped(bill, workspace, org, registry):
    inst = registry.list_organization_instances(org)[0]
    inst.deprovisioned_at = datetime(2027, 1, 2, tzinfo=UTC)
    registry.session.commit()
    result = bill(_sub_event("evt_1", "customer.subscription.created", "active", created=100))
    assert result["status"] == "subscription_synced"
    assert _config(workspace)["account_state"] == "trial"


def test_billing_state_is_written_together_behind_a_watermark(workspace):
    writer = InstanceWriter("sqlite://", engine=workspace)
    t1, t2 = datetime(2027, 1, 1, tzinfo=UTC), datetime(2027, 1, 2, tzinfo=UTC)
    first = {"account_state": "active", "plan_id": "agency"}
    assert writer.apply_billing_state(first, as_of=t2, event_id="evt_a") == "applied"
    older = {"account_state": "past_due"}
    assert writer.apply_billing_state(older, as_of=t1, event_id="evt_b") == "stale"
    # The same event again (a retry): it already took, so the caller may finish its work.
    assert writer.apply_billing_state(first, as_of=t2, event_id="evt_a") == "replayed"
    cfg = _config(workspace)
    assert cfg["account_state"] == "active" and cfg["plan_id"] == "agency"
    # A different event in the same second is a real change, not a replay.
    cancel = {"account_state": "expired"}
    assert writer.apply_billing_state(cancel, as_of=t2, event_id="evt_c") == "applied"
    assert _config(workspace)["account_state"] == "expired"


# ── Codex round 1 on #372 ────────────────────────────────────────────────────────


def test_a_retry_after_the_registry_failed_still_updates_the_registry(
    registry, workspace, org, monkeypatch
):
    stripe = _Stripe()
    writer = InstanceWriter("sqlite://", engine=workspace)
    svc = BillingService(
        registry=registry,
        stripe=stripe,
        grant_credits=_Grant(),
        sync_instance=instance_sync_for(lambda inst: writer),
    )
    stripe.event = _sub_event("evt_up", "customer.subscription.created", "active", created=100)
    real = registry.set_organization_billing

    def fail_once(*a: Any, **k: Any) -> Any:
        monkeypatch.setattr(registry, "set_organization_billing", real)
        raise OSError("registry write failed")

    monkeypatch.setattr(registry, "set_organization_billing", fail_once)
    with pytest.raises(OSError):
        svc.handle_webhook(b"", "")
    assert _config(workspace)["account_state"] == "active"  # the workspace took it

    result = svc.handle_webhook(b"", "")  # Stripe's redelivery
    assert result["status"] == "subscription_synced"
    o = registry.session.get(Organization, org)
    assert o.plan_id == "agency" and o.stripe_subscription_id == "sub_1"


def test_a_replacements_active_update_is_adopted_before_its_creation_arrives(
    bill, workspace, org, registry
):
    bill(
        _sub_event(
            "evt_1", "customer.subscription.created", "active", created=100, sub_id="sub_old"
        )
    )
    bill(
        _sub_event(
            "evt_2", "customer.subscription.deleted", "canceled", created=200, sub_id="sub_old"
        )
    )
    result = bill(
        _sub_event(
            "evt_4", "customer.subscription.updated", "active", created=400, sub_id="sub_new"
        )
    )
    assert result["status"] == "subscription_synced"
    assert _config(workspace)["account_state"] == "active"
    # Its late, older "incomplete" creation changes nothing.
    late = bill(
        _sub_event(
            "evt_3", "customer.subscription.created", "incomplete", created=300, sub_id="sub_new"
        )
    )
    assert late["status"] in ("subscription_synced", "stale")
    assert _config(workspace)["account_state"] == "active"
    assert registry.session.get(Organization, org).stripe_subscription_id == "sub_new"


def test_a_delayed_incomplete_creation_never_reclaims_the_live_subscription(
    bill, workspace, org, registry
):
    bill(
        _sub_event(
            "evt_1", "customer.subscription.created", "active", created=200, sub_id="sub_live"
        )
    )
    result = bill(
        _sub_event(
            "evt_0", "customer.subscription.created", "incomplete", created=100, sub_id="sub_stray"
        )
    )
    assert result["status"] == "not_current_subscription"
    o = registry.session.get(Organization, org)
    assert o.stripe_subscription_id == "sub_live" and o.status == "active"
    # ...so the live subscription's later cancellation still lands.
    bill(
        _sub_event(
            "evt_2", "customer.subscription.deleted", "canceled", created=300, sub_id="sub_live"
        )
    )
    assert _config(workspace)["account_state"] == "expired"


def test_an_incomplete_first_subscription_is_remembered_without_blocking_the_trial(
    bill, workspace, org, registry
):
    bill(_sub_event("evt_1", "customer.subscription.created", "incomplete", created=100))
    o = registry.session.get(Organization, org)
    assert o.stripe_subscription_id == "sub_1"
    assert o.status != "past_due"  # an unfinished first payment isn't a failed one
    bill(_sub_event("evt_2", "customer.subscription.updated", "active", created=200))
    assert _config(workspace)["account_state"] == "active"
