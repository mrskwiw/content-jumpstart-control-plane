"""Provision exactly one slot and hand it to a named customer (operator CLI).

Why this exists
---------------
The warm pool is deliberately **empty**: a Render service bills from the moment it is
created, not from first use, so every idle slot is real money burning before anyone has
paid. But the claim path can only hand out a slot that already exists — ``/claim`` picks
an AVAILABLE row and raises :class:`NoAvailableSlotError` otherwise, and the only thing
that ever creates rows is a refill pass.

This closes that gap **without** re-introducing standing cost: provision one slot, claim
it immediately for the customer, and leave the pool back at zero. Net effect is
pay-per-customer — you only ever hold instances that have someone on them.

Ordering is deliberate: **claim first, provision only if that fails.** Re-running with
the same idempotency key must not spend money twice. ``run_claim`` short-circuits on a
cached key and returns the original result without consuming a slot, so a repeat run of a
customer who already has an instance provisions nothing. Refilling first would burn a
fresh $7/mo service before discovering the claim was a replay.

Everything here composes through :func:`controlplane.bootstrap.compose`, i.e. the exact
wiring the served app uses — deliberately not a second, drift-prone composition root.

Usage (needs the control-plane env: DATABASE_URL, CONTROL_PLANE_SECRET_KEY, NEON_API_KEY,
RENDER_*, CLOUDFLARE_*)::

    python -m controlplane.provision_assign \
        --org "Acme Agency" --email admin@acme.com --plan starter --trial

    python -m controlplane.provision_assign ... --dry-run   # spend nothing, show the plan
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from controlplane.claim import NoAvailableSlotError
from controlplane.claim_service import UnknownPlanError, run_claim
from controlplane.models import InstanceState
from controlplane.registry import RegistryService

logger = logging.getLogger(__name__)

# Slots that are ready or becoming ready — the same states refill counts as "the pool".
_POOL_STATES = (InstanceState.AVAILABLE, InstanceState.PROVISIONING)


class ProvisionAssignError(RuntimeError):
    """The slot could not be provisioned or could not be claimed after provisioning."""


@dataclass(frozen=True)
class AssignResult:
    workspace_url: str
    admin_email: str
    # One-time temp password; None when this was an idempotent replay (already issued).
    temp_password: str | None
    organization_id: str
    slots_provisioned: int
    # True when an existing AVAILABLE slot (or a cached claim) served the request, so
    # nothing new was created and nothing new is being billed.
    reused_existing: bool
    # AVAILABLE slots left over afterwards. Should be 0 — anything else is idle spend.
    idle_slots_remaining: int


def default_idempotency_key(admin_email: str, plan_id: str) -> str:
    """Stable key so re-running for the same customer replays instead of double-spending."""
    return f"manual-assign:{admin_email.strip().lower()}:{plan_id}"


def provision_and_assign(
    *,
    session_factory: Callable[[], Any],
    writer_for: Callable[..., Any],
    refill_runner: Callable[[int], int] | None,
    org_name: str,
    admin_email: str,
    plan_id: str,
    idempotency_key: str,
    trial: bool = False,
) -> AssignResult:
    """Claim a slot for the customer, provisioning exactly one first if none is free.

    Raises :class:`ProvisionAssignError` if provisioning is unconfigured, produced
    nothing, or the slot still could not be claimed afterwards.
    """

    def _try_claim() -> Any:
        with session_factory() as session:
            return run_claim(
                RegistryService(session),
                idempotency_key=idempotency_key,
                org_name=org_name,
                admin_email=admin_email,
                plan_id=plan_id,
                writer_for=writer_for,
                trial=trial,
            )

    def _idle() -> int:
        with session_factory() as session:
            return RegistryService(session).count_slots((InstanceState.AVAILABLE,))

    # 1. Claim first. A cached idempotency key or a leftover AVAILABLE slot means we
    #    must NOT provision — that is the whole double-spend guard.
    try:
        result = _try_claim()
        logger.info("claimed an existing slot (or replayed a cached claim); provisioned nothing")
        return _result(result, provisioned=0, reused=True, idle=_idle())
    except NoAvailableSlotError:
        pass

    # 2. Nothing free. Provision exactly one.
    if refill_runner is None:
        raise ProvisionAssignError(
            "Provisioning is not configured: platform_config_from_env() returned None. "
            "Set NEON_API_KEY, NEON_DB_ORG_SHARDS, RENDER_API_KEY, RENDER_WORKSPACE_ID, "
            "RENDER_REPO, CLOUDFLARE_DNS_API_TOKEN and CLOUDFLARE_ZONE_ID."
        )

    added = refill_runner(1)
    if added == 0:
        raise ProvisionAssignError(
            "Provisioning added no slot. Either every attempt failed (check the "
            "provision_failed events and logs) or a slot is still PROVISIONING from an "
            "earlier run — re-run once it settles rather than forcing another."
        )

    # 3. Claim the slot we just made.
    try:
        result = _try_claim()
    except NoAvailableSlotError as exc:
        # Provisioned but unclaimable: do NOT silently retry-provision, that is how a
        # cost leak starts. Leave the slot for an operator to inspect or reap.
        raise ProvisionAssignError(
            f"Provisioned {added} slot(s) but none was claimable. A slot may still be "
            "PROVISIONING. It is left in place and IS billing — inspect the registry."
        ) from exc

    return _result(result, provisioned=added, reused=False, idle=_idle())


def _result(claim_result: Any, *, provisioned: int, reused: bool, idle: int) -> AssignResult:
    return AssignResult(
        workspace_url=claim_result.claim.workspace_url,
        admin_email=claim_result.admin_email,
        temp_password=claim_result.temp_password,
        organization_id=claim_result.claim.organization_id,
        slots_provisioned=provisioned,
        reused_existing=reused,
        idle_slots_remaining=idle,
    )


def preview(
    *, session_factory: Callable[[], Any], refill_runner: Callable[[int], int] | None
) -> str:
    """Describe what a real run would do, without creating or spending anything."""
    with session_factory() as session:
        registry = RegistryService(session)
        available = registry.count_slots((InstanceState.AVAILABLE,))
        pool = registry.count_slots(_POOL_STATES)
    configured = "configured" if refill_runner is not None else "NOT CONFIGURED"
    action = (
        "claim the existing AVAILABLE slot; provision nothing; spend nothing"
        if available > 0
        else "provision ONE new slot (a billable Render service + a Neon project), then claim it"
    )
    return (
        f"Provisioning: {configured}\n"
        f"Slots AVAILABLE now: {available}   (pool incl. in-flight: {pool})\n"
        f"Would: {action}"
    )


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m controlplane.provision_assign",
        description="Provision one instance and assign it to a customer, leaving the pool at 0.",
    )
    p.add_argument("--org", required=True, help="Organization / customer name")
    p.add_argument("--email", required=True, help="Admin email for the new instance")
    p.add_argument("--plan", default="starter", help="Plan id (default: starter)")
    p.add_argument(
        "--trial",
        action="store_true",
        help="Start the account in trial state with the trial credit grant",
    )
    p.add_argument(
        "--idempotency-key",
        default=None,
        help="Override the derived key. The default is stable per (email, plan), so a "
        "re-run replays instead of provisioning a second billable instance.",
    )
    p.add_argument("--dry-run", action="store_true", help="Show what would happen; spend nothing")
    p.add_argument(
        "--yes", action="store_true", help="Skip the confirmation prompt (for automation)"
    )
    return p


def main(argv: list[str] | None = None, *, confirm: Callable[[str], str] = input) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = _build_parser().parse_args(argv)

    import os

    from controlplane.bootstrap import compose

    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        print("DATABASE_URL is not set — point it at the control-plane registry.", file=sys.stderr)
        return 2

    composed = compose(database_url)
    key = args.idempotency_key or default_idempotency_key(args.email, args.plan)

    if args.dry_run:
        print(
            preview(session_factory=composed.session_factory, refill_runner=composed.refill_runner)
        )
        print(f"Idempotency key: {key}")
        return 0

    if not args.yes:
        # Real money: a Render service bills from creation. Make that explicit before
        # anyone types their way into a recurring charge.
        print(
            preview(session_factory=composed.session_factory, refill_runner=composed.refill_runner)
        )
        print(
            f"\nAssign to: {args.org} <{args.email}> on plan '{args.plan}'"
            f"{' (TRIAL)' if args.trial else ''}"
        )
        if confirm("Proceed? This may create a billable instance [y/N]: ").strip().lower() != "y":
            print("Aborted; nothing was created.")
            return 1

    try:
        result = provision_and_assign(
            session_factory=composed.session_factory,
            writer_for=composed.writer_for,
            refill_runner=composed.refill_runner,
            org_name=args.org,
            admin_email=args.email,
            plan_id=args.plan,
            idempotency_key=key,
            trial=args.trial,
        )
    except UnknownPlanError as exc:
        print(f"Unknown plan: {exc}", file=sys.stderr)
        return 2
    except ProvisionAssignError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1

    print("\n=== Instance assigned ===")
    print(f"Workspace URL : {result.workspace_url}")
    print(f"Admin email   : {result.admin_email}")
    if result.temp_password:
        # Printed once and never stored in the registry — the operator must deliver it
        # now. A replay deliberately returns None rather than reissuing.
        print(f"Temp password : {result.temp_password}   <-- send now; not recoverable later")
    else:
        print("Temp password : (already issued on the first claim — not reissued)")
    print(f"Organization  : {result.organization_id}")
    print(
        f"Slots created : {result.slots_provisioned}"
        f"{'  (reused an existing slot / cached claim)' if result.reused_existing else ''}"
    )

    if result.idle_slots_remaining:
        # The point of this script is to leave nothing idle. Say so loudly if it did.
        print(
            f"\nWARNING: {result.idle_slots_remaining} AVAILABLE slot(s) still exist and ARE "
            "billing. Deprovision them unless you are holding them deliberately."
        )
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entrypoint
    raise SystemExit(main())
