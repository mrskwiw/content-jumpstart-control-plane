"""Control-plane FastAPI application (CP-a skeleton + CP-e claim endpoint).

`/health` for monitoring; `/claim` is the signup surface that runs the idempotent
claim (in prod it sits behind the Stripe-subscription webhook). Signup auth,
billing-portal, cancel, and custom-domain endpoints land in later CP-* slices.

The session factory + ``writer_for`` (slot → InstanceWriter, composed from the
secret store) are injected via :func:`configure` so the app is testable without a
live DB / instance.
"""

from __future__ import annotations

import secrets as _secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict

from controlplane.billing import (
    BillingRetryError,
    BillingService,
    GrantCredits,
    StripeGateway,
    StripeSignatureError,
    instance_sync_for,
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
    refill_runner: Callable[[int], int] | None = None,
    admin_token: str = "",
) -> None:
    """Wire the registry session factory + instance-writer resolver into the app.

    ``stripe_gateway`` + ``grant_credits`` enable the Stripe webhook endpoint;
    ``checkout_gateway`` (+ success/cancel URLs) enables the checkout endpoints;
    ``refill_runner`` (+ ``admin_token``) enables ``POST /admin/refill``. When a
    capability's deps are unset the corresponding endpoint returns 503.
    """
    application.state.session_factory = session_factory
    application.state.writer_for = writer_for
    application.state.stripe_gateway = stripe_gateway
    application.state.grant_credits = grant_credits
    application.state.checkout_gateway = checkout_gateway
    application.state.checkout_success_url = checkout_success_url
    application.state.checkout_cancel_url = checkout_cancel_url
    application.state.refill_runner = refill_runner
    application.state.admin_token = admin_token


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
            # No claimable slot. The warm pool is deliberately empty (slots bill from the
            # moment they exist, so none are pre-provisioned before a paying customer) and
            # NOTHING auto-provisions on this path: /admin/refill is the only thing that
            # creates slots. The previous copy here promised "we'll email you shortly",
            # which no code delivered — a paid signup would have been told to wait for a
            # message that was never sent. Say what is actually true instead.
            raise HTTPException(
                status_code=503,
                detail=(
                    "Your dedicated instance isn't ready yet — provisioning is started "
                    "manually while we're in early access. Contact support and we'll set "
                    "it up, usually within one business day."
                ),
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

    def _apply() -> dict[str, Any]:
        with session_factory() as session:
            registry = RegistryService(session)
            service = BillingService(
                registry=registry,
                stripe=gateway,
                grant_credits=grant,
                # Subscriptions reach the workspace's own plan/trial/state (BUGS #372).
                sync_instance=instance_sync_for(request.app.state.writer_for),
            )
            try:
                return service.handle_webhook(payload, sig_header)
            except StripeSignatureError as exc:
                raise HTTPException(status_code=400, detail="Invalid Stripe signature") from exc
            except BillingRetryError as exc:
                # Not recorded: Stripe redelivers, and the retry is applied afresh.
                raise HTTPException(status_code=503, detail="Billing event deferred") from exc

    # Stripe and workspace-database calls block; keep them off the event loop.
    return await run_in_threadpool(_apply)


# ── Checkout endpoints (per-instance bearer token auth) ─────────────────────────


class SubscriptionCheckoutRequest(BaseModel):
    # Monthly only (annual dropped 2027-01-01). Unknown fields are refused so an old
    # client sending "annual": true gets a 422, not a monthly charge it didn't ask for.
    model_config = ConfigDict(extra="forbid")

    plan_id: str


class TopupCheckoutRequest(BaseModel):
    credits: int


class ChangePlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # see SubscriptionCheckoutRequest

    plan_id: str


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
            url = service.subscription_checkout(org.id, body.plan_id)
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
            service.change_plan(org.id, body.plan_id)
        except CheckoutError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "plan_changed", "plan_id": body.plan_id}


# ── Admin: warm-pool refill trigger (admin-token auth) ──────────────────────────


class RefillRequest(BaseModel):
    target: int


class RefillResponse(BaseModel):
    added: int
    target: int


def _require_admin(request: Request) -> None:
    """Gate an admin endpoint on ``Authorization: Bearer <CONTROL_PLANE_ADMIN_TOKEN>``.

    A constant-time compare avoids leaking the token via timing. When no admin token
    is configured the endpoint is closed (503) rather than open — fail safe.
    """
    expected: str = request.app.state.admin_token or ""
    if not expected:
        raise HTTPException(status_code=503, detail="Admin API is not configured")
    header = request.headers.get("Authorization", "")
    provided = header[7:].strip() if header.startswith("Bearer ") else ""
    if not (provided and _secrets.compare_digest(provided, expected)):
        raise HTTPException(status_code=401, detail="Invalid or missing admin token")


@app.post("/admin/refill", response_model=RefillResponse)
def admin_refill(body: RefillRequest, request: Request) -> RefillResponse:
    """Provision blank warm-pool slots up to ``target`` (synchronous, admin-only).

    This is the trigger that makes provisioning actually run — the pool is otherwise
    only populated by an explicit call here. Runs one refill pass and returns how many
    slots it added. Long targets can exceed an HTTP timeout (each slot is a full
    cloud provision); a background/scheduled runner is the follow-up for scale.
    """
    _require_admin(request)
    if body.target < 0:
        raise HTTPException(status_code=400, detail="target must be non-negative")
    runner: Callable[[int], int] | None = request.app.state.refill_runner
    if runner is None:
        raise HTTPException(status_code=503, detail="Provisioning is not configured")
    added = runner(body.target)
    return RefillResponse(added=added, target=body.target)
