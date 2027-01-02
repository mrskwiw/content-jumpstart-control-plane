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
    org = reg.create_organization(
        name="Acme",
        billing_email="a@acme.com",
        plan_id="starter",
        stripe_subscription_id="sub_live",  # credits are sold only to subscribers (#373)
    )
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

    def __call__(
        self, instance: Instance, amount: int, source: str, expires_at: Any, *, key: str = ""
    ) -> str:
        self.calls.append((instance.id, amount, source))
        return "lot-1"


class _Stripe:
    def __init__(self, event: dict[str, Any]) -> None:
        self.event = event

    def construct_event(self, payload: bytes, sig_header: str) -> dict[str, Any]:
        return self.event

    def list_subscriptions(self, customer_id: str) -> list[dict[str, Any]] | None:
        return None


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
                "payment_status": "paid",
                "amount_total": 50_000,
                "currency": "usd",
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
                "payment_status": "paid",
                "amount_total": 50_000,
                "currency": "usd",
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


# ── Codex round 1 on the control-plane change ───────────────────────────────────


class _KeyedRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str, str]] = []

    def __call__(
        self, instance: Instance, amount: int, source: str, expires_at: Any, *, key: str
    ) -> str:
        self.calls.append((instance.id, amount, source, key))
        return "lot"


def _session_event(
    event_id: str, event_type: str, org_id: str, status: str = "paid"
) -> dict[str, Any]:
    return {
        "id": event_id,
        "type": event_type,
        "data": {
            "object": {
                "id": "cs_topup_1",
                "mode": "payment",
                "payment_status": status,
                "amount_total": 50_000,
                "currency": "usd",
                "customer": None,
                "metadata": {"org_id": org_id, "credits": "500"},
            }
        },
    }


def test_a_topup_is_keyed_by_its_checkout_session(registry):
    org_id = _org(registry)
    grant = _KeyedRecorder()
    _billing(
        registry, _session_event("evt_a", "checkout.session.completed", org_id), grant
    ).handle_webhook(b"", "")
    _billing(
        registry, _session_event("evt_b", "checkout.session.async_payment_succeeded", org_id), grant
    ).handle_webhook(b"", "")
    # Two events for one session: both carry the same key, so the writer stores one lot.
    assert {c[3] for c in grant.calls} == {"topup:cs_topup_1"}


def test_an_unpaid_checkout_grants_nothing_until_it_settles(registry):
    org_id = _org(registry)
    grant = _KeyedRecorder()
    result = _billing(
        registry,
        _session_event("evt_u", "checkout.session.completed", org_id, status="unpaid"),
        grant,
    ).handle_webhook(b"", "")
    assert result["status"] == "not_paid" and grant.calls == []
    result = _billing(
        registry, _session_event("evt_s", "checkout.session.async_payment_succeeded", org_id), grant
    ).handle_webhook(b"", "")
    assert result["status"] == "topup_granted" and [c[1] for c in grant.calls] == [500]


def _invoice(
    event_id: str, org_customer: str, price: str, *, new_shape: bool = False
) -> dict[str, Any]:
    line = (
        {"pricing": {"price_details": {"price": price}}} if new_shape else {"price": {"id": price}}
    )
    return {
        "id": event_id,
        "type": "invoice.paid",
        "data": {
            "object": {
                "id": f"in_{event_id}",
                "customer": org_customer,
                "billing_reason": "subscription_create",
                "lines": {"data": [line]},
            }
        },
    }


@pytest.mark.parametrize("new_shape", [False, True], ids=["price.id", "pricing.price_details"])
def test_an_invoice_grants_the_plan_it_bills_not_the_orgs_old_one(registry, new_shape):
    # The invoice can land before customer.subscription.created moves the org off its
    # trial plan; the allowance must follow the price actually billed.
    org_id = _org(registry)
    registry.set_organization_stripe_customer(org_id, "cus_inv")
    registry.session.get(Plan, "agency").stripe_price_id_month = "price_agency"  # type: ignore[union-attr]
    registry.session.commit()
    grant = _KeyedRecorder()
    result = _billing(
        registry, _invoice("evt_i1", "cus_inv", "price_agency", new_shape=new_shape), grant
    ).handle_webhook(b"", "")
    assert result["status"] == "granted" and result["amount"] == 6_000
    assert grant.calls[0][3] == "allowance:in_evt_i1"


