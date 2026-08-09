"""Claim orchestrator (CP-e core): bind a warm slot to a new customer.

Composes the pieces built across S-01: take an ``available`` pool slot (registry,
CP-a), bind the paying org, then — via the direct instance-write layer (CP-d) —
seed the admin (bcrypt, force first-login reset), write instance-global config
(plan / account state / canonical domain), and grant the initial credits (trial
allowance or plan allowance as FEFO lots, S-01.4b). Sub-second, no redeploy.

This is the composition heart of CP-e. The signup + Stripe-subscription webhook
wrapper (idempotent, refund-on-failure) sits ON TOP of this and is the remaining
CP-e work; ``claim_slot`` here is deterministic and unit-testable with fakes.

The instance DSN → :class:`InstanceWriter` resolution is injected as
``writer_for`` so this composes without the secrets manager (CP-h): tests pass a
fake; prod resolves ``instance.secret_ref`` → DSN → ``InstanceWriter``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from controlplane.instance_writer import InstanceWriter
from controlplane.models import Instance
from controlplane.registry import RegistryService

_ALLOWANCE_ROLLOVER_DAYS = 30  # BILLING-01: plan allowance rolls over 30 days
_TRIAL_DAYS = 30  # BILLING-01 v1.1: trial expires after 30 days; it does NOT convert


class NoAvailableSlotError(Exception):
    """The warm pool had no available slot to claim (caller falls back / refills)."""


@dataclass(frozen=True)
class ClaimResult:
    organization_id: str
    instance_id: str
    admin_email: str
    workspace_url: str


def claim_slot(
    registry: RegistryService,
    *,
    org_name: str,
    billing_email: str,
    admin_email: str,
    admin_password: str,
    plan_id: str,
    monthly_allowance: int,
    writer_for: Callable[[Instance], InstanceWriter],
    trial: bool = False,
    trial_credits: int = 0,
    now: datetime | None = None,
) -> ClaimResult:
    """Claim one warm slot for a new customer end to end (or raise).

    Args:
        registry: the control-plane registry.
        org_name / billing_email: the customer org.
        admin_email / admin_password: seeded owner (forced to reset on first login).
        plan_id / monthly_allowance: the chosen tier + its monthly credit grant.
        writer_for: instance → :class:`InstanceWriter` (secret resolution injected).
        trial: if True, account starts in ``trial`` and gets ``trial_credits``
            instead of the monthly allowance.
        trial_credits: trial grant (e.g. 3,000, BILLING-01).
    """
    at = now if now is not None else datetime.now(UTC)

    inst = registry.next_available()
    if inst is None:
        raise NoAvailableSlotError("no available warm slot")

    org = registry.create_organization(name=org_name, billing_email=billing_email, plan_id=plan_id)
    registry.claim(inst.id, org.id)  # AVAILABLE → CLAIMING → ASSIGNED

    # Per-instance control-plane token (BILLING-01 auth): issued once here and written
    # into the instance's own config so it can authenticate calls to the control plane
    # (checkout/upgrade). Only its hash is kept in the registry; delivering it via
    # instance_config avoids ever caching the raw secret in the /claim response.
    control_plane_token = registry.issue_control_plane_token(org.id)

    writer = writer_for(inst)
    admin_uid = writer.seed_admin(email=admin_email, password=admin_password)

    writer.set_instance_config("plan_id", plan_id)
    writer.set_instance_config("account_state", "trial" if trial else "active")
    writer.set_instance_config("monthly_credit_allowance", str(monthly_allowance))
    writer.set_instance_config("control_plane_token", control_plane_token)
    if trial:
        # The trial is bounded by TIME, not by credits: at the end of the window it
        # is over whatever balance remains. The instance's entitlement gate reads
        # this key, and treats a missing value as "don't gate" — so failing to write
        # it here is an unbounded free trial, not a lockout.
        writer.set_instance_config(
            "trial_ends_at",
            (datetime.now(UTC) + timedelta(days=_TRIAL_DAYS)).isoformat(),
        )
    if inst.subdomain_fqdn:
        writer.set_instance_config("canonical_domain", inst.subdomain_fqdn)

    # Initial credits: trial grant (non-expiring for the trial window) OR the
    # first monthly allowance (rolls over 30 days, BILLING-01).
    if trial and trial_credits > 0:
        writer.grant_credits(
            user_id=admin_uid, amount=trial_credits, source="trial", expires_at=None
        )
    elif monthly_allowance > 0:
        writer.grant_credits(
            user_id=admin_uid,
            amount=monthly_allowance,
            source="allowance",
            expires_at=at + timedelta(days=_ALLOWANCE_ROLLOVER_DAYS),
        )

    registry.record_event(
        "claim_complete",
        instance_id=inst.id,
        organization_id=org.id,
        detail={"admin_email": admin_email, "plan_id": plan_id, "trial": trial},
    )

    workspace_url = f"https://{inst.subdomain_fqdn}" if inst.subdomain_fqdn else ""
    return ClaimResult(
        organization_id=org.id,
        instance_id=inst.id,
        admin_email=admin_email,
        workspace_url=workspace_url,
    )


def claim_slot_idempotent(
    registry: RegistryService, *, idempotency_key: str, **claim_kwargs: Any
) -> ClaimResult:
    """Idempotent :func:`claim_slot`, keyed on e.g. a Stripe checkout-session id.

    A replayed webhook returns the FIRST claim's result and does NOT claim a
    second slot. The ``idempotency_keys`` PK backstops concurrent double-record.
    (Full concurrency-safe locking — insert the key before claiming — is part of
    the CP-e webhook wrapper; Stripe's own retries are sequential, which this
    handles.)
    """
    cached = registry.get_idempotency(idempotency_key)
    if cached is not None:
        return ClaimResult(**cached)
    result = claim_slot(registry, **claim_kwargs)
    registry.record_idempotency(idempotency_key, asdict(result))
    return result
