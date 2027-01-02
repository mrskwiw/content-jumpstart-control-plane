"""BILLING-01 — CheckoutService composes Stripe Checkout params (outbound half).

Fully dependency-injected: a fake CheckoutGateway records the params (no Stripe SDK /
no network). Asserts monthly price selection (annual was dropped 2027-01-01),
top-up unit amount + quantity,
and that the credits metadata matches what the webhook side reads back.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.checkout import CheckoutError, CheckoutService
from controlplane.db import create_all
from controlplane.models import OrgStatus, Plan
from controlplane.plans import seed_plans
from controlplane.registry import RegistryService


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
        plan = s.get(Plan, "starter")
        plan.stripe_price_id_month = "price_month"
        s.commit()
        yield reg


class FakeGateway:
    def __init__(self) -> None:
        self.subscription_calls: list[dict[str, Any]] = []
        self.payment_calls: list[dict[str, Any]] = []
        self.update_calls: list[dict[str, Any]] = []

    def subscription_session(self, **kw: Any) -> str:
        self.subscription_calls.append(kw)
        return "https://checkout.stripe/sub"

    def payment_session(self, **kw: Any) -> str:
        self.payment_calls.append(kw)
        return "https://checkout.stripe/pay"

    def update_subscription(self, **kw: Any) -> None:
        self.update_calls.append(kw)


def _org(reg: RegistryService, *, customer="cus_1", subscription="sub_1") -> str:
    org = reg.create_organization(
        name="Acme",
        billing_email="a@acme.com",
        plan_id="starter",
        stripe_customer_id=customer,
        stripe_subscription_id=subscription,
    )
    return org.id


def _service(reg, gateway):
    return CheckoutService(
        registry=reg,
        gateway=gateway,
        success_url="https://app/ok",
        cancel_url="https://app/cancel",
    )


def test_subscription_checkout_uses_monthly_price(registry):
    org_id = _org(registry)
    gw = FakeGateway()
    url = _service(registry, gw).subscription_checkout(org_id, "starter")

    assert url == "https://checkout.stripe/sub"
    call = gw.subscription_calls[0]
    assert call["price_id"] == "price_month"
    assert call["customer_id"] == "cus_1"
    assert call["metadata"] == {"org_id": org_id, "plan_id": "starter"}


@pytest.mark.parametrize("method", ["subscription_checkout", "change_plan"])
def test_there_is_no_annual_option(registry, method):
    # Billing is monthly only (Terms section 6); the annual path is gone, not hidden.
    org_id = _org(registry)
    with pytest.raises(TypeError):
        getattr(_service(registry, FakeGateway()), method)(org_id, "starter", annual=True)


def test_subscription_checkout_missing_price_raises(registry):
    # Freelancer has no stripe price id seeded.
    org_id = _org(registry)
    with pytest.raises(CheckoutError, match="no Stripe"):
        _service(registry, FakeGateway()).subscription_checkout(org_id, "freelancer")


def test_topup_checkout_sets_amount_quantity_and_credits_metadata(registry):
    org_id = _org(registry)
    gw = FakeGateway()
    url = _service(registry, gw).topup_checkout(org_id, 500)

    assert url == "https://checkout.stripe/pay"
    call = gw.payment_calls[0]
    assert call["unit_amount_cents"] == 100  # $1/credit
    assert call["quantity"] == 500
    # credits metadata is exactly what checkout.session.completed grants as a topup lot
    assert call["metadata"] == {"org_id": org_id, "credits": "500"}


@pytest.mark.parametrize(
    "subscription,status",
    [(None, "active"), ("sub_1", "past_due"), ("sub_1", "suspended"), ("sub_1", "canceled")],
    ids=["trial", "past-due-or-lapsed", "suspended", "canceled"],
)
def test_credits_are_not_sold_without_an_active_subscription(registry, subscription, status):
    # Owner rule 2027-01-02 (BUGS #373).
    org_id = _org(registry, subscription=subscription)
    registry.set_organization_billing(org_id, status=OrgStatus(status))
    gw = FakeGateway()
    with pytest.raises(CheckoutError, match="active subscription"):
        _service(registry, gw).topup_checkout(org_id, 500)
    assert gw.payment_calls == []


def test_topup_checkout_rejects_non_positive(registry):
    org_id = _org(registry)
    with pytest.raises(CheckoutError):
        _service(registry, FakeGateway()).topup_checkout(org_id, 0)


def test_unknown_org_raises(registry):
    with pytest.raises(CheckoutError, match="unknown organization"):
        _service(registry, FakeGateway()).topup_checkout("nope", 100)


def test_unknown_plan_raises(registry):
    org_id = _org(registry)
    with pytest.raises(CheckoutError, match="unknown plan"):
        _service(registry, FakeGateway()).subscription_checkout(org_id, "nope")


def _org_with_sub(reg, *, sub="sub_1"):
    org = reg.create_organization(
        name="Acme",
        billing_email="a@acme.com",
        plan_id="starter",
        stripe_customer_id="cus_1",
        stripe_subscription_id=sub,
    )
    return org.id


def test_change_plan_switches_subscription_price(registry):
    org_id = _org_with_sub(registry)
    gw = FakeGateway()
    _service(registry, gw).change_plan(org_id, "starter")

    assert len(gw.update_calls) == 1
    assert gw.update_calls[0] == {"subscription_id": "sub_1", "price_id": "price_month"}


def test_change_plan_monthly_price(registry):
    org_id = _org_with_sub(registry)
    gw = FakeGateway()
    _service(registry, gw).change_plan(org_id, "starter")
    assert gw.update_calls[0]["price_id"] == "price_month"


def test_change_plan_without_subscription_raises(registry):
    org_id = _org(registry, subscription=None)  # no stripe_subscription_id
    with pytest.raises(CheckoutError, match="no active subscription"):
        _service(registry, FakeGateway()).change_plan(org_id, "starter")


def test_change_plan_missing_price_raises(registry):
    org_id = _org_with_sub(registry)
    with pytest.raises(CheckoutError, match="no Stripe"):
        _service(registry, FakeGateway()).change_plan(org_id, "freelancer")
