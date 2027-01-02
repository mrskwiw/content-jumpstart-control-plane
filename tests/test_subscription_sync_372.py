"""BUGS #372: a subscription must update the workspace's own plan, trial and state.

Claim writes ``account_state`` / ``plan_id`` / ``trial_ends_at`` into the instance's
``instance_config``, and the instance's entitlement gate reads only those. Billing used
to update the registry alone, so a trial customer who subscribed kept their trial
deadline and was locked out when it passed.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import permutations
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
    """Stripe as it is now (``subs``), and the event being delivered."""

    def __init__(self) -> None:
        self.event: dict[str, Any] = {}
        self.subs: dict[str, dict[str, Any]] = {}
        self.down = False

    def construct_event(self, payload: bytes, sig_header: str) -> dict[str, Any]:
        return self.event

    def list_subscriptions(self, customer_id: str) -> list[dict[str, Any]] | None:
        if self.down:
            raise OSError("stripe unreachable")
        return [s for s in self.subs.values() if s["customer"] == customer_id]

    def now(self, status: str, *, sub_id: str = "sub_1", created: int = 1, **kw: Any) -> None:
        """Set a subscription's current state in Stripe."""
        self.subs[sub_id] = _sub(status, sub_id=sub_id, created=created, **kw)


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
def stripe() -> _Stripe:
    return _Stripe()


@pytest.fixture
def deliver(registry: RegistryService, workspace: Engine, stripe: _Stripe):
    """Deliver an event carrying ``status`` (its snapshot, which may be out of date)."""
    writer = InstanceWriter("sqlite://", engine=workspace)
    svc = BillingService(
        registry=registry,
        stripe=stripe,
        grant_credits=_Grant(),
        sync_instance=instance_sync_for(lambda inst: writer),
        now=lambda: datetime(2027, 1, 5, tzinfo=UTC),
    )

    def _deliver(event_id: str, kind: str, status: str, **kw: Any) -> dict[str, Any]:
        stripe.event = _event(event_id, kind, status, **kw)
        return svc.handle_webhook(b"", "")

    return _deliver


def _sub(
    status: str, *, sub_id: str = "sub_1", created: int = 1, price: str = "price_agency"
) -> dict[str, Any]:
    return {
        "id": sub_id,
        "customer": "cus_1",
        "status": status,
        "created": created,
        "items": {"data": [{"price": {"id": price}}]},
    }


def _event(event_id: str, kind: str, status: str, **kw: Any) -> dict[str, Any]:
    return {
        "id": event_id,
        "type": f"customer.subscription.{kind}",
        "data": {"object": _sub(status, **kw)},
    }


def _org(registry: RegistryService, org_id: str) -> Organization:
    o = registry.session.get(Organization, org_id)
    assert o is not None
    return o


def test_subscribing_ends_the_trial_on_the_workspace(deliver, stripe, workspace, org, registry):
    stripe.now("active")
    assert deliver("evt_1", "created", "active")["status"] == "subscription_synced"
    cfg = _config(workspace)
    agency = registry.session.get(Plan, "agency")
    assert agency is not None
    assert cfg["account_state"] == "active" and cfg["plan_id"] == "agency"
    assert cfg["monthly_credit_allowance"] == str(agency.monthly_credit_allowance)
    assert cfg["trial_ends_at"] == ""  # the trial deadline no longer applies


@pytest.mark.parametrize(
    "status,state",
    [
        ("past_due", "past_due"),
        ("unpaid", "past_due"),
        ("canceled", "expired"),  # purchased credits stay spendable until zero
        ("paused", "expired"),  # a Stripe trial that ended with no payment method
    ],
)
def test_a_subscription_that_stops_paying_reaches_both_stores(
    deliver, stripe, workspace, org, registry, status, state
):
    stripe.now("trialing")
    deliver("evt_1", "created", "trialing")
    assert _config(workspace)["account_state"] == "active"
    stripe.now(status)
    deliver("evt_2", "updated", status)
    assert _config(workspace)["account_state"] == state
    assert _org(registry, org).status == "past_due"
    stripe.now("active")  # ...and back, once they pay
    deliver("evt_3", "updated", "active")
    assert _config(workspace)["account_state"] == "active"
    assert _org(registry, org).status == "active"


