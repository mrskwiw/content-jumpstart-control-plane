"""BILLING-01 — Stripe webhook handler applies events to registry + credit ledger.

Fully dependency-injected: a fake Stripe gateway (no SDK / no live account) and a
recording credit-grant callable (no real instance DB). Only the final end-to-end
smoke test would need live Stripe.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.billing import BillingService, StripeSignatureError
from controlplane.db import create_all
from controlplane.models import Instance, Organization, OrgStatus, Plan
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
        reg = RegistryService(s)
        seed_plans(s)
        # Map the Starter plan to a Stripe price id.
        s.get(Plan, "starter").stripe_price_id_month = "price_starter_m"
        s.commit()
        yield reg


class FakeStripe:
    def __init__(self, event: dict[str, Any] | None = None, *, raise_sig: bool = False) -> None:
        self.event = event
        self.raise_sig = raise_sig

    def construct_event(self, payload: bytes, sig_header: str) -> dict[str, Any]:
        if self.raise_sig:
            raise StripeSignatureError("bad signature")
        assert self.event is not None
        return self.event

    def list_subscriptions(self, customer_id: str) -> list[dict[str, Any]] | None:
        return None


class RecordingGrant:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        instance: Instance,
        amount: int,
        source: str,
        expires_at: datetime | None,
        *,
        key: str = "",
    ) -> str:
        self.calls.append(
            {"instance": instance.id, "amount": amount, "source": source, "expires_at": expires_at}
        )
        return f"lot-{len(self.calls)}"


def _org_with_instance(reg: RegistryService, *, customer="cus_123", plan_id="starter") -> str:
    org = reg.create_organization(
        name="Acme", billing_email="a@acme.com", plan_id=plan_id, stripe_customer_id=customer
    )
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn="slot-a.app", slot_id="slot-a"
    )
    reg.record_provisioned(
        inst.id,
        InstanceRecord(
            slot_id="slot-a",
            db_provider="supabase",
            db_ref="ref1",
            db_region="us-west-1",
            db_connection_string="postgresql://x",
            render_service_id="srv1",
            render_service_url="https://slot-a.onrender.com",
            subdomain_fqdn="slot-a.app",
            cert_status=CertStatus.ISSUED,
        ),
        secret_ref="secret://slot-a",
    )
    reg.claim(inst.id, org.id)
    return org.id


def _service(reg, event=None, grant=None, *, raise_sig=False, now=None):
    return BillingService(
        registry=reg,
        stripe=FakeStripe(event, raise_sig=raise_sig),
        grant_credits=grant or RecordingGrant(),
        now=now or (lambda: datetime(2026, 7, 30, tzinfo=UTC)),
    )


_INVOICE_PAID = {"id": "evt_1", "type": "invoice.paid", "data": {"object": {"customer": "cus_123"}}}


def test_invoice_paid_grants_monthly_allowance(registry):
    _org_with_instance(registry)
    grant = RecordingGrant()
    svc = _service(registry, _INVOICE_PAID, grant)

    result = svc.handle_webhook(b"{}", "sig")

    assert result["status"] == "granted"
    assert result["amount"] == 1000  # Starter allowance
    assert len(grant.calls) == 1
    assert grant.calls[0]["amount"] == 1000
    assert grant.calls[0]["source"] == "allowance"
    # 30-day expiry from the injected now (2026-07-30 -> 2026-08-29).
    assert grant.calls[0]["expires_at"] == datetime(2026, 8, 29, tzinfo=UTC)


def test_invoice_paid_is_idempotent_by_event_id(registry):
    _org_with_instance(registry)
    grant = RecordingGrant()
    svc = _service(registry, _INVOICE_PAID, grant)

    first = svc.handle_webhook(b"{}", "sig")
    second = svc.handle_webhook(b"{}", "sig")  # same event id replayed

    assert first == second
    assert len(grant.calls) == 1  # granted exactly once


def test_invoice_paid_unknown_customer_no_grant(registry):
    grant = RecordingGrant()
    svc = _service(registry, _INVOICE_PAID, grant)  # no org created

    result = svc.handle_webhook(b"{}", "sig")

    assert result["status"] == "no_org"
    assert grant.calls == []


def test_subscription_created_sets_plan_and_active(registry):
    org_id = _org_with_instance(registry, plan_id=None)
    event = {
        "id": "evt_sub",
        "type": "customer.subscription.created",
        "data": {
            "object": {
                "id": "sub_1",
                "customer": "cus_123",
                "status": "active",
                "items": {"data": [{"price": {"id": "price_starter_m"}}]},
            }
        },
    }
    svc = _service(registry, event)

    result = svc.handle_webhook(b"{}", "sig")

    assert result["status"] == "subscription_synced"
    # Re-read the org to assert persisted billing state.
    from controlplane.models import Organization

    org = registry.session.get(Organization, org_id)
    assert org.plan_id == "starter"
    assert org.stripe_subscription_id == "sub_1"
    assert org.status == OrgStatus.ACTIVE.value


def test_subscription_deleted_marks_past_due(registry):
    org_id = _org_with_instance(registry)
    event = {
        "id": "evt_del",
        "type": "customer.subscription.deleted",
        "data": {"object": {"id": "sub_1", "customer": "cus_123"}},
    }
    svc = _service(registry, event)

    result = svc.handle_webhook(b"{}", "sig")

    assert result["status"] == "subscription_canceled"
    from controlplane.models import Organization

    assert registry.session.get(Organization, org_id).status == OrgStatus.PAST_DUE.value


def test_bad_signature_raises(registry):
    svc = _service(registry, _INVOICE_PAID, raise_sig=True)
    with pytest.raises(StripeSignatureError):
        svc.handle_webhook(b"{}", "bad-sig")


def test_unknown_event_type_is_ignored(registry):
    event = {"id": "evt_x", "type": "charge.refunded", "data": {"object": {}}}
    svc = _service(registry, event)
    assert svc.handle_webhook(b"{}", "sig") == {"status": "ignored", "type": "charge.refunded"}


class _FakeOwnerWriter:
    """A writer that knows its owner + records the grant (grant_allowance_for test)."""

    def __init__(self) -> None:
        self.granted: dict[str, Any] = {}

    def owner_user_id(self) -> str:
        return "owner-uid"

    def grant_credits(  # type: ignore[no-untyped-def]
        self, *, user_id: str, amount: int, source: str, expires_at=None, key=None
    ) -> str:
        self.key = key
        self.granted = {
            "user_id": user_id,
            "amount": amount,
            "source": source,
            "expires_at": expires_at,
        }
        return "lot-x"


def test_grant_credits_for_credits_the_owner_account():
    from controlplane.billing import grant_credits_for

    writer = _FakeOwnerWriter()
    grant = grant_credits_for(lambda _inst: writer)  # type: ignore[arg-type,return-value]

    lot = grant(object(), 500, "topup", None, key="topup:cs_1")  # type: ignore[arg-type]

    assert lot == "lot-x"
    assert writer.key == "topup:cs_1"  # the fulfilment key reaches the writer
    assert writer.granted == {
        "user_id": "owner-uid",
        "amount": 500,
        "source": "topup",  # source passes through
        "expires_at": None,
    }


# ── top-up Checkout (checkout.session.completed) ────────────────────────────────


def _cents(credits: Any) -> int | None:
    try:
        return int(credits) * 100
    except (TypeError, ValueError):
        return None


def _checkout(credits, *, mode="payment", customer="cus_123", event_id="evt_co"):
    return {
        "id": event_id,
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": f"cs_{event_id}",
                "mode": mode,
                "payment_status": "paid",
                "amount_total": _cents(credits),
                "currency": "usd",
                "customer": customer,
                "metadata": {"credits": credits},
            }
        },
    }


def test_checkout_completed_grants_never_expiring_topup(registry):
    _org_with_instance(registry)
    grant = RecordingGrant()
    svc = _service(registry, _checkout("500"), grant)

    result = svc.handle_webhook(b"{}", "sig")

    assert result["status"] == "topup_granted"
    assert result["amount"] == 500
    assert len(grant.calls) == 1
    assert grant.calls[0]["amount"] == 500
    assert grant.calls[0]["source"] == "topup"
    assert grant.calls[0]["expires_at"] is None  # top-ups never expire


def test_checkout_subscription_mode_is_ignored(registry):
    _org_with_instance(registry)
    grant = RecordingGrant()
    svc = _service(registry, _checkout("500", mode="subscription"), grant)

    result = svc.handle_webhook(b"{}", "sig")

    assert result["status"] == "ignored_mode"
    assert grant.calls == []  # subscription checkouts handled by sub/invoice events


def test_checkout_missing_credits_no_grant(registry):
    _org_with_instance(registry)
    grant = RecordingGrant()
    svc = _service(registry, _checkout(None), grant)

    result = svc.handle_webhook(b"{}", "sig")

    assert result["status"] == "no_credits"
    assert grant.calls == []


def test_checkout_is_idempotent(registry):
    _org_with_instance(registry)
    grant = RecordingGrant()
    svc = _service(registry, _checkout("500"), grant)

    svc.handle_webhook(b"{}", "sig")
    svc.handle_webhook(b"{}", "sig")  # replay
    assert len(grant.calls) == 1  # granted once


# ── re-subscribe arbitrage: subscription credits are half the top-up price ──────
#
# Allowance credits cost $0.50 (2 per $1); top-ups cost $1. Without a rule, a
# customer who ran dry mid-month could cancel, re-subscribe at the same tier, and
# keep buying at the subscription rate forever — making the top-up price fiction.
# But withholding credits somebody actually paid for is theft, so the line is
# drawn at "a NEW subscription at the same or a lower tier", never at renewals.


def _invoice(reason: str | None, event_id: str = "evt_x") -> dict:
    obj: dict[str, Any] = {"customer": "cus_123"}
    if reason is not None:
        obj["billing_reason"] = reason
    return {"id": event_id, "type": "invoice.paid", "data": {"object": obj}}


def _grant_once(registry, reason, plan_id, event_id) -> tuple[str, RecordingGrant]:
    registry.set_organization_billing(
        registry.session.query(Organization).one().id, plan_id=plan_id
    )
    grant = RecordingGrant()
    result = _service(registry, _invoice(reason, event_id), grant).handle_webhook(b"{}", "sig")
    return result, grant


def test_scheduled_renewal_always_grants(registry):
    # The normal case. Must never be blocked — and must not depend on date maths,
    # since calendar months run 28-31 days.
    _org_with_instance(registry)
    first, _ = _grant_once(registry, "subscription_create", "starter", "evt_1")
    assert first["status"] == "granted"

    second, grant = _grant_once(registry, "subscription_cycle", "starter", "evt_2")
    assert second["status"] == "granted"
    assert grant.calls[0]["amount"] == 1000


def test_resubscribe_at_the_same_tier_does_not_grant(registry):
    _org_with_instance(registry)
    _grant_once(registry, "subscription_create", "starter", "evt_1")

    result, grant = _grant_once(registry, "subscription_create", "starter", "evt_2")

    assert result["status"] == "no_grant"
    assert result["reason"] == "resubscribe_same_or_lower_tier"
    assert grant.calls == [], "re-subscribing at the same tier minted credits"


def test_resubscribe_at_a_lower_tier_does_not_grant(registry):
    _org_with_instance(registry)
    _grant_once(registry, "subscription_create", "agency", "evt_1")

    result, grant = _grant_once(registry, "subscription_create", "starter", "evt_2")

    assert result["status"] == "no_grant"
    assert grant.calls == []


def test_upgrading_DOES_grant(registry):
    # Paying for more capacity must deliver it immediately, or the upgrade is a
    # worse deal than a fresh subscription.
    _org_with_instance(registry)
    _grant_once(registry, "subscription_create", "starter", "evt_1")

    result, grant = _grant_once(registry, "subscription_update", "agency", "evt_2")

    assert result["status"] == "granted"
    assert grant.calls[0]["amount"] == 6000  # Agency allowance


def test_first_ever_subscription_always_grants(registry):
    _org_with_instance(registry)
    result, grant = _grant_once(registry, "subscription_create", "starter", "evt_1")
    assert result["status"] == "granted"
    assert grant.calls[0]["amount"] == 1000


def test_missing_billing_reason_grants(registry):
    # Unknown shape => fail TOWARD the customer. Withholding paid-for credits is
    # the worse error.
    _org_with_instance(registry)
    _grant_once(registry, "subscription_create", "starter", "evt_1")

    result, grant = _grant_once(registry, None, "starter", "evt_2")

    assert result["status"] == "granted"
    assert grant.calls[0]["amount"] == 1000


def test_downgrade_then_upgrade_back_grants_only_on_the_upgrade(registry):
    _org_with_instance(registry)
    _grant_once(registry, "subscription_create", "agency", "evt_1")  # granted, 6000
    down, down_grant = _grant_once(registry, "subscription_update", "starter", "evt_2")
    assert down["status"] == "no_grant" and down_grant.calls == []
    # last_allowance_plan_id must still be agency — the downgrade granted nothing,
    # so re-upgrading to agency is NOT an upgrade over what was last received.
    back, back_grant = _grant_once(registry, "subscription_update", "agency", "evt_3")
    assert back["status"] == "no_grant", "round-tripping the tier minted a free allowance"
    assert back_grant.calls == []
