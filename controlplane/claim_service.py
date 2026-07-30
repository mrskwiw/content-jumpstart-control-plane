"""Claim service (CP-e): the plan-aware entrypoint the signup / webhook calls.

Ties the composition into one call: look up the chosen plan's monthly allowance,
generate a one-time temp admin password, and run the idempotent claim. On a
genuine first claim the temp password is returned (to email the operator, who is
forced to reset it on first login, S-01.4f); on a replayed webhook the cached
claim is returned WITHOUT a password (it was already emailed) and no second slot
is consumed.

``writer_for`` (slot → :class:`InstanceWriter`) is supplied by the caller, which
composes it from the secret store: ``lambda inst: instance_writer_for(store,
inst.secret_ref)``. This keeps the service testable without a live instance DB.
"""

from __future__ import annotations

import secrets as _secrets
from collections.abc import Callable
from dataclasses import asdict, dataclass

from controlplane.claim import ClaimResult, claim_slot
from controlplane.instance_writer import InstanceWriter
from controlplane.models import Instance, Plan
from controlplane.registry import RegistryService

_TRIAL_CREDITS = 3_000  # BILLING-01: 1-month trial grant
_TEMP_PASSWORD_BYTES = 16


class UnknownPlanError(Exception):
    """The requested plan id is not in the registry."""


@dataclass(frozen=True)
class ClaimServiceResult:
    claim: ClaimResult
    admin_email: str
    # One-time temp password to email the operator; None on an idempotent replay
    # (already issued on the first claim).
    temp_password: str | None


def run_claim(
    registry: RegistryService,
    *,
    idempotency_key: str,
    org_name: str,
    admin_email: str,
    plan_id: str,
    writer_for: Callable[[Instance], InstanceWriter],
    trial: bool = False,
) -> ClaimServiceResult:
    # Idempotency first: a replay returns the cached claim with NO new password
    # (the first claim already seeded the admin + emailed the temp password) and
    # does not generate/seed again.
    cached = registry.get_idempotency(idempotency_key)
    if cached is not None:
        return ClaimServiceResult(
            claim=ClaimResult(**cached), admin_email=admin_email, temp_password=None
        )

    plan = registry.session.get(Plan, plan_id)
    if plan is None:
        raise UnknownPlanError(plan_id)

    temp_password = _secrets.token_urlsafe(_TEMP_PASSWORD_BYTES)
    result = claim_slot(
        registry,
        org_name=org_name,
        billing_email=admin_email,
        admin_email=admin_email,
        admin_password=temp_password,
        plan_id=plan_id,
        monthly_allowance=plan.monthly_credit_allowance,
        writer_for=writer_for,
        trial=trial,
        trial_credits=_TRIAL_CREDITS if trial else 0,
    )
    registry.record_idempotency(idempotency_key, asdict(result))
    return ClaimServiceResult(claim=result, admin_email=admin_email, temp_password=temp_password)