@pytest.mark.parametrize("status", ["incomplete", "incomplete_expired"])
def test_an_unfinished_first_payment_changes_nothing(
    deliver, stripe, workspace, org, registry, status
):
    before = _org(registry, org).status
    stripe.now(status)
    assert deliver("evt_1", "created", status)["status"] == "no_change"
    cfg = _config(workspace)
    assert cfg["account_state"] == "trial" and cfg["trial_ends_at"] == TRIAL_END
    assert _org(registry, org).status == before


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_any_delivery_order_converges_on_what_stripe_says(
    deliver, stripe, workspace, org, registry, order
):
    # A replacement was created, activated and canceled; the original stays canceled too.
    stripe.now("canceled", sub_id="sub_old", created=1)
    stripe.now("canceled", sub_id="sub_new", created=2)
    events = [("created", "incomplete"), ("updated", "active"), ("deleted", "canceled")]
    for n in order:
        kind, status = events[n]
        deliver(f"evt_{n}", kind, status, sub_id="sub_new", created=2)
    assert _config(workspace)["account_state"] == "expired"
    o = _org(registry, org)
    assert o.status == "past_due" and o.stripe_subscription_id == "sub_new"


@pytest.mark.parametrize("ended", ["canceled", "incomplete", "past_due"])
def test_an_event_for_another_subscription_keeps_the_live_one(
    deliver, stripe, workspace, org, registry, ended
):
    stripe.now("active", sub_id="sub_live", created=1)
    stripe.now(ended, sub_id="sub_other", created=2)
    deliver("evt_1", "updated", ended, sub_id="sub_other", created=2)
    assert _config(workspace)["account_state"] == "active"
    assert _org(registry, org).stripe_subscription_id == "sub_live"


def test_the_newest_of_two_live_subscriptions_sets_the_plan(
    deliver, stripe, workspace, org, registry
):
    stripe.now("active", sub_id="sub_a", created=1, price="price_starter")
    stripe.now("active", sub_id="sub_b", created=2, price="price_agency")
    deliver("evt_1", "updated", "active", sub_id="sub_a", created=1, price="price_starter")
    assert _config(workspace)["plan_id"] == "agency"
    stripe.now("canceled", sub_id="sub_b", created=2)  # the other one is still live
    deliver("evt_2", "deleted", "canceled", sub_id="sub_b", created=2)
    assert _config(workspace)["account_state"] == "active"
    assert _config(workspace)["plan_id"] == "starter"
    assert _org(registry, org).stripe_subscription_id == "sub_a"


def test_a_subscription_tagged_for_another_org_never_counts(
    deliver, stripe, workspace, org, registry
):
    stripe.now("active", sub_id="sub_mine", created=1, price="price_starter")
    stripe.now("active", sub_id="sub_theirs", created=2, price="price_agency")
    stripe.subs["sub_mine"]["metadata"] = {"org_id": org}
    stripe.subs["sub_theirs"]["metadata"] = {"org_id": "someone-else"}
    deliver("evt_1", "updated", "active", sub_id="sub_mine", price="price_starter")
    assert _config(workspace)["plan_id"] == "starter"
    assert _org(registry, org).stripe_subscription_id == "sub_mine"


def test_without_a_stripe_to_ask_the_events_snapshot_is_used(
    deliver, stripe, workspace, org, monkeypatch
):
    monkeypatch.setattr(stripe, "list_subscriptions", lambda customer_id: None)
    deliver("evt_1", "deleted", "active")  # "deleted" means canceled, whatever it carries
    assert _config(workspace)["account_state"] == "expired"


