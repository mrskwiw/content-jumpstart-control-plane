"""Stripe billing webhook handler (BILLING-01).

All Stripe activity lives at the control plane (decision B1). This turns verified
Stripe webhook events into registry + credit-ledger effects:

- ``invoice.paid`` → grant the plan's monthly credit allowance to the org's
  instance as a 30-day-expiry ``allowance`` credit lot (spec-billing-01 §D-BILL-4:
  plan credits roll 30 days then expire; FEFO consumes them first).
- ``customer.subscription.*`` → a trigger only: Stripe doesn't deliver events in
  order, so the handler locks the org, lists the customer's subscriptions from Stripe
  and writes the state of the one that counts to the workspace, then the registry
  (plan, subscription id, status; past-due once nothing is live).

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


class SyncInstance(Protocol):
    """Write billing config keys into one instance, all or none."""

    def __call__(self, instance: Instance, values: dict[str, str]) -> None: ...


def instance_sync_for(writer_for: Callable[[Instance], InstanceWriter]) -> SyncInstance:
    """Production :class:`SyncInstance`: the instance's own writer (BUGS #372)."""

    def _sync(instance: Instance, values: dict[str, str]) -> None:
        writer_for(instance).apply_billing_state(values)

    return _sync


# Stripe subscription status → the instance's ``account_state`` (read by its
# entitlement gate, project/backend/services/account_state.py). Statuses absent here
# (incomplete, incomplete_expired) change nothing on the instance: a first payment
# that hasn't gone through yet must not end a running trial.
_INSTANCE_STATE_FOR = {
    "active": "active",
    "trialing": "active",
    "past_due": "past_due",
    "unpaid": "past_due",
    # No live subscription: purchased credits stay spendable until they run out.
    # "paused" is a Stripe trial that ended with no payment method.
    "paused": "expired",
    "canceled": "expired",
}

# When a customer has several subscriptions, the most alive state counts.
_STATE_RANK = {"active": 2, "past_due": 1, "expired": 0}


def _deciding_subscription(subs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The subscription that sets the org's entitlement: most alive, then newest.

    None if none has a state that counts (only unfinished first payments).
    """
    counted = [s for s in subs if str(s.get("status")) in _INSTANCE_STATE_FOR]
    return max(
        counted,
        key=lambda s: (_STATE_RANK[_INSTANCE_STATE_FOR[str(s["status"])]], s.get("created") or 0),
        default=None,
    )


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

    def list_subscriptions(self, customer_id: str) -> list[dict[str, Any]] | None:
        """All the customer's subscriptions as they are now, ended ones included.

        Empty if the customer no longer exists. None only if there is no Stripe to ask
        (the stub): use the event's snapshot.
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
        sync_instance: SyncInstance | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._registry = registry
        self._stripe = stripe
        self._grant = grant_credits
        # None only in tests that don't exercise the instance side; production wires
        # instance_sync_for(writer_for) (main.py).
        self._sync = sync_instance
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
        if etype.startswith("customer.subscription."):
            if etype.endswith(".deleted"):
                obj = {**obj, "status": "canceled"}
            try:
                return self._on_subscription_event(obj)
            except _CustomerConflict as conflict:
                return self._conflict(conflict)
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
        # Held until the allowance is recorded, so two invoices at once can't both
        # see "nothing granted yet" and mint the same tier twice.
        org = self._registry.lock_organization(org.id)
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
        # Record what was granted so the next create/update can be compared against
        # it. plan_id alone can't serve: it is already the NEW tier by now. This comes
        # before the audit event, whose commit would release the lock.
        self._registry.record_allowance_granted(org.id, plan.id, self._now())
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

    def _sync_workspaces(self, org: Organization, values: dict[str, str]) -> None:
        """Write ``values`` into each live instance of ``org`` (BUGS #372).

        A failed write raises :class:`BillingRetryError`, so the event isn't recorded
        and Stripe's redelivery tries again.
        """
        if self._sync is None:
            return
        for inst in self._registry.list_organization_instances(org.id):
            if inst.deprovisioned_at is not None:
                continue
            try:
                self._sync(inst, values)
            except Exception as exc:  # noqa: BLE001 - any failure means "retry later"
                raise BillingRetryError(f"instance {inst.id}: billing state not written") from exc

    def _on_subscription_event(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Bring the workspace and registry to the customer's current Stripe state.

        The event is only a trigger. Under the org's row lock, the subscriptions are
        read from Stripe now, so out-of-order, same-second and concurrent deliveries
        all converge on the same result (BUGS #372).
        """
        customer_id = snapshot.get("customer")
        org = self._org_for(snapshot)
        if org is None:
            return {"status": "no_org", "customer": customer_id}
        org = self._registry.lock_organization(org.id)  # held until the billing commit

        try:
            listed = self._stripe.list_subscriptions(customer_id) if customer_id else None
        except Exception as exc:  # noqa: BLE001 - any failure means "retry later"
            raise BillingRetryError(f"org {org.id}: subscriptions not readable") from exc
        if listed is None:
            listed = [snapshot]
        elif not listed and (
            org.stripe_subscription_id or str(snapshot.get("status")) in _INSTANCE_STATE_FOR
        ):
            # Deleted in Stripe, taking the subscription with it. The snapshot only
            # proves there was one; it may be older, so it must not restore access.
            sub_id = org.stripe_subscription_id or snapshot.get("id")
            listed = [{"id": sub_id, "status": "canceled"}]
        # Each subscription carries the org it was sold to; one sold to another org never
        # decides this one, even if both hang off the same Stripe customer.
        sub = _deciding_subscription(
            [s for s in listed if (s.get("metadata") or {}).get("org_id") in (None, "", org.id)]
        )
        if sub is None:
            return {"status": "no_change", "org": org.id}

        state = _INSTANCE_STATE_FOR[str(sub["status"])]
        active = state == "active"
        price_id = _price_id(sub)
        plan = self._registry.get_plan_by_stripe_price(price_id) if price_id else None
        if active and plan is None:
            # Don't guess the tier: retry until the price is mapped to a plan.
            raise BillingRetryError(f"subscription {sub.get('id')}: no known plan price")

        values = {"account_state": state}
        if active and plan is not None:
            values["trial_ends_at"] = ""  # a paid plan ends the trial's deadline
            values["plan_id"] = plan.id
            values["monthly_credit_allowance"] = str(plan.monthly_credit_allowance)
        self._sync_workspaces(org, values)

        # Past-due (not suspended) once nothing is live: a grace window.
        self._registry.set_organization_billing(
            org.id,
            plan_id=plan.id if plan else None,
            stripe_subscription_id=sub.get("id"),
            status=OrgStatus.ACTIVE if active else OrgStatus.PAST_DUE,
        )
        return {
            "status": "subscription_canceled" if state == "expired" else "subscription_synced",
            "org": org.id,
            "plan": plan.id if plan else None,
            "active": active,
        }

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
