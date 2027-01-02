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

from controlplane.checkout import TOPUP_UNIT_CENTS
from controlplane.instance_writer import InstanceWriter
from controlplane.models import Instance, Organization, OrgStatus, Plan
from controlplane.registry import RegistryService

_ALLOWANCE_ROLLOVER_DAYS = 30  # plan credits roll 30 days then expire (D-BILL-4)


# (instance, amount, source, expires_at) -> lot id. In production this composes the
# secret store + InstanceWriter.grant_credits; tests inject a recording fake. ``source``
# is "allowance" (30-day) for subscription grants or "topup" (never-expiring) for
# one-time purchases (D-BILL-4).
class GrantCredits(Protocol):
    """Credit an instance's owner with a lot; ``key`` makes a repeat a no-op."""

    def __call__(
        self, instance: Instance, amount: int, source: str, expires_at: datetime | None, *, key: str
    ) -> str: ...


class BillingRetryError(Exception):
    """The event can't be applied correctly yet: answer 503 so Stripe redelivers.

    Raised before anything is recorded, so the retry is processed afresh.
    """


class _CustomerConflict(Exception):
    """An event's Stripe customer disagrees with the org its metadata names."""

    def __init__(self, organization_id: str, customer_id: str | None) -> None:
        super().__init__(organization_id)
        self.organization_id = organization_id
        self.customer_id = customer_id


