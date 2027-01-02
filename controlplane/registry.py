"""Registry service — the control plane's source of truth over the slot lifecycle.

Wraps a SQLAlchemy session with the create → available → claim → deprovision
transitions (spec-control-plane.md §5), validating every state change so an
invalid transition is a loud error, never silent corruption. Persistence of a
provisioned slot's cloud identifiers comes from a provisioning
:class:`~provisioning.types.InstanceRecord` (S-01.1).
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from controlplane.models import (
    Domain,
    IdempotencyKey,
    Instance,
    InstanceState,
    Organization,
    OrgStatus,
    Plan,
    ProvisioningEvent,
)
from provisioning.types import InstanceRecord

# Allowed forward transitions. Anything not listed raises RegistryError.
_VALID_TRANSITIONS: dict[InstanceState, frozenset[InstanceState]] = {
    InstanceState.PROVISIONING: frozenset({InstanceState.AVAILABLE, InstanceState.FAILED}),
    InstanceState.AVAILABLE: frozenset(
        {InstanceState.CLAIMING, InstanceState.DEPROVISIONING, InstanceState.FAILED}
    ),
    InstanceState.CLAIMING: frozenset(
        {InstanceState.ASSIGNED, InstanceState.AVAILABLE, InstanceState.FAILED}
    ),
    InstanceState.ASSIGNED: frozenset({InstanceState.DEPROVISIONING}),
    InstanceState.DEPROVISIONING: frozenset({InstanceState.DEPROVISIONED, InstanceState.FAILED}),
    InstanceState.FAILED: frozenset({InstanceState.DEPROVISIONING, InstanceState.DEPROVISIONED}),
    InstanceState.DEPROVISIONED: frozenset(),
}


def _token_hash(token: str) -> str:
    """SHA-256 hex of a control-plane bearer token (indexed lookup key)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class RegistryError(Exception):
    """Invalid registry operation (bad state transition, missing row)."""