def test_a_late_active_event_cannot_revive_a_deleted_customer(
    deliver, stripe, workspace, org, registry
):
    stripe.now("active")
    deliver("evt_1", "created", "active")
    stripe.subs.clear()  # the customer, and so every subscription, is gone from Stripe
    deliver("evt_2", "deleted", "canceled")
    assert _config(workspace)["account_state"] == "expired"
    deliver("evt_3", "updated", "active")  # older, delivered last
    assert _config(workspace)["account_state"] == "expired"
    assert _org(registry, org).status == "past_due"


def test_a_deletion_after_a_half_saved_activation_still_expires(
    deliver, stripe, workspace, org, registry, monkeypatch
):
    # The workspace was activated but the registry write failed, so no subscription
    # is on record; then the customer was deleted before Stripe redelivered.
    stripe.now("active")
    with monkeypatch.context() as m:

        def fail(*a: Any, **k: Any) -> Any:
            raise OSError("registry write failed")

        m.setattr(registry, "set_organization_billing", fail)
        with pytest.raises(OSError):
            deliver("evt_1", "created", "active")
    registry.session.rollback()
    assert _config(workspace)["account_state"] == "active"
    stripe.subs.clear()
    deliver("evt_1", "created", "active")  # the redelivery
    assert _config(workspace)["account_state"] == "expired"
    assert _org(registry, org).status == "past_due"


def test_a_deleted_customer_who_never_subscribed_keeps_the_trial(deliver, stripe, workspace, org):
    assert deliver("evt_1", "updated", "incomplete")["status"] == "no_change"
    cfg = _config(workspace)
    assert cfg["account_state"] == "trial" and cfg["trial_ends_at"] == TRIAL_END


def test_an_unmapped_price_is_retried_until_it_is_mapped(deliver, stripe, workspace, org, registry):
    stripe.now("active", price="price_new")
    with pytest.raises(BillingRetryError):
        deliver("evt_1", "created", "active", price="price_new")
    assert _config(workspace)["account_state"] == "trial"
    registry.session.get(Plan, "agency").stripe_price_id_month = "price_new"
    registry.session.commit()
    deliver("evt_1", "created", "active", price="price_new")
    assert _config(workspace)["plan_id"] == "agency"


def test_stripe_being_unreachable_is_retried_not_recorded(
    deliver, stripe, workspace, org, registry
):
    stripe.now("active")
    stripe.down = True
    with pytest.raises(BillingRetryError):
        deliver("evt_1", "created", "active")
    assert registry.get_idempotency("evt_1") is None
    assert _config(workspace)["account_state"] == "trial"


def test_a_failed_workspace_write_is_retried_not_recorded(registry, stripe, org):
    class Down:
        def apply_billing_state(self, values: dict[str, str]) -> None:
            raise OSError("instance DB unreachable")

    stripe.now("active")
    stripe.event = _event("evt_1", "created", "active")
    svc = BillingService(
        registry=registry,
        stripe=stripe,
        grant_credits=_Grant(),
        sync_instance=instance_sync_for(lambda inst: Down()),  # type: ignore[arg-type,return-value]
    )
    with pytest.raises(BillingRetryError):
        svc.handle_webhook(b"", "")
    assert registry.get_idempotency("evt_1") is None  # Stripe's redelivery is applied afresh
    assert _org(registry, org).stripe_subscription_id is None


def test_a_retry_after_the_registry_failed_still_updates_the_registry(
    deliver, stripe, workspace, org, registry, monkeypatch
):
    stripe.now("active")
    real = registry.set_organization_billing

    def fail_once(*a: Any, **k: Any) -> Any:
        monkeypatch.setattr(registry, "set_organization_billing", real)
        raise OSError("registry write failed")

    monkeypatch.setattr(registry, "set_organization_billing", fail_once)
    with pytest.raises(OSError):
        deliver("evt_1", "created", "active")
    deliver("evt_1", "created", "active")  # Stripe's redelivery
    o = _org(registry, org)
    assert o.plan_id == "agency" and o.stripe_subscription_id == "sub_1"


