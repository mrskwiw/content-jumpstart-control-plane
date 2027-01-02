"""Live Stripe SDK adapters for the billing gateways (BILLING-01).

The real implementations of the injected :class:`~controlplane.billing.StripeGateway`
(inbound webhook verification) and :class:`~controlplane.checkout.CheckoutGateway`
(outbound Checkout / subscription changes). All Stripe-SDK contact is confined here so
the rest of billing stays SDK-free and unit-testable; these thin wrappers are exercised
by monkeypatching the SDK entry points (no live account needed for their logic) and are
finally proven by an end-to-end smoke against a live key.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Any, cast

import stripe

from controlplane.billing import StripeSignatureError

_STUB_ENV = "BILLING_STUB"


def _to_plain(value: Any) -> Any:
    """Recursively convert Stripe objects (dict-like ``StripeObject``) to plain dicts.

    The BillingService contract is ``dict[str, Any]``; a ``stripe.Event`` is a Mapping
    of nested StripeObjects, so we deep-convert to detach from the SDK types.
    """
    if isinstance(value, Mapping):
        return {k: _to_plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_plain(v) for v in value]
    return value


class StripeWebhookGateway:
    """Verifies + parses inbound Stripe webhooks (``StripeGateway`` implementation)."""

    def __init__(self, *, api_key: str, webhook_secret: str) -> None:
        self._api_key = api_key
        self._secret = webhook_secret

    def construct_event(self, payload: bytes, sig_header: str) -> dict[str, Any]:
        try:
            stripe.Webhook.construct_event(  # type: ignore[no-untyped-call]
                payload, sig_header, self._secret
            )
        except stripe.SignatureVerificationError as exc:  # bad/forged signature
            raise StripeSignatureError(str(exc)) from exc
        # Read the event from the exact bytes just verified. construct_event returns a
        # StripeObject, which from stripe-python v15 is no Mapping, so _to_plain left
        # it as-is and every handler's .get() crashed on real events (BUGS #371).
        text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
        data = json.loads(text)
        if not isinstance(data, dict):
            raise StripeSignatureError("event must be a JSON object")
        return cast("dict[str, Any]", _to_plain(data))

    def list_subscriptions(self, customer_id: str) -> list[dict[str, Any]] | None:
        try:
            subs = stripe.Subscription.list(
                api_key=self._api_key, customer=customer_id, status="all", limit=100
            )
            return [sub.to_dict() for sub in subs.auto_paging_iter()]
        except stripe.InvalidRequestError as exc:
            if exc.code == "resource_missing":  # the customer was deleted in Stripe
                return None
            raise


class StripeCheckoutGateway:
    """Creates Checkout sessions + changes subscriptions (``CheckoutGateway`` impl)."""

    def __init__(self, *, api_key: str) -> None:
        self._api_key = api_key

    def create_customer(
        self, *, email: str, name: str, metadata: dict[str, str], idempotency_key: str
    ) -> str:
        customer = stripe.Customer.create(
            api_key=self._api_key,
            email=email,
            name=name,
            metadata=metadata,
            idempotency_key=idempotency_key,
        )
        return str(customer.id)

    def subscription_session(
        self,
        *,
        customer_id: str | None,
        price_id: str,
        success_url: str,
        cancel_url: str,
        metadata: dict[str, str],
    ) -> str:
        session = stripe.checkout.Session.create(
            api_key=self._api_key,
            mode="subscription",
            customer=customer_id,  # type: ignore[arg-type]  # SDK stub types this str; Stripe omits None
            line_items=[{"price": price_id, "quantity": 1}],
            success_url=success_url,
            cancel_url=cancel_url,
            metadata=metadata,
            # Carry the same metadata onto the subscription so subscription.* events
            # (which don't see the Checkout session's metadata) can resolve the org.
            subscription_data={"metadata": metadata},
        )
        return str(session.url)

    def payment_session(
        self,
        *,
        customer_id: str | None,
        unit_amount_cents: int,
        quantity: int,
        product_name: str,
        success_url: str,
        cancel_url: str,
        metadata: dict[str, str],
    ) -> str:
        session = stripe.checkout.Session.create(
            api_key=self._api_key,
            mode="payment",
            customer=customer_id,  # type: ignore[arg-type]  # SDK stub types this str; Stripe omits None
            line_items=[
                {
                    "price_data": {
                        "currency": "usd",
                        "unit_amount": unit_amount_cents,
                        "product_data": {"name": product_name},
                    },
                    "quantity": quantity,
                }
            ],
            success_url=success_url,
            cancel_url=cancel_url,
            metadata=metadata,
        )
        return str(session.url)

    def update_subscription(self, *, subscription_id: str, price_id: str) -> None:
        # Swap the subscription's single line item to the new price; Stripe prorates.
        sub = stripe.Subscription.retrieve(subscription_id, api_key=self._api_key)
        item_id = sub["items"]["data"][0]["id"]
        stripe.Subscription.modify(
            subscription_id,
            api_key=self._api_key,
            items=[{"id": item_id, "price": price_id}],
            proration_behavior="create_prorations",
        )


# ── stub gateways (BILLING_STUB — no Stripe account needed) ─────────────────────


class StubWebhookGateway:
    """No-Stripe webhook gateway: treats the raw JSON body AS the event, no signature
    check. Lets the full billing flow (event → credit grant) be exercised live without
    a Stripe account. A non-JSON body raises StripeSignatureError so the endpoint 400s.
    """

    def construct_event(self, payload: bytes, sig_header: str) -> dict[str, Any]:
        try:
            data = json.loads(payload.decode("utf-8") if isinstance(payload, bytes) else payload)
        except (ValueError, UnicodeDecodeError) as exc:
            raise StripeSignatureError("stub: payload is not valid JSON") from exc
        if not isinstance(data, dict):
            raise StripeSignatureError("stub: event must be a JSON object")
        return cast("dict[str, Any]", data)

    def list_subscriptions(self, customer_id: str) -> list[dict[str, Any]] | None:
        return None  # no Stripe to ask: billing uses the event's own snapshot


class StubCheckoutGateway:
    """No-Stripe checkout gateway: returns deterministic stub URLs, makes no API call."""

    def create_customer(self, *, metadata: dict[str, str], **kwargs: Any) -> str:
        return f"cus_stub_{metadata.get('org_id', 'org')}"

    def subscription_session(self, **kwargs: Any) -> str:
        return "https://stub.checkout.local/subscription"

    def payment_session(self, **kwargs: Any) -> str:
        return "https://stub.checkout.local/topup"

    def update_subscription(self, **kwargs: Any) -> None:
        return None


def billing_stub_enabled() -> bool:
    """Whether to use the no-Stripe stub gateways (``BILLING_STUB`` truthy).

    HARD SAFETY GUARD: the stub webhook accepts any JSON as a valid event with NO
    signature check — an unauthenticated credit-grant path. It is therefore REFUSED
    whenever ``ENVIRONMENT=production``, no matter what ``BILLING_STUB`` says, so a
    misconfigured prod deploy can never silently expose it. Use it only on throwaway
    non-production deploys for testing the flow without a Stripe account.
    """
    if os.getenv("ENVIRONMENT", "").strip().lower() == "production":
        return False
    return os.getenv(_STUB_ENV, "").strip().lower() in ("1", "true", "yes")


# ── env wiring (for the deploy bootstrap) ────────────────────────────────────────

_KEY_ENV = "STRIPE_SECRET_KEY"
_WEBHOOK_SECRET_ENV = "STRIPE_WEBHOOK_SECRET"


def webhook_gateway_from_env() -> StripeWebhookGateway | None:
    """Build the webhook gateway from env, or None if either key is unset.

    None means billing isn't configured — the ``/webhooks/stripe`` endpoint then
    returns 503 (see ``main.configure``), so a fleet can run pre-billing without it.
    """
    key = os.getenv(_KEY_ENV)
    secret = os.getenv(_WEBHOOK_SECRET_ENV)
    if not key or not secret:
        return None
    return StripeWebhookGateway(api_key=key, webhook_secret=secret)


def checkout_gateway_from_env() -> StripeCheckoutGateway | None:
    """Build the Checkout gateway from ``STRIPE_SECRET_KEY``, or None if unset."""
    key = os.getenv(_KEY_ENV)
    if not key:
        return None
    return StripeCheckoutGateway(api_key=key)
