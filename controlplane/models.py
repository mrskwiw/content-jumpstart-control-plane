"""Control-plane registry ORM models (spec-control-plane.md §4).

The registry is the control plane's own database — the system of record for
organizations, plans, instances (warm-pool slots), domains, provisioning events,
and idempotency keys. It is NOT any customer instance's database.

Secrets (per-slot DB connection strings / tokens) are never stored here as
plaintext columns — an ``Instance`` holds only a ``secret_ref`` pointer into the
secrets manager.
"""

from __future__ import annotations

import enum
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Boolean, ForeignKey, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import JSON


def _uuid() -> str:
    return uuid.uuid4().hex


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class InstanceState(str, enum.Enum):
    """Warm-pool slot lifecycle (spec-control-plane.md §5)."""

    PROVISIONING = "provisioning"
    AVAILABLE = "available"
    CLAIMING = "claiming"
    ASSIGNED = "assigned"
    DEPROVISIONING = "deprovisioning"
    DEPROVISIONED = "deprovisioned"
    FAILED = "failed"


class OrgStatus(str, enum.Enum):
    """Billing/account status of a paying customer."""

    PENDING = "pending"
    ACTIVE = "active"
    PAST_DUE = "past_due"
    SUSPENDED = "suspended"
    CANCELED = "canceled"


class Plan(Base):
    """A subscription tier (BILLING-01). Credit volume is the differentiator."""

    __tablename__ = "plans"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # starter|freelancer|agency
    name: Mapped[str] = mapped_column(String(64))
    price_usd_month: Mapped[int]
    monthly_credit_allowance: Mapped[int]
    annual_price_usd: Mapped[int | None] = mapped_column(default=None)  # 10x monthly
    allows_credit_topup: Mapped[bool] = mapped_column(default=True)
    stripe_price_id_month: Mapped[str | None] = mapped_column(String(128), default=None)
    stripe_price_id_year: Mapped[str | None] = mapped_column(String(128), default=None)


class Organization(Base):
    """One paying customer / account."""

    __tablename__ = "organizations"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(255))
    billing_email: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(32), default=OrgStatus.PENDING.value)
    plan_id: Mapped[str | None] = mapped_column(ForeignKey("plans.id"), default=None)
    stripe_customer_id: Mapped[str | None] = mapped_column(String(128), default=None)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(128), default=None)
    # SHA-256 hex of the per-instance control-plane bearer token (the instance sends
    # the raw token; we look it up by hash — indexed, high-entropy token so a fast
    # hash is safe, unlike a low-entropy password which would need bcrypt).
    control_plane_token_hash: Mapped[str | None] = mapped_column(
        String(64), default=None, index=True
    )
    # The plan an allowance was LAST granted for, and when. Not the same as plan_id:
    # the subscription webhook updates plan_id the moment a new subscription exists,
    # so plan_id is already the new tier by the time the invoice arrives. These two
    # are the only record of what the customer previously received, which is what
    # the re-subscribe rule compares against (see billing._on_invoice_paid).
    last_allowance_plan_id: Mapped[str | None] = mapped_column(ForeignKey("plans.id"), default=None)
    last_allowance_at: Mapped[datetime | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=_utcnow, onupdate=_utcnow)


class Instance(Base):
    """One siloed tenant workspace (a warm-pool slot).

    ``organization_id`` is null while the slot is in the pool; it is set on claim.
    ``secret_ref`` points to the slot's DB connection string in the secrets
    manager — never the plaintext DSN.
    """

    __tablename__ = "instances"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    state: Mapped[str] = mapped_column(String(32), default=InstanceState.PROVISIONING.value)
    organization_id: Mapped[str | None] = mapped_column(
        ForeignKey("organizations.id"), default=None
    )
    db_provider: Mapped[str] = mapped_column(String(32), default="supabase")
    db_project_ref: Mapped[str | None] = mapped_column(String(128), default=None)
    db_region: Mapped[str | None] = mapped_column(String(64), default=None)
    db_org_shard: Mapped[str | None] = mapped_column(String(128), default=None)
    render_service_id: Mapped[str | None] = mapped_column(String(128), default=None)
    render_service_url: Mapped[str | None] = mapped_column(String(255), default=None)
    dns_record_id: Mapped[str | None] = mapped_column(String(128), default=None)
    # Shared-storage resources this slot owns (BUGS #344). Written as provisioning
    # proceeds and after each failed teardown, so a retry reaps exactly these and
    # never a bucket or login the slot didn't create. Null/false on rows from
    # before shared storage: those never reap storage.
    storage_bucket: Mapped[str | None] = mapped_column(String(128), default=None)
    storage_login_created: Mapped[bool] = mapped_column(Boolean, default=False)
    secret_ref: Mapped[str | None] = mapped_column(String(255), default=None)
    subdomain_fqdn: Mapped[str | None] = mapped_column(String(255), default=None)
    schema_version: Mapped[str | None] = mapped_column(String(64), default=None)
    error_message: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(default=_utcnow)
    claimed_at: Mapped[datetime | None] = mapped_column(default=None)
    deprovisioned_at: Mapped[datetime | None] = mapped_column(default=None)


class Domain(Base):
    """A hostname attached to an instance (wildcard subdomain or custom)."""

    __tablename__ = "domains"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    instance_id: Mapped[str] = mapped_column(ForeignKey("instances.id"))
    hostname: Mapped[str] = mapped_column(String(255))
    kind: Mapped[str] = mapped_column(
        String(32)
    )  # wildcard_subdomain|custom_system|custom_customer
    is_canonical: Mapped[bool] = mapped_column(default=False)
    cert_status: Mapped[str] = mapped_column(String(32), default="pending")
    created_at: Mapped[datetime] = mapped_column(default=_utcnow)
    verified_at: Mapped[datetime | None] = mapped_column(default=None)


class ProvisioningEvent(Base):
    """Append-only audit of every lifecycle action."""

    __tablename__ = "provisioning_events"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    instance_id: Mapped[str | None] = mapped_column(ForeignKey("instances.id"), default=None)
    organization_id: Mapped[str | None] = mapped_column(
        ForeignKey("organizations.id"), default=None
    )
    event_type: Mapped[str] = mapped_column(String(64))
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    created_at: Mapped[datetime] = mapped_column(default=_utcnow)


class IdempotencyKey(Base):
    """Dedup for claim/webhook processing (e.g. a Stripe session id)."""

    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    created_at: Mapped[datetime] = mapped_column(default=_utcnow)


class Secret(Base):
    """An encrypted-at-rest secret (an instance DSN), keyed by its ``secret_ref``.

    Ciphertext only — never the plaintext DSN (spec-control-plane.md §9). Encryption
    is Fernet with a master key held outside the DB (env / KMS).
    """

    __tablename__ = "secrets"

    ref: Mapped[str] = mapped_column(String(255), primary_key=True)
    ciphertext: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=_utcnow, onupdate=_utcnow)