def test_a_deprovisioned_workspace_is_skipped(deliver, stripe, workspace, org, registry):
    inst = registry.list_organization_instances(org)[0]
    inst.deprovisioned_at = datetime(2027, 1, 2, tzinfo=UTC)
    registry.session.commit()
    stripe.now("active")
    assert deliver("evt_1", "created", "active")["status"] == "subscription_synced"
    assert _config(workspace)["account_state"] == "trial"


def test_the_org_is_locked_before_stripe_is_read(deliver, stripe, org, registry, monkeypatch):
    """Reading first would let an older answer be written after a newer one."""
    calls: list[str] = []
    real_lock, real_list = registry.lock_organization, stripe.list_subscriptions
    monkeypatch.setattr(
        registry, "lock_organization", lambda o: (calls.append("lock"), real_lock(o))[1]
    )
    monkeypatch.setattr(
        stripe, "list_subscriptions", lambda c: (calls.append("read"), real_list(c))[1]
    )
    stripe.now("active")
    deliver("evt_1", "created", "active")
    assert calls == ["lock", "read"]


def test_the_allowance_is_decided_and_saved_under_one_lock(stripe, org, registry, monkeypatch):
    """Two same-tier invoices at once must not both see "nothing granted yet"."""
    calls: list[str] = []
    for name in ("lock_organization", "record_allowance_granted", "record_event"):
        real = getattr(registry, name)

        def spy(*a: Any, _name: str = name, _real: Any = real, **k: Any) -> Any:
            calls.append(_name)
            return _real(*a, **k)

        monkeypatch.setattr(registry, name, spy)

    def grant(*a: Any, **k: Any) -> str:
        calls.append("grant")
        return "lot"

    line = {"amount": 50000, "price": {"id": "price_starter"}}
    stripe.event = {
        "id": "evt_1",
        "type": "invoice.paid",
        "data": {
            "object": {
                "id": "in_1",
                "customer": "cus_1",
                "billing_reason": "subscription_create",
                "lines": {"data": [line]},
            }
        },
    }
    svc = BillingService(
        registry=registry, stripe=stripe, grant_credits=grant, sync_instance=lambda i, v: None
    )
    assert svc.handle_webhook(b"", "")["status"] == "granted"
    # record_event commits, which releases the lock: the decision is saved first.
    assert calls == [
        "lock_organization",
        "grant",
        "record_allowance_granted",
        "record_event",
    ]


def test_the_gateway_lists_every_subscription_as_plain_data(monkeypatch):
    import stripe as sdk

    from controlplane.stripe_gateways import StripeWebhookGateway

    seen: dict[str, Any] = {}

    def fake_list(**kw: Any) -> Any:
        seen.update(kw)
        return sdk.ListObject.construct_from(
            {
                "object": "list",
                "has_more": False,
                "url": "/v1/subscriptions",
                "data": [{"object": "subscription", **_sub("canceled")}],
            },
            "k",
        )

    monkeypatch.setattr(sdk.Subscription, "list", fake_list)
    gw = StripeWebhookGateway(api_key="k", webhook_secret="w")  # pragma: allowlist secret
    subs = gw.list_subscriptions("cus_1")
    assert seen["customer"] == "cus_1" and seen["status"] == "all"  # ended ones included
    assert subs is not None and type(subs[0]) is dict
    assert subs[0]["items"]["data"][0]["price"]["id"] == "price_agency"

    def missing(**kw: Any) -> Any:
        raise sdk.InvalidRequestError("No such customer", "customer", code="resource_missing")

    monkeypatch.setattr(sdk.Subscription, "list", missing)
    assert gw.list_subscriptions("cus_gone") == []
