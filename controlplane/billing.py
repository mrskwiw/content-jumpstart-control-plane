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
from controlplane.models import Instance, Organization, OrgStatus, Plan
from controlplane.registry import RegistryService

_ALLOWANCE_ROLLOVER_DAYS = 30  # plan credits roll 30 days then expire (D-BILL-4)

# (instance, amount, source, expires_at) -> lot id. In production this composes the
# secret store + InstanceWriter.grant_credits; tests inject a recording fake. ``source``
# is "allowance" (30-day) for subscription grants or "topup" (never-expiring) for
# one-time purchases (D-BILL-4).
GrantCredits = Callable[[Instance, int, str, "datetime | None"], str]


def grant_credits_for(writer_for: Callable[[Instance], InstanceWriter]) -> GrantCredits:
    """Production :data:`GrantCredits`: resolve the instance's writer and credit its
    owner account with a lot of the given ``source``.

    ``writer_for`` is the same injection the claim path uses — in prod, ``lambda inst:
    instance_writer_for(store, inst)`` (composed from the secret store); tests pass a
    fake. Keeps :class:`BillingService` unaware of the secret manager.
    """

    def _grant(instance: Instance, amount: int, source: str, expires_at: datetime | None) -> str:
        writer = writer_for(instance)
        return writer.grant_credits(
            user_id=writer.owner_user_id(),
            amount=amount,
            source=source,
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
        grant_credits: GrantCredits,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._registry = registry
        self._stripe = stripe
        self._grant = grant_credits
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
        if etype == "checkout.session.completed":
            return self._on_checkout_completed(obj)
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

        if not self._allowance_is_due(org, plan, invoice):
            # Re-subscribing at the same or a lower tier must not mint another
            # allowance. Subscription credits are half the price of top-ups
            # ($0.50 vs $1), so without this a customer who ran dry mid-month could
            # cancel, re-subscribe, and keep buying at the subscription rate
            # indefinitely — making the top-up price meaningless. Upgrades DO grant:
            # paying for more capacity should deliver it immediately.
            self._registry.record_event(
                "billing.allowance_skipped",
                organization_id=org.id,
                detail={
                    "reason": "resubscribe_same_or_lower_tier",
                    "plan_id": plan.id,
                    "previous_plan_id": org.last_allowance_plan_id,
                },
            )
            return {
                "status": "no_grant",
                "reason": "resubscribe_same_or_lower_tier",
                "org": org.id,
                "plan": plan.id,
                "previous_plan": org.last_allowance_plan_id,
            }

        expires_at = self._now() + timedelta(days=_ALLOWANCE_ROLLOVER_DAYS)
        instances = self._registry.list_organization_instances(org.id)
        granted = [
            {
                "instance": inst.id,
                "lot": self._grant(inst, plan.monthly_credit_allowance, "allowance", expires_at),
            }
            for inst in instances
        ]
        self._registry.record_event(
            "billing.allowance_granted",
            organization_id=org.id,
            detail={"amount": plan.monthly_credit_allowance, "instances": len(granted)},
        )
        # Record what was granted so the next create/update can be compared against
        # it. plan_id alone can't serve: it is already the NEW tier by now.
        self._registry.record_allowance_granted(org.id, plan.id, self._now())
        return {
            "status": "granted",
            "org": org.id,
            "amount": plan.monthly_credit_allowance,
            "grants": granted,
        }

    def _allowance_is_due(self, org: Organization, plan: Plan, invoice: dict[str, Any]) -> bool:
        """Whether this paid invoice should mint a fresh monthly allowance.

        Keyed on Stripe's ``billing_reason`` rather than on elapsed time, because
        calendar months are 28–31 days: any "has 30 days passed?" test would wrongly
        withhold a legitimate February renewal.

        * ``subscription_cycle`` — the scheduled renewal. **Always grants.** This is
          the normal case and must never be blocked.
        * ``subscription_create`` / ``subscription_update`` — a new or changed
          subscription. Grants **only on an upgrade**, i.e. a strictly higher price
          tier than the one last granted. Same or lower is the churn arbitrage.
        * Anything else / missing — treated as a cycle and granted. Withholding
          credits somebody paid for is the worse of the two errors, so the unknown
          case fails toward the customer.
        """
        reason = str(invoice.get("billing_reason") or "subscription_cycle")
        if reason not in ("subscription_create", "subscription_update"):
            return True
        previous_id = org.last_allowance_plan_id
        if previous_id is None:
            return True  # never granted before — a first subscription always pays out
        previous = self._registry.session.get(Plan, previous_id)
        if previous is None:
            return True  # unknown history; fail toward the customer
        return plan.price_usd_month > previous.price_usd_month

    def _org_for(self, obj: dict[str, Any]) -> Organization | None:
        """The org a Checkout session or subscription belongs to.

        By Stripe customer first; else by the ``org_id`` this control plane wrote into
        the object's metadata when it created the session (the event is signed, so
        that metadata is ours). A metadata match links the customer to the org if it
        has none, so later invoices find it by customer (BUGS #371).
        """
        customer_id = obj.get("customer")
        if customer_id:
            org = self._registry.get_organization_by_stripe_customer(customer_id)
            if org is not None:
                return org
        org_id = (obj.get("metadata") or {}).get("org_id")
        org = self._registry.session.get(Organization, org_id) if org_id else None
        if org is not None and customer_id and not org.stripe_customer_id:
            self._registry.set_organization_stripe_customer(org.id, customer_id)
        return org

    def _on_subscription_upsert(self, sub: dict[str, Any]) -> dict[str, Any]:
        customer_id = sub.get("customer")
        org = self._org_for(sub)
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

    def _on_checkout_completed(self, session: dict[str, Any]) -> dict[str, Any]:
        """One-time credit top-up purchase → grant a NEVER-expiring ``topup`` lot.

        Only ``mode="payment"`` (one-time) sessions are top-ups; subscription-mode
        checkouts are handled by the subscription/invoice events, so they are ignored
        here. The purchased credit count is carried in ``metadata.credits`` (set when
        the Checkout session is created — top-ups are $1/credit, D-BILL pricing).
        """
        if session.get("mode") != "payment":
            return {"status": "ignored_mode", "mode": session.get("mode")}

        customer_id = session.get("customer")
        org = self._org_for(session)
        if org is None:
            return {"status": "no_org", "customer": customer_id}

        raw = (session.get("metadata") or {}).get("credits")
        if raw is None:
            return {"status": "no_credits", "org": org.id}
        try:
            credits = int(raw)
        except (TypeError, ValueError):
            return {"status": "no_credits", "org": org.id}
        if credits <= 0:
            return {"status": "no_credits", "org": org.id}

        instances = self._registry.list_organization_instances(org.id)
        # source="topup", expires_at=None → never expires (D-BILL-4).
        granted = [
            {"instance": inst.id, "lot": self._grant(inst, credits, "topup", None)}
            for inst in instances
        ]
        self._registry.record_event(
            "billing.topup_granted",
            organization_id=org.id,
            detail={"amount": credits, "instances": len(granted)},
        )
        return {"status": "topup_granted", "org": org.id, "amount": credits, "grants": granted}