def grant_credits_for(writer_for: Callable[[Instance], InstanceWriter]) -> GrantCredits:
    """Production :data:`GrantCredits`: resolve the instance's writer and credit its
    owner account with a lot of the given ``source``.

    ``writer_for`` is the same injection the claim path uses — in prod, ``lambda inst:
    instance_writer_for(store, inst)`` (composed from the secret store); tests pass a
    fake. Keeps :class:`BillingService` unaware of the secret manager.
    """

    def _grant(
        instance: Instance, amount: int, source: str, expires_at: datetime | None, *, key: str
    ) -> str:
        writer = writer_for(instance)
        return writer.grant_credits(
            user_id=writer.owner_user_id(),
            amount=amount,
            source=source,
            expires_at=expires_at,
            key=key,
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


def _is_proration(line: dict[str, Any]) -> bool:
    """Whether an invoice line is a proration adjustment (both API shapes)."""
    if line.get("proration"):
        return True
    item = ((line.get("parent") or {}).get("subscription_item_details")) or {}
    return bool(item.get("proration"))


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
            try:
                return self._on_invoice_paid(obj)
            except _CustomerConflict as conflict:
                return self._conflict(conflict)
        if etype in ("customer.subscription.created", "customer.subscription.updated"):
            try:
                return self._on_subscription_upsert(obj)
            except _CustomerConflict as conflict:
                return self._conflict(conflict)
        if etype == "customer.subscription.deleted":
            return self._on_subscription_deleted(obj)
        try:
            if etype in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
                return self._on_checkout_completed(obj)
        except _CustomerConflict as conflict:
            return self._conflict(conflict)
        return {"status": "ignored", "type": etype}

    def _conflict(self, conflict: _CustomerConflict) -> dict[str, Any]:
        """Apply nothing; keep the event on record for a human to reconcile."""
        self._registry.record_event(
            "billing.customer_conflict",
            organization_id=conflict.organization_id,
            detail={"event_customer": conflict.customer_id},
        )
        return {
            "status": "customer_conflict",
            "org": conflict.organization_id,
            "customer": conflict.customer_id,
        }

    def _on_invoice_paid(self, invoice: dict[str, Any]) -> dict[str, Any]:
        customer_id = invoice.get("customer")
        # The subscription's metadata (org_id, written at checkout) is copied onto its
        # invoices: subscription_details (older API versions) or parent.subscription_details.
        details = invoice.get("subscription_details") or (
            (invoice.get("parent") or {}).get("subscription_details") or {}
        )
        org = self._org_for({"customer": customer_id, "metadata": details.get("metadata") or {}})
        if org is None:
            if str(invoice.get("billing_reason") or "").startswith("subscription"):
                # A paid subscription invoice whose org isn't known *yet* (its
                # subscription event may still be on the way): don't record it, so
                # Stripe's redelivery can grant once the org is linked.
                raise BillingRetryError(f"invoice {invoice.get('id')}: org not known yet")
            return {"status": "no_org", "customer": customer_id}
        lines = (invoice.get("lines") or {}).get("data")
        if lines is not None:
            # Grant for the plan this invoice bills. It can arrive before
            # customer.subscription.created moves the org off its old/trial plan.
            plan = self._plan_billed(lines)
            if plan is None:
                raise BillingRetryError(f"invoice {invoice.get('id')}: no known plan price")
        else:
            # Legacy shape without line items: fall back to the org's recorded plan.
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
                "lot": self._grant(
                    inst,
                    plan.monthly_credit_allowance,
                    "allowance",
                    expires_at,
                    key=f"allowance:{invoice.get('id')}",
                ),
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

    def _plan_billed(self, lines: list[dict[str, Any]]) -> Plan | None:
        """The plan whose Stripe price appears on an invoice's line items.

        Reads both line shapes: ``price.id`` (older API versions) and
        ``pricing.price_details.price`` (2025+).
        """
        # A plan change bills a proration credit for the old price next to the charge
        # for the new one; only charged lines (amount > 0) say what tier was bought.
        # Among those, the recurring line (not a proration adjustment) decides.
        charged = [ln for ln in lines if ln and (ln.get("amount") is None or ln["amount"] > 0)]
        charged.sort(key=_is_proration)  # False (recurring) first; stable otherwise
        for line in charged:
            price = line.get("price")
            candidates = [
                price.get("id") if isinstance(price, dict) else price,
                ((line.get("pricing") or {}).get("price_details") or {}).get("price"),
            ]
            for price_id in candidates:
                if isinstance(price_id, str) and price_id:
                    plan = self._registry.get_plan_by_stripe_price(price_id)
                    if plan is not None:
                        return plan
        return None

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
        org_id = (obj.get("metadata") or {}).get("org_id")
        if customer_id:
            org = self._registry.get_organization_by_stripe_customer(customer_id)
            if org is not None:
                # The customer and the org this service wrote into metadata must agree.
                if org_id and org_id != org.id:
                    raise _CustomerConflict(org_id, customer_id)
                return org
        org = self._registry.session.get(Organization, org_id) if org_id else None
        if org is None or not customer_id:
            return org
        # Link only if the org has no customer yet (atomic); a different customer
        # already on the org means this event belongs to someone else's billing.
        if not self._registry.link_stripe_customer_if_unset(org.id, customer_id):
            self._registry.session.refresh(org)
            if org.stripe_customer_id != customer_id:
                raise _CustomerConflict(org.id, customer_id)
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
        # A delayed method completes the session unpaid; it is granted when
        # checkout.session.async_payment_succeeded reports it paid (Codex on #371).
        if session.get("payment_status") != "paid":
            return {"status": "not_paid", "payment_status": session.get("payment_status")}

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
        # Grant only what was actually paid for, at the top-up price this service
        # charges: metadata alone must not decide the grant (Codex on #371).
        paid = session.get("amount_total")
        if paid != credits * TOPUP_UNIT_CENTS or str(session.get("currency", "")).lower() != "usd":
            self._registry.record_event(
                "billing.topup_amount_mismatch",
                organization_id=org.id,
                detail={
                    "credits": credits,
                    "amount_total": paid,
                    "currency": session.get("currency"),
                },
            )
            return {"status": "amount_mismatch", "org": org.id}

        instances = self._registry.list_organization_instances(org.id)
        # source="topup", expires_at=None → never expires (D-BILL-4).
        # Keyed by the Checkout session: completed + async_payment_succeeded, or a
        # retry after a crash, all land on the same lot.
        granted = [
            {
                "instance": inst.id,
                "lot": self._grant(inst, credits, "topup", None, key=f"topup:{session.get('id')}"),
            }
            for inst in instances
        ]
        self._registry.record_event(
            "billing.topup_granted",
            organization_id=org.id,
            detail={"amount": credits, "instances": len(granted)},
        )
        return {"status": "topup_granted", "org": org.id, "amount": credits, "grants": granted}
