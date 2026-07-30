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

from controlplane.models import Organization, Plan
from controlplane.registry import RegistryService

# $1 per credit for one-time top-ups (D-BILL: top-ups $1/credit, never expire).
_TOPUP_UNIT_CENTS = 100


class CheckoutError(Exception):
    """Checkout could not be created (unknown org/plan, missing Stripe price id)."""


class CheckoutGateway(Protocol):
    """The outbound Stripe surface — create a Checkout session, return its URL."""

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

    def subscription_checkout(
        self, organization_id: str, plan_id: str, *, annual: bool = False
    ) -> str:
        """Start a subscription Checkout for a plan (annual = the 10×-monthly price)."""
        org = self._org(organization_id)
        plan = self._registry.session.get(Plan, plan_id)
        if plan is None:
            raise CheckoutError(f"unknown plan: {plan_id}")
        price_id = plan.stripe_price_id_year if annual else plan.stripe_price_id_month
        if not price_id:
            raise CheckoutError(
                f"plan {plan_id} has no Stripe {'annual' if annual else 'monthly'} price id"
            )
        return self._gateway.subscription_session(
            customer_id=org.stripe_customer_id,
            price_id=price_id,
            success_url=self._success_url,
            cancel_url=self._cancel_url,
            metadata={"org_id": org.id, "plan_id": plan.id},
        )

    def change_plan(self, organization_id: str, new_plan_id: str, *, annual: bool = False) -> None:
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
        price_id = plan.stripe_price_id_year if annual else plan.stripe_price_id_month
        if not price_id:
            raise CheckoutError(
                f"plan {new_plan_id} has no Stripe {'annual' if annual else 'monthly'} price id"
            )
        self._gateway.update_subscription(
            subscription_id=org.stripe_subscription_id, price_id=price_id
        )

    def topup_checkout(self, organization_id: str, credits: int) -> str:
        """Start a one-time top-up Checkout for ``credits`` credits ($1 each).

        The ``credits`` metadata written here is what the ``checkout.session.completed``
        webhook grants as a never-expiring lot.
        """
        if credits <= 0:
            raise CheckoutError("credits must be a positive integer")
        org = self._org(organization_id)
        return self._gateway.payment_session(
            customer_id=org.stripe_customer_id,
            unit_amount_cents=_TOPUP_UNIT_CENTS,
            quantity=credits,
            product_name=f"{credits} credits",
            success_url=self._success_url,
            cancel_url=self._cancel_url,
            metadata={"org_id": org.id, "credits": str(credits)},
        )
