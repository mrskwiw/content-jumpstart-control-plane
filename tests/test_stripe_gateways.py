"""Live Stripe SDK adapters — logic verified by monkeypatching the SDK (no live key).

Only the final end-to-end smoke needs a real Stripe account; the param mapping, error
translation, and object conversion are fully testable here.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import stripe

from controlplane.billing import StripeSignatureError
from controlplane.stripe_gateways import (
    StripeCheckoutGateway,
    StripeWebhookGateway,
    _to_plain,
)


class _FakeStripeObj(dict):
    """Mapping stand-in for a nested StripeObject (dict subclass, like the SDK's)."""


# ── webhook gateway ─────────────────────────────────────────────────────────────


def test_webhook_construct_event_returns_plain_dict(monkeypatch):
    event = _FakeStripeObj(
        id="evt_1",
        type="invoice.paid",
        data=_FakeStripeObj(object=_FakeStripeObj(customer="cus_1")),
    )
    # The SDK only verifies; the event is read from the verified bytes, because on
    # stripe-python v15 its return value is no Mapping (BUGS #371).
    monkeypatch.setattr(stripe.Webhook, "construct_event", lambda *a, **k: event)
    payload = json.dumps(
        {"id": "evt_1", "type": "invoice.paid", "data": {"object": {"customer": "cus_1"}}}
    ).encode()

    gw = StripeWebhookGateway(api_key="sk_test", webhook_secret="whsec")
    out = gw.construct_event(payload, "sig")

    assert out == {"id": "evt_1", "type": "invoice.paid", "data": {"object": {"customer": "cus_1"}}}
    assert type(out) is dict  # detached from the SDK Mapping type
    assert type(out["data"]["object"]) is dict  # deep-converted


def test_webhook_bad_signature_translates_to_our_error(monkeypatch):
    def _raise(*a: Any, **k: Any):
        raise stripe.SignatureVerificationError("bad sig", "sig-header")

    monkeypatch.setattr(stripe.Webhook, "construct_event", _raise)
    gw = StripeWebhookGateway(api_key="sk_test", webhook_secret="whsec")
    with pytest.raises(StripeSignatureError):
        gw.construct_event(b"{}", "bad")


def test_webhook_passes_secret_to_sdk(monkeypatch):
    captured = {}

    def _spy(payload, sig_header, secret, *a, **k):  # noqa: ANN001
        captured["secret"] = secret
        return _FakeStripeObj(id="e", type="t", data=_FakeStripeObj(object=_FakeStripeObj()))

    monkeypatch.setattr(stripe.Webhook, "construct_event", _spy)
    StripeWebhookGateway(api_key="sk", webhook_secret="whsec_xyz").construct_event(b"{}", "s")
    assert captured["secret"] == "whsec_xyz"


def test_to_plain_passes_through_scalars_and_lists():
    assert _to_plain("x") == "x"
    assert _to_plain([_FakeStripeObj(a=1)]) == [{"a": 1}]


# ── checkout gateway ────────────────────────────────────────────────────────────


class _Session:
    url = "https://checkout.stripe.test/s"


def test_subscription_session_maps_params(monkeypatch):
    captured = {}

    def _create(**kw: Any):
        captured.update(kw)
        return _Session()

    monkeypatch.setattr(stripe.checkout.Session, "create", _create)
    gw = StripeCheckoutGateway(api_key="sk_live_x")

    url = gw.subscription_session(
        customer_id="cus_1",
        price_id="price_m",
        success_url="https://ok",
        cancel_url="https://no",
        metadata={"org_id": "o1", "plan_id": "starter"},
    )

    assert url == "https://checkout.stripe.test/s"
    assert captured["mode"] == "subscription"
    assert captured["customer"] == "cus_1"
    assert captured["line_items"] == [{"price": "price_m", "quantity": 1}]
    assert captured["metadata"] == {"org_id": "o1", "plan_id": "starter"}
    # metadata also carried onto the subscription for subscription.* events
    assert captured["subscription_data"] == {"metadata": {"org_id": "o1", "plan_id": "starter"}}
    assert captured["api_key"] == "sk_live_x"


def test_payment_session_maps_price_data(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        stripe.checkout.Session, "create", lambda **kw: captured.update(kw) or _Session()
    )
    gw = StripeCheckoutGateway(api_key="sk")

    gw.payment_session(
        customer_id=None,
        unit_amount_cents=100,
        quantity=500,
        product_name="500 credits",
        success_url="https://ok",
        cancel_url="https://no",
        metadata={"org_id": "o1", "credits": "500"},
    )

    assert captured["mode"] == "payment"
    li = captured["line_items"][0]
    assert li["quantity"] == 500
    assert li["price_data"]["unit_amount"] == 100
    assert li["price_data"]["currency"] == "usd"
    assert li["price_data"]["product_data"]["name"] == "500 credits"
    assert captured["metadata"] == {"org_id": "o1", "credits": "500"}


def test_update_subscription_swaps_line_item_price(monkeypatch):
    retrieved = {"items": {"data": [{"id": "si_1"}]}}
    modified = {}
    monkeypatch.setattr(stripe.Subscription, "retrieve", lambda sid, **k: retrieved)
    monkeypatch.setattr(
        stripe.Subscription, "modify", lambda sid, **kw: modified.update(sid=sid, **kw)
    )
    gw = StripeCheckoutGateway(api_key="sk")

    gw.update_subscription(subscription_id="sub_1", price_id="price_new")

    assert modified["sid"] == "sub_1"
    assert modified["items"] == [{"id": "si_1", "price": "price_new"}]
    assert modified["proration_behavior"] == "create_prorations"


# ── env wiring ──────────────────────────────────────────────────────────────────


def test_webhook_gateway_from_env_builds_when_set(monkeypatch):
    from controlplane.stripe_gateways import webhook_gateway_from_env

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec")
    gw = webhook_gateway_from_env()
    assert isinstance(gw, StripeWebhookGateway)


def test_webhook_gateway_from_env_none_when_missing(monkeypatch):
    from controlplane.stripe_gateways import webhook_gateway_from_env

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test")
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    assert webhook_gateway_from_env() is None


def test_checkout_gateway_from_env(monkeypatch):
    from controlplane.stripe_gateways import checkout_gateway_from_env

    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    assert checkout_gateway_from_env() is None
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test")
    assert isinstance(checkout_gateway_from_env(), StripeCheckoutGateway)


# ── stub gateways (BILLING_STUB) ─────────────────────────────────────────────────


def test_stub_webhook_treats_json_body_as_event():
    from controlplane.stripe_gateways import StubWebhookGateway

    gw = StubWebhookGateway()
    body = b'{"id": "evt_1", "type": "invoice.paid", "data": {"object": {"customer": "cus_1"}}}'
    event = gw.construct_event(body, "ignored-sig")
    assert event["id"] == "evt_1"
    assert event["data"]["object"]["customer"] == "cus_1"


def test_stub_webhook_bad_json_raises_signature_error():
    from controlplane.stripe_gateways import StubWebhookGateway

    with pytest.raises(StripeSignatureError):
        StubWebhookGateway().construct_event(b"not json", "s")
    with pytest.raises(StripeSignatureError):
        StubWebhookGateway().construct_event(b'"a string not an object"', "s")


def test_stub_checkout_returns_urls():
    from controlplane.stripe_gateways import StubCheckoutGateway

    gw = StubCheckoutGateway()
    assert gw.subscription_session(customer_id="c").startswith("https://stub.checkout")
    assert gw.payment_session(customer_id="c").startswith("https://stub.checkout")
    assert gw.update_subscription(subscription_id="s", price_id="p") is None


def test_billing_stub_enabled_flag(monkeypatch):
    from controlplane.stripe_gateways import billing_stub_enabled

    monkeypatch.setenv("BILLING_STUB", "true")
    assert billing_stub_enabled() is True
    monkeypatch.setenv("BILLING_STUB", "0")
    assert billing_stub_enabled() is False
    monkeypatch.delenv("BILLING_STUB", raising=False)
    assert billing_stub_enabled() is False


def test_billing_stub_hard_refused_in_production(monkeypatch):
    from controlplane.stripe_gateways import billing_stub_enabled

    monkeypatch.setenv("BILLING_STUB", "true")
    # ENVIRONMENT=production must HARD-refuse the stub, even with BILLING_STUB=true.
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert billing_stub_enabled() is False
    monkeypatch.setenv("ENVIRONMENT", "PRODUCTION")  # case-insensitive
    assert billing_stub_enabled() is False
    # Non-production allows it.
    monkeypatch.setenv("ENVIRONMENT", "staging")
    assert billing_stub_enabled() is True