def test_an_invoice_for_an_unknown_price_is_retried_not_guessed(registry):
    from controlplane.billing import BillingRetryError

    org_id = _org(registry)
    registry.set_organization_stripe_customer(org_id, "cus_inv")
    grant = _KeyedRecorder()
    with pytest.raises(BillingRetryError):
        _billing(
            registry, _invoice("evt_i2", "cus_inv", "price_nobody_knows"), grant
        ).handle_webhook(b"", "")
    assert grant.calls == []
    assert (
        registry.get_idempotency("evt_i2") is None
    )  # not recorded, so Stripe's retry is processed


def test_a_customer_that_disagrees_with_the_org_changes_nothing(registry):
    org_id = _org(registry)
    registry.set_organization_stripe_customer(org_id, "cus_A")
    event = {
        "id": "evt_conflict",
        "type": "customer.subscription.created",
        "data": {
            "object": {
                "id": "sub_other",
                "customer": "cus_B",
                "status": "active",
                "metadata": {"org_id": org_id},
                "items": {"data": [{"price": {"id": "price_month"}}]},
            }
        },
    }
    result = _billing(registry, event, _KeyedRecorder()).handle_webhook(b"", "")
    assert result["status"] == "customer_conflict"
    org = registry.session.get(Organization, org_id)
    assert org.stripe_customer_id == "cus_A" and org.stripe_subscription_id == "sub_live"


# ── Codex round 2 on the control-plane change ───────────────────────────────────


def _second_org(reg: RegistryService) -> str:
    org = reg.create_organization(name="Beta", billing_email="b@beta.com", plan_id="starter")
    inst = reg.create_pool_instance(
        db_provider="neon",
        db_org_shard="org1",
        subdomain_fqdn="slot-b.app.cj.com",
        slot_id="slot-b",
    )
    inst.organization_id = org.id
    reg.session.commit()
    return org.id


def _paid_topup(event_id: str, customer: str | None, org_id: str, **over: Any) -> dict[str, Any]:
    obj = {
        "id": f"cs_{event_id}",
        "mode": "payment",
        "payment_status": "paid",
        "amount_total": 50_000,
        "currency": "usd",
        "customer": customer,
        "metadata": {"org_id": org_id, "credits": "500"},
    }
    obj.update(over)
    return {"id": event_id, "type": "checkout.session.completed", "data": {"object": obj}}


def test_a_known_customer_naming_another_org_is_a_conflict(registry):
    org_a, org_b = _org(registry), _second_org(registry)
    registry.set_organization_stripe_customer(org_a, "cus_A")
    grant = _KeyedRecorder()
    result = _billing(registry, _paid_topup("evt_x1", "cus_A", org_b), grant).handle_webhook(
        b"", ""
    )
    assert result["status"] == "customer_conflict" and grant.calls == []

    sub_event = {
        "id": "evt_x2",
        "type": "customer.subscription.created",
        "data": {
            "object": {
                "id": "sub_x",
                "customer": "cus_A",
                "status": "active",
                "metadata": {"org_id": org_b},
                "items": {"data": [{"price": {"id": "price_month"}}]},
            }
        },
    }
    assert (
        _billing(registry, sub_event, grant).handle_webhook(b"", "")["status"]
        == "customer_conflict"
    )
    assert registry.session.get(Organization, org_a).stripe_subscription_id == "sub_live"


@pytest.mark.parametrize(
    "over",
    [{"amount_total": 100}, {"currency": "eur"}, {"metadata": {"credits": "2500"}}],
    ids=["underpaid", "wrong-currency", "credits-inflated"],
)
def test_a_topup_is_granted_only_for_the_amount_paid(registry, over):
    org_id = _org(registry)
    event = _paid_topup("evt_amt", None, org_id, **over)
    if "metadata" in over:
        event["data"]["object"]["metadata"] = {"org_id": org_id, "credits": "2500"}
    grant = _KeyedRecorder()
    result = _billing(registry, event, grant).handle_webhook(b"", "")
    assert result["status"] == "amount_mismatch" and grant.calls == []


def test_first_checkout_never_overwrites_a_customer_linked_meanwhile(registry):
    org_id = _org(registry)

    class RacingGateway(FakeGateway):
        def create_customer(self, **kw: Any) -> str:
            # A webhook links the org's pre-existing customer while Stripe is answering.
            registry.link_stripe_customer_if_unset(org_id, "cus_existing")
            return super().create_customer(**kw)

    gw = RacingGateway()
    _service(registry, gw).topup_checkout(org_id, 500)
    assert registry.session.get(Organization, org_id).stripe_customer_id == "cus_existing"
    assert gw.payment_calls[0]["customer_id"] == "cus_existing"


