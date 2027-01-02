"""Stripe Checkout session creation (BILLING-01, control-plane side).

The outbound half of billing: builds the parameters for a Stripe Checkout session and
asks the injected :class:`CheckoutGateway` to create it, returning the redirect URL the
instance sends the buyer to. The metadata written here (``org_id``, and ``credits`` for
top-ups) is exactly what :mod:`controlplane.billing` reads back on
``checkout.session.completed`` / the subscription events — the two halves close the loop.

Dependency-injected: the real ``stripe.checkout.Session.create`` call lives behind the
Protocol, so the price-selection + metadata orchestration (the substantive part) is
unit-testable without the Stripe SDK, a live account, or a network call. Only the
gateway implementation needs the live credential.
"""

from __future__ import annotations

from typing import Protocol

from controlplane.models import Organization, OrgStatus, Plan
from controlplane.registry import RegistryService

# $1 per credit for one-time top-ups (D-BILL: top-ups $1/credit, never expire).
TOPUP_UNIT_CENTS = 100  # $1 a credit
_TOPUP_UNIT_CENTS = TOPUP_UNIT_CENTS

# The top-up sizes customers may buy (owner, 2027-01-01, BUGS #371).
TOPUP_AMOUNTS: tuple[int, ...] = (100, 500, 1_000, 2_500)


class CheckoutError(Exception):
    """Checkout could not be created (unknown org/plan, missing Stripe price id)."""


class CheckoutGateway(Protocol):
    """The outbound Stripe surface — create a Checkout session, return its URL."""

    def create_customer(
        self, *, email: str, name: str, metadata: dict[str, str], idempotency_key: str
    ) -> str:
        """Create a Stripe customer and return its id."""
        ...

    def subscription_session(
        self,
        *,
        customer_id: str | None,
        price_id: str,
        success_url: str,
        cancel_url: str,
        metadata: dict[str, str],
    ) -> str: ...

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
    ) -> str: ...

    def update_subscription(self, *, subscription_id: str, price_id: str) -> None:
        """Switch an existing subscription to ``price_id`` (Stripe prorates the $)."""
        ...


class CheckoutService:
    """Composes Checkout parameters from the registry, delegates creation to the gateway."""

    def __init__(
        self,
        *,
        registry: RegistryService,
        gateway: CheckoutGateway,
        success_url: str,
        cancel_url: str,
    ) -> None:
        self._registry = registry
        self._gateway = gateway
        self._success_url = success_url
        self._cancel_url = cancel_url

    def _org(self, organization_id: str) -> Organization:
        org = self._registry.session.get(Organization, organization_id)
        if org is None:
            raise CheckoutError(f"unknown organization: {organization_id}")
        return org

    def _customer(self, org: Organization) -> str:
        """The org's Stripe customer, created and saved on its first checkout.

        Every webhook finds the org by this id (invoice.paid carries nothing else), so
        it must exist before any payment does. The idempotency key makes a retried
        first checkout reuse the same customer (BUGS #371).
        """
        if org.stripe_customer_id:
            return org.stripe_customer_id
        customer_id = self._gateway.create_customer(
            email=org.billing_email,
            name=org.name,
            metadata={"org_id": org.id},
            idempotency_key=f"cj-org-customer-{org.id}",
        )
        # Link only if still unset: a webhook may have linked the org's existing
        # customer while Stripe was answering, and that link must win.
        if not self._registry.link_stripe_customer_if_unset(org.id, customer_id):
            self._registry.session.refresh(org)
            if org.stripe_customer_id:
                return org.stripe_customer_id
        return customer_id

    def _return_urls(self, org: Organization) -> tuple[str, str]:
        """Send the buyer back to their own workspace's Credits tab after Checkout.

        Falls back to the configured URLs when the org has no workspace hostname.
        """
        host = self._registry.workspace_host(org.id)
        if not host:
            return self._success_url, self._cancel_url
        base = f"https://{host}/dashboard/settings?tab=credits&checkout="
        return base + "success", base + "cancelled"

    def subscription_checkout(self, organization_id: str, plan_id: str) -> str:
        """Start a subscription Checkout for a plan, at its monthly price.

        Billing is monthly only: the annual option was dropped 2027-01-01.
        """
        org = self._org(organization_id)
        plan = self._registry.session.get(Plan, plan_id)
        if plan is None:
            raise CheckoutError(f"unknown plan: {plan_id}")
        price_id = plan.stripe_price_id_month
        if not price_id:
            raise CheckoutError(f"plan {plan_id} has no Stripe monthly price id")
        success_url, cancel_url = self._return_urls(org)
        return self._gateway.subscription_session(
            customer_id=self._customer(org),
            price_id=price_id,
            success_url=success_url,
            cancel_url=cancel_url,
            metadata={"org_id": org.id, "plan_id": plan.id},
        )

    def change_plan(self, organization_id: str, new_plan_id: str) -> None:
        """Upgrade/downgrade an org's live subscription to another plan.

        Switches the Stripe subscription's price (Stripe prorates the charge); the
        resulting ``customer.subscription.updated`` webhook syncs the new tier into the
        registry. Requires an existing subscription — a first-time subscribe goes
        through :meth:`subscription_checkout` instead.
        """
        org = self._org(organization_id)
        if not org.stripe_subscription_id:
            raise CheckoutError(f"org {organization_id} has no active subscription to change")
        plan = self._registry.session.get(Plan, new_plan_id)
        if plan is None:
            raise CheckoutError(f"unknown plan: {new_plan_id}")
        price_id = plan.stripe_price_id_month
        if not price_id:
            raise CheckoutError(f"plan {new_plan_id} has no Stripe monthly price id")
        self._gateway.update_subscription(
            subscription_id=org.stripe_subscription_id, price_id=price_id
        )

    def topup_checkout(self, organization_id: str, credits: int) -> str:
        """Start a one-time top-up Checkout for ``credits`` credits ($1 each).

        The ``credits`` metadata written here is what the ``checkout.session.completed``
        webhook grants as a never-expiring lot.
        """
        if credits not in TOPUP_AMOUNTS:
            sizes = ", ".join(f"{n:,}" for n in TOPUP_AMOUNTS)
            raise CheckoutError(f"top-ups come in {sizes} credits")
        org = self._org(organization_id)
        # Credits are sold only on top of a live subscription (owner rule, BUGS #373).
        if not org.stripe_subscription_id or org.status != OrgStatus.ACTIVE.value:
            raise CheckoutError("credits can only be bought with an active subscription")
        success_url, cancel_url = self._return_urls(org)
        return self._gateway.payment_session(
            customer_id=self._customer(org),
            unit_amount_cents=_TOPUP_UNIT_CENTS,
            quantity=credits,
            product_name=f"{credits:,} Content Jumpstart credits",
            success_url=success_url,
            cancel_url=cancel_url,
            metadata={"org_id": org.id, "credits": str(credits)},
        )
