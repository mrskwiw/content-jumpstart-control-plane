"""Provider interfaces — the seam that makes the DB backend swappable (Q4).

Each external system the library talks to is behind a :class:`typing.Protocol`
so the orchestrator (S-01.1d) depends only on these shapes, never on Supabase /
Render / Cloudflare specifics. Concrete implementations arrive in S-01.1b/c
(``SupabaseProvider``, ``RenderHostProvider``, ``CloudflareDnsProvider``); a
``NeonProvider`` can be added later as a pure drop-in — the only new code needed
to change database backends, because the app itself needs nothing but a
``DATABASE_URL``.

All provider-specific details (Supabase pooler connection-string format, region
codes, project-ref shape) MUST stay inside the implementation of the relevant
provider. If any of it leaks into the orchestrator, the Q4 swap breaks.

These Protocols declare shape only — no behavior (S-01.1a).
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from provisioning.config import ServiceSpec
from provisioning.types import DbProject, DnsRecord, DomainStatus, HostService


@runtime_checkable
class DatabaseProvider(Protocol):
    """Creates, prepares, and destroys a fully-isolated per-tenant database."""

    def create_project(
        self, name: str, region: str, db_password: str, shard: str | None = None
    ) -> DbProject:
        """Create a new database project (optionally on a specific org shard)."""
        ...

    def wait_ready(self, ref: str, timeout: float) -> None:
        """Block until the project is healthy; raise ``ProvisioningTimeout`` past ``timeout``."""
        ...

    def apply_schema(self, ref: str, sql: str) -> None:
        """Apply the baseline schema SQL to a fresh project."""
        ...

    def connection_string(self, ref: str, db_password: str) -> str:
        """Return the app ``DATABASE_URL`` for this project (provider-specific format)."""
        ...

    def delete_project(self, ref: str) -> None:
        """Permanently delete the project (cancel/lifecycle + reaping failed slots)."""
        ...


@runtime_checkable
class StorageProvider(Protocol):
    """Per-instance private file storage (deliverables, media) in a shared project.

    Each instance gets its own bucket and its own scoped credential; it never
    receives a credential that reaches other instances' buckets.
    """

    def env_keys(self) -> frozenset[str]:
        """Every env key the provider owns on an instance (extra_env may not set them)."""
        ...

    def create_bucket(self, name: str) -> None:
        """Create a private bucket (idempotent: an existing one is fine)."""
        ...

    def delete_bucket(self, name: str) -> None:
        """Delete a bucket and its objects (idempotent: a missing one is fine)."""
        ...

    def create_instance_credentials(self, slot_id: str, bucket: str) -> dict[str, str]:
        """Create the instance's scoped credential; return its env vars (secret)."""
        ...

    def delete_instance_credentials(self, slot_id: str) -> None:
        """Revoke the instance's credential (idempotent: a missing one is fine)."""
        ...


@runtime_checkable
class DnsProvider(Protocol):
    """Manages the DNS records for a slot's subdomain under the wildcard zone."""

    def create_cname(self, subdomain_fqdn: str, target: str) -> DnsRecord:
        """Point ``subdomain_fqdn`` at the host service via a CNAME."""
        ...

    def delete_record(self, record_id: str) -> None:
        """Remove a DNS record (deprovision/reap)."""
        ...


@runtime_checkable
class HostProvider(Protocol):
    """Creates and manages the host web service that runs an instance."""

    def create_service(self, spec: ServiceSpec) -> HostService:
        """Create a Docker web service from a fully-resolved spec."""
        ...

    def set_env_var(self, service_id: str, key: str, value: str) -> None:
        """Set/replace a single env var without disturbing the others."""
        ...

    def add_custom_domain(self, service_id: str, fqdn: str) -> DomainStatus:
        """Attach a custom domain; this begins TLS certificate issuance."""
        ...

    def wait_healthy(self, service_id: str, health_path: str, timeout: float) -> None:
        """Block until the service is healthy; raise ``ProvisioningTimeout`` past ``timeout``."""
        ...

    def wait_cert(self, service_id: str, fqdn: str, timeout: float) -> None:
        """Block until the domain's TLS cert is issued; raise ``ProvisioningTimeout`` on timeout."""
        ...

    def trigger_deploy(self, service_id: str) -> None:
        """Trigger a fresh deploy (env-var changes do not auto-deploy)."""
        ...

    def delete_service(self, service_id: str) -> None:
        """Permanently delete the service (deprovision/reap)."""
        ...
