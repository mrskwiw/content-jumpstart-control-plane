"""Control-plane FastAPI application (CP-a skeleton + CP-e claim endpoint).

`/health` for monitoring; `/claim` is the signup surface that runs the idempotent
claim (in prod it sits behind the Stripe-subscription webhook). Signup auth,
billing-portal, cancel, and custom-domain endpoints land in later CP-* slices.

The session factory + ``writer_for`` (slot → InstanceWriter, composed from the
secret store) are injected via :func:`configure` so the app is testable without a
live DB / instance.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from controlplane.billing import (
    BillingService,
    GrantCredits,
    StripeGateway,
    StripeSignatureError,
)
from controlplane.checkout import CheckoutError, CheckoutGateway, CheckoutService
from controlplane.claim import NoAvailableSlotError
from controlplane.claim_service import UnknownPlanError, run_claim
from controlplane.instance_writer import InstanceWriter
from controlplane.models import Instance, Organization
from controlplane.registry import RegistryService


@asynccontextmanager
async def _lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Wire the app from deploy env at startup (no-op when DATABASE_URL is unset, so
    tests that inject their own config are unaffected). Lazy import breaks the cycle."""
    from controlplane.bootstrap import bootstrap_from_env

    bootstrap_from_env(application)
    yield


app = FastAPI(title="Content Jumpstart Control Plane", version="0.1.0", lifespan=_lifespan)


def configure(
    application: FastAPI,
    *,
    session_factory: Callable[[], Any],
    writer_for: Callable[[Instance], InstanceWriter],
    stripe_gateway: StripeGateway | None = None,
    grant_credits: GrantCredits | None = None,
    checkout_gateway: CheckoutGateway | None = None,
    checkout_success_url: str = "",
    checkout_cancel_url: str = "",
) -> None:
    """Wire the registry session factory + instance-writer resolver into the app.

    ``stripe_gateway`` + ``grant_credits`` enable the Stripe webhook endpoint;
    ``checkout_gateway`` (+ success/cancel URLs) enables the checkout endpoints. When
    a capability's deps are unset the corresponding endpoint returns 503.
    """
    application.state.session_factory = session_factory
    application.state.writer_for = writer_for
    application.state.stripe_gateway = stripe_gateway
    application.state.grant_credits = grant_credits
    application.state.checkout_gateway = checkout_gateway
    application.state.checkout_success_url = checkout_success_url
    application.state.checkout_cancel_url = checkout_cancel_url


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


class ClaimRequest(BaseModel):
    idempotency_key: str
    org_name: str
    admin_email: str
    plan_id: str
    trial: bool = False


class ClaimResponse(BaseModel):
    workspace_url: str
    admin_email: str
    temp_password: str | None
    organization_id: str


@app.post("/claim", response_model=ClaimResponse)
def claim_endpoint(body: ClaimRequest, request: Request) -> ClaimResponse:
    """Claim a warm slot for a new customer (idempotent on ``idempotency_key``)."""
    session_factory = request.app.state.session_factory
    writer_for = request.app.state.writer_for

    with session_factory() as session:
        registry = RegistryService(session)
        try:
            result = run_claim(
                registry,
                idempotency_key=body.idempotency_key,
                org_name=body.org_name,
                admin_email=body.admin_email,
                plan_id=body.plan_id,
                writer_for=writer_for,
                trial=body.trial,
            )
        except UnknownPlanError as exc:
            raise HTTPException(status_code=400, detail=f"Unknown plan: {exc}") from exc
        except NoAvailableSlotError as exc:
            # Pool exhausted by a burst — never fail the signup; the refill worker
            # provisions on demand and the customer is emailed when ready.
            raise HTTPException(
                status_code=503,
                detail="Your workspace is being prepared — we'll email you shortly.",
            ) from exc

    return ClaimResponse(
        workspace_url=result.claim.workspace_url,
        admin_email=result.admin_email,
        temp_password=result.temp_password,
        organization_id=result.claim.organization_id,
    )


