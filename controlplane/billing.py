"""Stripe billing webhook handler (BILLING-01).

All Stripe activity lives at the control plane (decision B1). This turns verified
Stripe webhook events into registry + credit-ledger effects:

- ``invoice.paid`` → grant the plan's monthly credit allowance to the org's
  instance as a 30-day-expiry ``allowance`` credit lot (spec-billing-01 §D-BILL-4:
  plan credits roll 30 days then expire; FEFO consumes them first).
- ``customer.subscription.created`` / ``.updated`` → set the org's plan + Stripe
  subscription id + billing status from the subscription's price.
- ``customer.subscription.deleted`` → mark the org past-due (grace before suspend).

Every effect is idempotent by Stripe **event id** (``IdempotencyKey``) so replayed or
duplicated webhooks never double-grant. The design is dependency-injected: the Stripe
signature check is a :class:`StripeGateway` Protocol and the instance credit-write is
an injected callable, so the whole flow is unit-testable without the Stripe SDK, a
live account, or a real instance database — only the final end-to-end smoke test needs
live Stripe.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from controlplane.instance_writer import InstanceWriter
from controlplane.models import Instance, OrgStatus, Plan
from controlplane.registry import RegistryService

_ALLOWANCE_ROLLOVER_DAYS = 30  # plan credits roll 30 days then expire (D-BILL-4)

# (instance, amount, expires_at) -> lot id. In production this composes the secret
# store + InstanceWriter.grant_credits; tests inject a recording fake.
GrantAllowance = Callable[[Instance, int, "datetime | None"], str]


def grant_allowance_for(writer_for: Callable[[Instance], InstanceWriter]) -> GrantAllowance:
    """Production :data:`GrantAllowance`: resolve the instance's writer and credit its
    owner account with an ``allowance`` lot.

    ``writer_for`` is the same injection the claim path uses — in prod, ``lambda inst:
    instance_writer_for(store, inst)`` (composed from the secret store); tests pass a
    fake. Keeps :class:`BillingService` unaware of the secret manager.
    """

    def _grant(instance: Instance, amount: int, expires_at: datetime | None) -> str:
        writer = writer_for(instance)
        return writer.grant_credits(
            user_id=writer.owner_user_id(),
            amount=amount,
            source="allowance",
            expires_at=expires_at,
        )

    return _grant


class StripeSignatureError(Exception):
    """Raised when a webhook payload fails signature verification (-> HTTP 400)."""


class StripeGateway(Protocol):
    """The only Stripe surface the handler needs — verify + parse an event."""

    def construct_event(self, payload: bytes, sig_header: str) -> dict[str, Any]:
        """Return the verified event ``{id, type, data: {object: {...}}}``.

        Must raise :class:`StripeSignatureError` if the signature is invalid.
        """
        ...


def _price_id(subscription: dict[str, Any]) -> str | None:
    """Pull the price id off a subscription's first line item, defensively."""
    items = (subscription.get("items") or {}).get("data") or []
    if not items:
        return None
    return ((items[0] or {}).get("price") or {}).get("id")


class BillingService:
    """Applies verified Stripe events to the registry + instance credit ledger."""

    def __init__(
        self,
        *,
        registry: RegistryService,
        stripe: StripeGateway,
        grant_allowance: GrantAllowance,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._registry = registry
        self._stripe = stripe
        self._grant = grant_allowance
        self._now = now

    def handle_webhook(self, payload: bytes, sig_header: str) -> dict[str, Any]:
        """Verify, then apply the event exactly once (idempotent by event id)."""
        event = self._stripe.construct_event(payload, sig_header)  # raises on bad sig
        event_id = event["id"]

        cached = self._registry.get_idempotency(event_id)
        if cached is not None:
            return cached

        result = self._dispatch(event)
        self._registry.record_idempotency(event_id, result)
        return result

    # ── dispatch ──────────────────────────────────────────────────────────────
    def _dispatch(self, event: dict[str, Any]) -> dict[str, Any]:
        etype = event.get("type", "")
        obj = (event.get("data") or {}).get("object") or {}
        if etype == "invoice.paid":
            return self._on_invoice_paid(obj)
        if etype in ("customer.subscription.created", "customer.subscription.updated"):
            return self._on_subscription_upsert(obj)
        if etype == "customer.subscription.deleted":
            return self._on_subscription_deleted(obj)
        return {"status": "ignored", "type": etype}

    def _on_invoice_paid(self, invoice: dict[str, Any]) -> dict[str, Any]:
        customer_id = invoice.get("customer")
        org = (
            self._registry.get_organization_by_stripe_customer(customer_id) if customer_id else None
        )
        if org is None:
            return {"status": "no_org", "customer": customer_id}
        if not org.plan_id:
            return {"status": "no_plan", "org": org.id}

        plan = self._registry.session.get(Plan, org.plan_id)
        if plan is None:
            return {"status": "unknown_plan", "org": org.id, "plan_id": org.plan_id}

        expires_at = self._now() + timedelta(days=_ALLOWANCE_ROLLOVER_DAYS)
        instances = self._registry.list_organization_instances(org.id)
        granted = [
            {
                "instance": inst.id,
                "lot": self._grant(inst, plan.monthly_credit_allowance, expires_at),
            }
            for inst in instances
        ]
        self._registry.record_event(
            "billing.allowance_granted",
            organization_id=org.id,
            detail={"amount": plan.monthly_credit_allowance, "instances": len(granted)},
        )
        return {
            "status": "granted",
            "org": org.id,
            "amount": plan.monthly_credit_allowance,
            "grants": granted,
        }

    def _on_subscription_upsert(self, sub: dict[str, Any]) -> dict[str, Any]:
        customer_id = sub.get("customer")
        org = (
            self._registry.get_organization_by_stripe_customer(customer_id) if customer_id else None
        )
        if org is None:
            return {"status": "no_org", "customer": customer_id}

        price_id = _price_id(sub)
        plan = self._registry.get_plan_by_stripe_price(price_id) if price_id else None
        active = sub.get("status") in ("active", "trialing")
        self._registry.set_organization_billing(
            org.id,
            plan_id=plan.id if plan else None,
            stripe_subscription_id=sub.get("id"),
            status=OrgStatus.ACTIVE if active else OrgStatus.PAST_DUE,
        )
        return {
            "status": "subscription_synced",
            "org": org.id,
            "plan": plan.id if plan else None,
            "active": active,
        }

    def _on_subscription_deleted(self, sub: dict[str, Any]) -> dict[str, Any]:
        customer_id = sub.get("customer")
        org = (
            self._registry.get_organization_by_stripe_customer(customer_id) if customer_id else None
        )
        if org is None:
            return {"status": "no_org", "customer": customer_id}
        # Past-due (not immediately suspended) — a grace window before access is cut.
        self._registry.set_organization_billing(org.id, status=OrgStatus.PAST_DUE)
        return {"status": "subscription_canceled", "org": org.id}