@pytest.mark.parametrize("order", ["credit-first", "charge-first"])
def test_a_prorated_invoice_grants_the_new_tier(registry, order):
    org_id = _org(registry)
    registry.set_organization_stripe_customer(org_id, "cus_pr")
    for plan_id, price in (("starter", "price_starter"), ("agency", "price_agency")):
        registry.session.get(Plan, plan_id).stripe_price_id_month = price  # type: ignore[union-attr]
    registry.session.commit()
    credit = {"amount": -50_000, "proration": True, "price": {"id": "price_starter"}}
    charge = {"amount": 300_000, "proration": True, "price": {"id": "price_agency"}}
    lines = [credit, charge] if order == "credit-first" else [charge, credit]
    event = {
        "id": f"evt_pr_{order}",
        "type": "invoice.paid",
        "data": {
            "object": {
                "id": f"in_pr_{order}",
                "customer": "cus_pr",
                "billing_reason": "subscription_update",
                "lines": {"data": lines},
            }
        },
    }
    result = _billing(registry, event, _KeyedRecorder()).handle_webhook(b"", "")
    assert result["status"] == "granted" and result["amount"] == 6_000


# ── Codex round 3 on the control-plane change ───────────────────────────────────


def _agency_priced(registry: RegistryService) -> None:
    for plan_id, price in (("starter", "price_starter"), ("agency", "price_agency")):
        registry.session.get(Plan, plan_id).stripe_price_id_month = price  # type: ignore[union-attr]
    registry.session.commit()


@pytest.mark.parametrize("shape", ["subscription_details", "parent"])
def test_an_invoice_before_the_customer_link_finds_the_org_by_subscription_metadata(
    registry, shape
):
    org_id = _org(registry)
    _agency_priced(registry)
    details = {"metadata": {"org_id": org_id}}
    invoice = {
        "id": "in_first",
        "customer": "cus_fresh",
        "billing_reason": "subscription_create",
        "lines": {"data": [{"amount": 300_000, "price": {"id": "price_agency"}}]},
    }
    if shape == "parent":
        invoice["parent"] = {"subscription_details": details}
    else:
        invoice["subscription_details"] = details
    grant = _KeyedRecorder()
    event = {"id": f"evt_inv_{shape}", "type": "invoice.paid", "data": {"object": invoice}}
    result = _billing(registry, event, grant).handle_webhook(b"", "")
    assert result["status"] == "granted" and [c[1] for c in grant.calls] == [6_000]
    assert registry.session.get(Organization, org_id).stripe_customer_id == "cus_fresh"


def test_a_subscription_invoice_with_no_org_yet_is_retried_not_dropped(registry):
    from controlplane.billing import BillingRetryError

    _org(registry)
    event = {
        "id": "evt_orphan",
        "type": "invoice.paid",
        "data": {
            "object": {
                "id": "in_o",
                "customer": "cus_nobody",
                "billing_reason": "subscription_create",
                "lines": {"data": [{"amount": 50_000, "price": {"id": "price_x"}}]},
            }
        },
    }
    with pytest.raises(BillingRetryError):
        _billing(registry, event, _KeyedRecorder()).handle_webhook(b"", "")
    assert registry.get_idempotency("evt_orphan") is None


@pytest.mark.parametrize("order", ["proration-first", "recurring-first"])
@pytest.mark.parametrize("flag", ["proration", "parent"])
def test_a_renewal_grants_the_recurring_plan_not_a_positive_proration(registry, order, flag):
    org_id = _org(registry)
    registry.set_organization_stripe_customer(org_id, "cus_rn")
    _agency_priced(registry)

    def line(price: str, amount: int, proration: bool) -> dict[str, Any]:
        base: dict[str, Any] = {"amount": amount, "price": {"id": price}}
        if flag == "proration":
            base["proration"] = proration
        else:
            base["parent"] = {"subscription_item_details": {"proration": proration}}
        return base

    adj, recurring = line("price_starter", 20_000, True), line("price_agency", 300_000, False)
    lines = [adj, recurring] if order == "proration-first" else [recurring, adj]
    event = {
        "id": f"evt_rn_{order}_{flag}",
        "type": "invoice.paid",
        "data": {
            "object": {
                "id": f"in_rn_{order}_{flag}",
                "customer": "cus_rn",
                "billing_reason": "subscription_cycle",
                "lines": {"data": lines},
            }
        },
    }
    result = _billing(registry, event, _KeyedRecorder()).handle_webhook(b"", "")
    assert result["status"] == "granted" and result["amount"] == 6_000