@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request) -> dict[str, Any]:
    """Stripe subscription/invoice webhook — verify, then apply the event once.

    The raw body + ``Stripe-Signature`` header are handed to the injected
    :class:`BillingService`; a bad signature is a 400. Idempotency (by Stripe event
    id) lives in the service, so Stripe's at-least-once delivery is safe.
    """
    gateway: StripeGateway | None = request.app.state.stripe_gateway
    grant: GrantCredits | None = request.app.state.grant_credits
    if gateway is None or grant is None:
        raise HTTPException(status_code=503, detail="Billing is not configured")

    payload = await request.body()
    sig_header = request.headers.get("Stripe-Signature", "")
    session_factory = request.app.state.session_factory

    with session_factory() as session:
        registry = RegistryService(session)
        service = BillingService(registry=registry, stripe=gateway, grant_credits=grant)
        try:
            return service.handle_webhook(payload, sig_header)
        except StripeSignatureError as exc:
            raise HTTPException(status_code=400, detail="Invalid Stripe signature") from exc


# ── Checkout endpoints (per-instance bearer token auth) ─────────────────────────


class SubscriptionCheckoutRequest(BaseModel):
    plan_id: str
    annual: bool = False


class TopupCheckoutRequest(BaseModel):
    credits: int


class ChangePlanRequest(BaseModel):
    plan_id: str
    annual: bool = False


class CheckoutUrlResponse(BaseModel):
    checkout_url: str


def _authenticated_org(registry: RegistryService, request: Request) -> Organization:
    """Resolve the org from the ``Authorization: Bearer <token>`` header (401 if bad)."""
    header = request.headers.get("Authorization", "")
    token = header[7:].strip() if header.startswith("Bearer ") else ""
    org = registry.get_organization_by_control_plane_token(token)
    if org is None:
        raise HTTPException(status_code=401, detail="Invalid or missing control-plane token")
    return org


def _checkout_service(request: Request, registry: RegistryService) -> CheckoutService:
    gateway: CheckoutGateway | None = request.app.state.checkout_gateway
    if gateway is None:
        raise HTTPException(status_code=503, detail="Checkout is not configured")
    return CheckoutService(
        registry=registry,
        gateway=gateway,
        success_url=request.app.state.checkout_success_url,
        cancel_url=request.app.state.checkout_cancel_url,
    )


@app.post("/checkout/subscription", response_model=CheckoutUrlResponse)
def create_subscription_checkout(
    body: SubscriptionCheckoutRequest, request: Request
) -> CheckoutUrlResponse:
    """Start a subscription Checkout for the authenticated org's chosen plan."""
    with request.app.state.session_factory() as session:
        registry = RegistryService(session)
        org = _authenticated_org(registry, request)
        service = _checkout_service(request, registry)
        try:
            url = service.subscription_checkout(org.id, body.plan_id, annual=body.annual)
        except CheckoutError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return CheckoutUrlResponse(checkout_url=url)


@app.post("/checkout/topup", response_model=CheckoutUrlResponse)
def create_topup_checkout(body: TopupCheckoutRequest, request: Request) -> CheckoutUrlResponse:
    """Start a one-time credit top-up Checkout for the authenticated org."""
    with request.app.state.session_factory() as session:
        registry = RegistryService(session)
        org = _authenticated_org(registry, request)
        service = _checkout_service(request, registry)
        try:
            url = service.topup_checkout(org.id, body.credits)
        except CheckoutError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return CheckoutUrlResponse(checkout_url=url)


@app.post("/checkout/change-plan")
def change_plan(body: ChangePlanRequest, request: Request) -> dict[str, str]:
    """Upgrade/downgrade the authenticated org's live subscription (Stripe prorates)."""
    with request.app.state.session_factory() as session:
        registry = RegistryService(session)
        org = _authenticated_org(registry, request)
        service = _checkout_service(request, registry)
        try:
            service.change_plan(org.id, body.plan_id, annual=body.annual)
        except CheckoutError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "plan_changed", "plan_id": body.plan_id}
