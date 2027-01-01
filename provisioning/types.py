"""Typed result objects returned by provisioning providers and orchestrators.

These are plain data carriers — **no behavior**. Providers (S-01.1b/c) return the
small handles (:class:`DbProject`, :class:`HostService`, :class:`DnsRecord`,
:class:`DomainStatus`); the orchestrator (S-01.1d) fills in an
:class:`InstanceRecord` step by step and the control plane persists it to its
registry.

See ``docs/spec-s01-1-provisioning-lib.md`` §3.3.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum


def _utcnow() -> datetime:
    """UTC now — factored out so tests can monkeypatch a deterministic clock."""
    return datetime.now(UTC)


class CertStatus(str, Enum):
    """TLS certificate state for a slot's subdomain / custom domain."""

    PENDING = "pending"
    VERIFYING = "verifying"
    ISSUED = "issued"
    FAILED = "failed"


@dataclass(frozen=True)
class DbProject:
    """A provisioned database project — a provider-agnostic handle.

    ``ref`` is the provider's project identifier (Supabase project-ref today,
    a Neon project id later). Nothing provider-specific beyond this opaque
    string leaves the provider implementation.
    """

    ref: str
    region: str
    status: str
    shard: str | None = None


@dataclass(frozen=True)
class HostService:
    """A created host web service (Render today)."""

    service_id: str
    url: str
    dashboard_url: str | None = None


@dataclass(frozen=True)
class DnsRecord:
    """A DNS record created for a slot's subdomain (Cloudflare today)."""

    record_id: str
    fqdn: str
    target: str


@dataclass(frozen=True)
class DomainStatus:
    """Result of attaching a custom domain to a host service."""

    fqdn: str
    cert_status: CertStatus


@dataclass
class InstanceRecord:
    """Everything the control-plane registry needs about one provisioned slot.

    This object is built up **incrementally** as provisioning steps complete;
    a value that is still ``None`` means that step has not run yet. On a mid-way
    failure the orchestrator raises :class:`~provisioning.errors.ProvisioningError`
    carrying the partially-filled record so the caller can *reap* the resources
    that were already created (see spec §3.4).

    .. warning::
        ``db_connection_string`` is a **secret** (a ``postgres``-role DSN with
        full access to a customer's data). The caller stores it in a secrets
        manager and keeps only a ``secret_ref`` in the registry row. It must
        **never** be logged — the logging layer (S-01.1b) redacts it.
    """

    slot_id: str
    db_provider: str

    # Filled as steps complete. ``None`` ⇒ step not yet done (reapable partial).
    db_ref: str | None = None
    db_region: str | None = None
    db_shard: str | None = None
    db_connection_string: str | None = None  # SECRET — never log
    render_service_id: str | None = None
    render_service_url: str | None = None
    subdomain_fqdn: str | None = None
    dns_record_id: str | None = None
    # Storage this slot owns (or may own, after a lost create response); cleared
    # only by a successful deletion. Persisted in the registry for retries.
    storage_bucket: str | None = None
    storage_login_created: bool = False
    cert_status: CertStatus = CertStatus.PENDING
    created_at: datetime = field(default_factory=_utcnow)

    def is_complete(self) -> bool:
        """True when every step needed for a claimable ``available`` slot is done.

        A slot is only ready to serve a customer once its DB exists (with a
        connection string), its host service and subdomain exist, and the TLS
        certificate has been **issued** (so the wildcard subdomain is live at
        claim time — the property that makes signup instant, Q2).
        """
        required = (
            self.db_ref,
            self.db_connection_string,
            self.render_service_id,
            self.render_service_url,
            self.subdomain_fqdn,
        )
        return all(value is not None for value in required) and (
            self.cert_status is CertStatus.ISSUED
        )
