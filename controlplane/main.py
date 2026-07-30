"""Control-plane FastAPI application (CP-a skeleton + CP-e claim endpoint).

`/health` for monitoring; `/claim` is the signup surface that runs the idempotent
claim (in prod it sits behind the Stripe-subscription webhook). Signup auth,
billing-portal, cancel, and custom-domain endpoints land in later CP-* slices.

The session factory + ``writer_for`` (slot → InstanceWriter, composed from the
secret store) are injected via :func:`configure` so the app is testable without a
live DB / instance.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from controlplane.claim import NoAvailableSlotError
from controlplane.claim_service import UnknownPlanError, run_claim
from controlplane.instance_writer import InstanceWriter
from controlplane.models import Instance
from controlplane.registry import RegistryService

app = FastAPI(title="Content Jumpstart Control Plane", version="0.1.0")


def configure(
    application: FastAPI,
    *,
    session_factory: Callable[[], Any],
    writer_for: Callable[[Instance], InstanceWriter],
) -> None:
    """Wire the registry session factory + instance-writer resolver into the app."""
    application.state.session_factory = session_factory
    application.state.writer_for = writer_for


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