class RegistryService:
    def __init__(self, session: Session) -> None:
        self.session = session

    # ── reads ────────────────────────────────────────────────────────────────
    def get_instance(self, instance_id: str) -> Instance:
        inst = self.session.get(Instance, instance_id)
        if inst is None:
            raise RegistryError(f"instance not found: {instance_id}")
        return inst

    def next_available(self) -> Instance | None:
        # NOTE: prod claim will add row locking (FOR UPDATE SKIP LOCKED) so two
        # concurrent claims can't grab the same slot; added with the claim path
        # (CP-e). Registry stays SQLite-testable here.
        stmt = (
            select(Instance)
            .where(Instance.state == InstanceState.AVAILABLE.value)
            .order_by(Instance.created_at)
            .limit(1)
        )
        return self.session.scalars(stmt).first()

    def list_instances(self, states: Sequence[InstanceState]) -> list[Instance]:
        """All instances currently in any of ``states`` (oldest first)."""
        values = [s.value for s in states]
        stmt = select(Instance).where(Instance.state.in_(values)).order_by(Instance.created_at)
        return list(self.session.scalars(stmt).all())

    def set_schema_version(self, instance_id: str, version: str) -> Instance:
        """Record an instance's applied schema version (fleet migration tracking)."""
        inst = self.get_instance(instance_id)
        inst.schema_version = version
        self.session.commit()
        return inst

    def count_slots(self, states: Sequence[InstanceState]) -> int:
        """Count instances currently in any of ``states`` (for pool sizing)."""
        values = [s.value for s in states]
        stmt = select(func.count()).select_from(Instance).where(Instance.state.in_(values))
        return int(self.session.scalar(stmt) or 0)

    def count_slots_for_shard(self, shard: str) -> int:
        """Count live (non-deprovisioned) instances on a DB org shard (Q4 headroom).

        Feeds the refill worker's :class:`~controlplane.sharding.ShardPicker` so it
        skips a Supabase org that has hit its project-count ceiling. Deprovisioned
        slots have released their DB project, so they don't count against capacity.
        """
        stmt = (
            select(func.count())
            .select_from(Instance)
            .where(
                Instance.db_org_shard == shard,
                Instance.state != InstanceState.DEPROVISIONED.value,
            )
        )
        return int(self.session.scalar(stmt) or 0)

    # ── slot lifecycle ───────────────────────────────────────────────────────
    def create_pool_instance(
        self,
        *,
        db_provider: str,
        db_org_shard: str | None,
        subdomain_fqdn: str,
        slot_id: str | None = None,
    ) -> Instance:
        # A caller-supplied slot_id lets cloud resource names match the registry
        # row id (deterministic, so a retry can't duplicate — D-P-4).
        inst = Instance(
            db_provider=db_provider,
            db_org_shard=db_org_shard,
            subdomain_fqdn=subdomain_fqdn,
        )
        if slot_id is not None:
            inst.id = slot_id
        self.session.add(inst)
        self.session.commit()
        return inst

    def record_provisioned(
        self, instance_id: str, record: InstanceRecord, *, secret_ref: str
    ) -> Instance:
        """Persist a completed provision's cloud identifiers, then mark AVAILABLE."""
        inst = self.get_instance(instance_id)
        # The provisioning result is authoritative about which backend actually served
        # the slot, so a row created under a stale assumption self-corrects here.
        if record.db_provider:
            inst.db_provider = record.db_provider
        inst.db_project_ref = record.db_ref
        inst.db_region = record.db_region
        inst.db_org_shard = record.db_shard
        inst.render_service_id = record.render_service_id
        inst.render_service_url = record.render_service_url
        inst.dns_record_id = record.dns_record_id
        inst.storage_bucket = record.storage_bucket
        inst.storage_login_created = record.storage_login_created
        inst.subdomain_fqdn = record.subdomain_fqdn
        inst.secret_ref = secret_ref  # DSN lives in the secrets manager, not here
        self._transition(inst, InstanceState.AVAILABLE)
        self.session.commit()
        return inst

    def record_storage_ownership(self, instance_id: str, record: InstanceRecord) -> Instance:
        """Persist the shared-storage resources ``record`` says the slot still owns."""
        inst = self.get_instance(instance_id)
        inst.storage_bucket = record.storage_bucket
        inst.storage_login_created = record.storage_login_created
        self.session.commit()
        return inst

    def mark_failed(
        self, instance_id: str, reason: str, *, storage_record: InstanceRecord | None = None
    ) -> Instance:
        """Mark a slot FAILED; with ``storage_record``, save its remaining storage
        claims in the same commit, so the two can't be split by a failed write."""
        inst = self.get_instance(instance_id)
        if storage_record is not None:
            inst.storage_bucket = storage_record.storage_bucket
            inst.storage_login_created = storage_record.storage_login_created
        inst.error_message = reason
        self._transition(inst, InstanceState.FAILED)
        self.session.commit()
        return inst

    def claim(self, instance_id: str, organization_id: str) -> Instance:
        """Bind an AVAILABLE slot to an org: AVAILABLE → CLAIMING → ASSIGNED."""
        inst = self.get_instance(instance_id)
        self._transition(inst, InstanceState.CLAIMING)
        inst.organization_id = organization_id
        inst.claimed_at = datetime.now(UTC)
        self._transition(inst, InstanceState.ASSIGNED)
        self.session.commit()
        return inst

    def begin_deprovision(self, instance_id: str) -> Instance:
        inst = self.get_instance(instance_id)
        self._transition(inst, InstanceState.DEPROVISIONING)
        self.session.commit()
        return inst

    def mark_deprovisioned(self, instance_id: str) -> Instance:
        inst = self.get_instance(instance_id)
        self._transition(inst, InstanceState.DEPROVISIONED)
        inst.deprovisioned_at = datetime.now(UTC)
        self.session.commit()
        return inst

    # ── organizations ────────────────────────────────────────────────────────
    def create_organization(
        self,
        *,
        name: str,
        billing_email: str,
        plan_id: str | None = None,
        stripe_customer_id: str | None = None,
        stripe_subscription_id: str | None = None,
    ) -> Organization:
        org = Organization(
            name=name,
            billing_email=billing_email,
            status=OrgStatus.ACTIVE.value if plan_id else OrgStatus.PENDING.value,
            plan_id=plan_id,
            stripe_customer_id=stripe_customer_id,
            stripe_subscription_id=stripe_subscription_id,
        )
        self.session.add(org)
        self.session.commit()
        return org

    # ── billing lookups + mutations (BILLING-01) ──────────────────────────────
    def get_organization_by_stripe_customer(self, customer_id: str) -> Organization | None:
        """Resolve the org a Stripe webhook's ``customer`` id belongs to."""
        return (
            self.session.query(Organization)
            .filter(Organization.stripe_customer_id == customer_id)
            .one_or_none()
        )

    def get_plan_by_stripe_price(self, price_id: str) -> Plan | None:
        """Resolve the plan a Stripe subscription's (monthly) price id maps to."""
        return self.session.query(Plan).filter(Plan.stripe_price_id_month == price_id).first()

    def list_organization_instances(self, organization_id: str) -> list[Instance]:
        """The instance(s) owned by an org (one, in the no-multitenancy model)."""
        return (
            self.session.query(Instance).filter(Instance.organization_id == organization_id).all()
        )

    def set_organization_stripe_customer(self, organization_id: str, customer_id: str) -> None:
        """Link an org to its Stripe customer (webhooks find the org by this id)."""
        org = self.session.get(Organization, organization_id)
        if org is None:
            raise RegistryError(f"unknown organization: {organization_id}")
        org.stripe_customer_id = customer_id
        self.session.commit()

    def link_stripe_customer_if_unset(self, organization_id: str, customer_id: str) -> bool:
        """Atomically set an org's Stripe customer only if it has none; True if set."""
        updated = (
            self.session.query(Organization)
            .filter(Organization.id == organization_id, Organization.stripe_customer_id.is_(None))
            .update({"stripe_customer_id": customer_id}, synchronize_session=False)
        )
        self.session.commit()
        return updated == 1

    def workspace_host(self, organization_id: str) -> str | None:
        """The hostname an org's workspace is served on, for Checkout return links.

        The instance's canonical custom domain if it has one, else its wildcard
        subdomain; None when the org has no instance with a hostname.
        """
        for inst in self.list_organization_instances(organization_id):
            if inst.deprovisioned_at is not None:
                continue
            canonical = (
                self.session.query(Domain)
                .filter(Domain.instance_id == inst.id, Domain.is_canonical.is_(True))
                .first()
            )
            if canonical is not None:
                return canonical.hostname
            if inst.subdomain_fqdn:
                return inst.subdomain_fqdn
        return None

    def lock_organization(self, organization_id: str) -> Organization:
        """Lock an org's row until this session next commits, and re-read it.

        Serializes billing updates for one org across workers. Postgres only: SQLite
        (tests) has no row locks and ignores ``FOR UPDATE``.
        """
        return self.session.execute(
            select(Organization)
            .where(Organization.id == organization_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()

    def set_organization_billing(
        self,
        organization_id: str,
        *,
        plan_id: str | None = None,
        stripe_subscription_id: str | None = None,
        status: OrgStatus | None = None,
    ) -> Organization:
        """Update an org's plan / subscription / billing status (only given fields)."""
        org = self.session.get(Organization, organization_id)
        if org is None:
            raise RegistryError(f"unknown organization: {organization_id}")
        if plan_id is not None:
            org.plan_id = plan_id
        if stripe_subscription_id is not None:
            org.stripe_subscription_id = stripe_subscription_id
        if status is not None:
            org.status = status.value
        self.session.commit()
        return org

    def record_allowance_granted(
        self, organization_id: str, plan_id: str, when: datetime
    ) -> Organization:
        """Remember which plan an allowance was last granted for, and when.

        Distinct from ``plan_id``, which the subscription webhook has already moved
        to the NEW tier by the time the invoice is handled. This is the only record
        of what the customer previously received, and it is what the re-subscribe
        rule compares against.
        """
        org = self.session.get(Organization, organization_id)
        if org is None:
            raise RegistryError(f"unknown organization: {organization_id}")
        org.last_allowance_plan_id = plan_id
        org.last_allowance_at = when
        self.session.commit()
        return org

    # ── control-plane access token (per-instance bearer) ───────────────────────
    def issue_control_plane_token(self, organization_id: str) -> str:
        """Generate a per-instance bearer token, store its SHA-256, return the RAW token.

        The raw token is shown once (surfaced to the instance to hold as
        ``CONTROL_PLANE_TOKEN``); only its hash is persisted.
        """
        org = self.session.get(Organization, organization_id)
        if org is None:
            raise RegistryError(f"unknown organization: {organization_id}")
        token = secrets.token_urlsafe(32)  # 256-bit
        org.control_plane_token_hash = _token_hash(token)
        self.session.commit()
        return token

    def get_organization_by_control_plane_token(self, token: str) -> Organization | None:
        """Resolve the org a bearer token belongs to (indexed SHA-256 lookup)."""
        if not token:
            return None
        return (
            self.session.query(Organization)
            .filter(Organization.control_plane_token_hash == _token_hash(token))
            .one_or_none()
        )

    # ── audit ────────────────────────────────────────────────────────────────
    def record_event(
        self,
        event_type: str,
        *,
        instance_id: str | None = None,
        organization_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> ProvisioningEvent:
        event = ProvisioningEvent(
            event_type=event_type,
            instance_id=instance_id,
            organization_id=organization_id,
            detail=detail,
        )
        self.session.add(event)
        self.session.commit()
        return event

    # ── domains ───────────────────────────────────────────────────────────────
    def create_domain(
        self, instance_id: str, hostname: str, kind: str, cert_status: str = "pending"
    ) -> Domain:
        domain = Domain(
            instance_id=instance_id, hostname=hostname, kind=kind, cert_status=cert_status
        )
        self.session.add(domain)
        self.session.commit()
        return domain

    def mark_domain_canonical(self, domain_id: str) -> Domain:
        """Flip a domain to canonical (cert issued), demoting any prior canonical."""
        domain = self.session.get(Domain, domain_id)
        if domain is None:
            raise RegistryError(f"domain not found: {domain_id}")
        prior = (
            self.session.query(Domain)
            .filter(Domain.instance_id == domain.instance_id, Domain.is_canonical.is_(True))
            .all()
        )
        for other in prior:
            other.is_canonical = False
        domain.is_canonical = True
        domain.cert_status = "issued"
        domain.verified_at = datetime.now(UTC)
        self.session.commit()
        return domain

    # ── idempotency ───────────────────────────────────────────────────────────
    def get_idempotency(self, key: str) -> dict[str, Any] | None:
        """Return the stored result for ``key``, or None if unseen."""
        row = self.session.get(IdempotencyKey, key)
        return row.result if row is not None else None

    def record_idempotency(self, key: str, result: dict[str, Any]) -> None:
        """Persist a completed operation's result under ``key`` (PK-unique)."""
        self.session.add(IdempotencyKey(key=key, result=result))
        self.session.commit()

    # ── internals ─────────────────────────────────────────────────────────────
    def _transition(self, inst: Instance, to_state: InstanceState) -> None:
        current = InstanceState(inst.state)
        if to_state not in _VALID_TRANSITIONS[current]:
            raise RegistryError(
                f"invalid transition {current.value} -> {to_state.value} " f"for instance {inst.id}"
            )
        inst.state = to_state.value
