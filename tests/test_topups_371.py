"""BUGS #371: customer top-ups (and subscriptions) go through the control plane.

Before: nothing ever stored an org's Stripe customer id, yet every webhook handler
finds the org BY customer id, so a paid top-up or subscription ended as ``no_org``
(charged, nothing credited). Buyers were also sent back to global placeholder URLs,
any credit quantity was accepted, the webhook crashed on real events under
stripe-python v15, and every instance got the control plane's one webhook secret.

Owner decisions (2027-01-01): fixed top-up amounts at $1/credit, top-ups allowed in
the trial, and the customer link fixed for subscriptions too.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.billing import BillingService
from controlplane.checkout import TOPUP_AMOUNTS, CheckoutError, CheckoutService
from controlplane.db import create_all
from controlplane.models import Domain, Instance, Organization, Plan
from controlplane.plans import seed_plans
from controlplane.registry import RegistryService


@pytest.fixture
def registry() -> Iterator[RegistryService]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)
    with factory() as s:
        seed_plans(s)
        s.get(Plan, "starter").stripe_price_id_month = "price_month"  # type: ignore[union-attr]
        s.commit()
        yield RegistryService(s)


class FakeGateway:
    def __init__(self) -> None:
        self.customer_calls: list[dict[str, Any]] = []
        self.subscription_calls: list[dict[str, Any]] = []
        self.payment_calls: list[dict[str, Any]] = []

    def create_customer(self, **kw: Any) -> str:
        self.customer_calls.append(kw)
        return f"cus_new_{len(self.customer_calls)}"

    def subscription_session(self, **kw: Any) -> str:
        self.subscription_calls.append(kw)
        return "https://checkout.stripe.com/sub"

    def payment_session(self, **kw: Any) -> str:
        self.payment_calls.append(kw)
        return "https://checkout.stripe.com/pay"

    def update_subscription(self, **kw: Any) -> None:
        return None


def _org(reg: RegistryService, *, with_workspace: bool = True) -> str:
    org = reg.create_organization(name="Acme", billing_email="a@acme.com", plan_id="starter")
    if with_workspace:
        inst = reg.create_pool_instance(
            db_provider="neon",
            db_org_shard="org1",
            subdomain_fqdn="slot-a.app.cj.com",
            slot_id="slot-a",
        )
        inst.organization_id = org.id
        reg.session.commit()
    return org.id


def _service(reg: RegistryService, gw: FakeGateway) -> CheckoutService:
    return CheckoutService(
        registry=reg,
        gateway=gw,
        success_url="https://fallback/ok",
        cancel_url="https://fallback/no",
    )


# ── the customer link ───────────────────────────────────────────────────────────


def test_the_first_checkout_creates_and_saves_the_stripe_customer(registry):
    org_id = _org(registry)
    gw = FakeGateway()
    _service(registry, gw).topup_checkout(org_id, 100)

    assert len(gw.customer_calls) == 1
    call = gw.customer_calls[0]
    assert call["email"] == "a@acme.com" and call["name"] == "Acme"
    assert call["metadata"] == {"org_id": org_id}
    assert call["idempotency_key"] == f"cj-org-customer-{org_id}"  # a retry can't make two
    assert registry.session.get(Organization, org_id).stripe_customer_id == "cus_new_1"
    assert gw.payment_calls[0]["customer_id"] == "cus_new_1"


def test_the_saved_customer_is_reused(registry):
    org_id = _org(registry)
    gw = FakeGateway()
    svc = _service(registry, gw)
    svc.topup_checkout(org_id, 100)
    svc.topup_checkout(org_id, 500)
    svc.subscription_checkout(org_id, "starter")
    assert len(gw.customer_calls) == 1
    assert {c["customer_id"] for c in gw.payment_calls + gw.subscription_calls} == {"cus_new_1"}


def test_a_subscription_checkout_links_the_customer_too(registry):
    org_id = _org(registry)
    gw = FakeGateway()
    _service(registry, gw).subscription_checkout(org_id, "starter")
    assert gw.subscription_calls[0]["customer_id"] == "cus_new_1"
    assert registry.get_organization_by_stripe_customer("cus_new_1").id == org_id


# ── fixed amounts ───────────────────────────────────────────────────────────────


def test_the_fixed_amounts_are_the_owners():
    assert TOPUP_AMOUNTS == (100, 500, 1_000, 2_500)


@pytest.mark.parametrize("credits", TOPUP_AMOUNTS)
def test_each_fixed_amount_is_accepted_at_a_dollar_a_credit(registry, credits):
    org_id = _org(registry)
    gw = FakeGateway()
    _service(registry, gw).topup_checkout(org_id, credits)
    call = gw.payment_calls[0]
    assert call["unit_amount_cents"] == 100 and call["quantity"] == credits
    assert call["metadata"] == {"org_id": org_id, "credits": str(credits)}


@pytest.mark.parametrize("credits", [0, -100, 1, 250, 3_000, 100_000])
def test_other_amounts_are_refused(registry, credits):
    org_id = _org(registry)
    gw = FakeGateway()
    with pytest.raises(CheckoutError):
        _service(registry, gw).topup_checkout(org_id, credits)
    assert gw.payment_calls == [] and gw.customer_calls == []


# ── where the buyer comes back to ───────────────────────────────────────────────


def test_the_buyer_returns_to_their_own_workspace(registry):
    org_id = _org(registry)
    gw = FakeGateway()
    svc = _service(registry, gw)
    svc.topup_checkout(org_id, 100)
    svc.subscription_checkout(org_id, "starter")
    for call in gw.payment_calls + gw.subscription_calls:
        assert (
            call["success_url"]
            == "https://slot-a.app.cj.com/dashboard/settings?tab=credits&checkout=success"
        )
        assert (
            call["cancel_url"]
            == "https://slot-a.app.cj.com/dashboard/settings?tab=credits&checkout=cancelled"
        )


def test_a_canonical_custom_domain_wins(registry):
    org_id = _org(registry)
    registry.session.add(
        Domain(
            instance_id="slot-a",
            hostname="studio.acme.com",
            kind="custom_customer",
            is_canonical=True,
        )
    )
    registry.session.commit()
    gw = FakeGateway()
    _service(registry, gw).topup_checkout(org_id, 100)
    assert gw.payment_calls[0]["success_url"].startswith(
        "https://studio.acme.com/dashboard/settings"
    )


def test_without_a_workspace_the_configured_urls_are_used(registry):
    org_id = _org(registry, with_workspace=False)
    gw = FakeGateway()
    _service(registry, gw).topup_checkout(org_id, 100)
    assert gw.payment_calls[0]["success_url"] == "https://fallback/ok"
    assert gw.payment_calls[0]["cancel_url"] == "https://fallback/no"


# ── the webhook finds the org ───────────────────────────────────────────────────


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str]] = []

    def __call__(self, instance: Instance, amount: int, source: str, expires_at: Any) -> str:
        self.calls.append((instance.id, amount, source))
        return "lot-1"


class _Stripe:
    def __init__(self, event: dict[str, Any]) -> None:
        self.event = event

    def construct_event(self, payload: bytes, sig_header: str) -> dict[str, Any]:
        return self.event


def _billing(reg: RegistryService, event: dict[str, Any], grant: _Recorder) -> BillingService:
    return BillingService(
        registry=reg,
        stripe=_Stripe(event),
        grant_credits=grant,
        now=lambda: datetime(2027, 1, 1, tzinfo=UTC),
    )


def test_a_topup_is_granted_by_the_org_in_its_metadata(registry):
    # Belt and braces: even if the session's customer isn't (yet) on the org, the
    # org_id this control plane wrote on the session finds it. The event is signed.
    org_id = _org(registry)
    grant = _Recorder()
    event = {
        "id": "evt_co_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "mode": "payment",
                "customer": "cus_unknown",
                "metadata": {"org_id": org_id, "credits": "500"},
            }
        },
    }
    result = _billing(registry, event, grant).handle_webhook(b"{}", "sig")
    assert result["status"] == "topup_granted"
    assert grant.calls == [("slot-a", 500, "topup")]


def test_an_unknown_org_in_metadata_still_grants_nothing(registry):
    _org(registry)
    grant = _Recorder()
    event = {
        "id": "evt_co_2",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "mode": "payment",
                "customer": None,
                "metadata": {"org_id": "nope", "credits": "500"},
            }
        },
    }
    assert _billing(registry, event, grant).handle_webhook(b"{}", "sig")["status"] == "no_org"
    assert grant.calls == []


def test_a_subscription_event_finds_the_org_by_its_metadata(registry):
    org_id = _org(registry)
    grant = _Recorder()
    event = {
        "id": "evt_sub_1",
        "type": "customer.subscription.created",
        "data": {
            "object": {
                "id": "sub_1",
                "customer": "cus_unknown",
                "status": "active",
                "metadata": {"org_id": org_id, "plan_id": "starter"},
                "items": {"data": [{"price": {"id": "price_month"}}]},
            }
        },
    }
    result = _billing(registry, event, grant).handle_webhook(b"{}", "sig")
    assert result["status"] == "subscription_synced" and result["plan"] == "starter"
    org = registry.session.get(Organization, org_id)
    assert org.stripe_subscription_id == "sub_1"
    assert org.stripe_customer_id == "cus_unknown"  # linked, so invoices find it next


# ── the live webhook gateway on stripe-python v15 ──────────────────────────────


def test_a_genuinely_signed_event_comes_back_as_a_plain_dict():
    """No monkeypatching of construct_event: the real SDK verifies a real signature."""
    from controlplane.stripe_gateways import StripeWebhookGateway

    secret = "whsec_test_371"  # pragma: allowlist secret
    payload = json.dumps(
        {
            "id": "evt_1",
            "object": "event",
            "type": "invoice.paid",
            "data": {"object": {"id": "in_1", "object": "invoice", "customer": "cus_1"}},
        }
    ).encode()
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    event = StripeWebhookGateway(
        api_key="sk_test_x", webhook_secret=secret
    ).construct_event(  # pragma: allowlist secret
        payload, f"t={ts},v1={sig}"
    )
    assert type(event) is dict
    assert event.get("type") == "invoice.paid"
    assert event["data"]["object"].get("customer") == "cus_1"


def test_the_live_gateway_creates_customers_idempotently(monkeypatch):
    import stripe

    from controlplane.stripe_gateways import StripeCheckoutGateway

    seen: dict[str, Any] = {}

    class _Customer:
        id = "cus_live_1"

    def fake_create(**kw: Any) -> _Customer:
        seen.update(kw)
        return _Customer()

    monkeypatch.setattr(stripe.Customer, "create", fake_create)
    cid = StripeCheckoutGateway(api_key="sk_test_x").create_customer(  # pragma: allowlist secret
        email="a@acme.com",
        name="Acme",
        metadata={"org_id": "o1"},
        idempotency_key="cj-org-customer-o1",
    )
    assert cid == "cus_live_1"
    assert seen["idempotency_key"] == "cj-org-customer-o1"
    assert seen["metadata"] == {"org_id": "o1"} and seen["email"] == "a@acme.com"
