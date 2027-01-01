"""Provisioning orchestrators — compose the providers into full flows.

``provision_blank_instance`` runs the warm-pool provision end to end (spec §6.1):
database → host service → subdomain + cert → health-gate, building an
:class:`InstanceRecord` step by step. On any failure it raises
:class:`ProvisioningError` carrying the **partial** record so the caller can reap
the resources already created. ``deprovision_instance`` is that reaper — used for
cancel/lifecycle and for cleaning up failed slots — and is best-effort: it
attempts every deletion even if one fails.

The orchestrator is deliberately **provider-agnostic**: it depends only on the
interfaces, so the Supabase→Neon swap (Q4) needs no change here.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable, Mapping

from cryptography.fernet import Fernet

from provisioning.config import PlatformConfig, ServiceSpec, SlotSpec
from provisioning.errors import ProvisioningError, ProvisioningStep, ResourceNotCreated
from provisioning.interfaces import DatabaseProvider, DnsProvider, HostProvider, StorageProvider
from provisioning.storage import bucket_for_slot
from provisioning.types import CertStatus, InstanceRecord

logger = logging.getLogger(__name__)

_DB_READY_TIMEOUT = 300.0
_CERT_TIMEOUT = 300.0
_HEALTH_TIMEOUT = 600.0
_SECRET_KEY_BYTES = 32
_DB_PASSWORD_BYTES = 24


def provider_slug(db: DatabaseProvider) -> str:
    """Short name for the database backend actually in use, e.g. ``neon``/``supabase``.

    Public because the registry must record the SAME slug it provisions with — a row
    that says "supabase" for a Neon-backed slot misdirects the reaper and makes a
    mixed fleet unreadable during a provider migration.
    """
    return type(db).__name__.removesuffix("Provider").lower() or "unknown"


def _hostname(url: str) -> str:
    """Strip scheme/trailing slash from a service URL to get a CNAME target."""
    return url.split("://", 1)[-1].strip("/")


def _pool_env(
    cfg: PlatformConfig,
    slot: SlotSpec,
    database_url: str,
    storage_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Generic warm-pool env — NO customer identity (admin is seeded at claim).

    ``PRIMARY_ADMIN_EMAIL`` / ``DEFAULT_USER_PASSWORD`` are intentionally absent:
    a blank slot has no owner until the control plane seeds one at claim (S-01.4).
    ``SECRET_KEY`` is generated here (per-slot, stable for its life) rather than
    via a host-specific "generate" flag, keeping the host provider generic.
    """
    env: dict[str, str] = {
        "DATABASE_URL": database_url,
        "SECRET_KEY": secrets.token_urlsafe(_SECRET_KEY_BYTES),
        # Per-slot and STABLE for the instance's life. settings_service refuses to
        # boot without it when DEBUG_MODE is false, and an ephemeral key would
        # orphan every stored API key and OAuth token on each restart — the tenant
        # would silently lose their platform connections on every deploy.
        "SETTINGS_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "CORS_ORIGINS": f"https://{slot.subdomain_fqdn}",
        # Base of every link the instance emails (verify, reset, notifications, team
        # invites). Unset, the backend falls back to the marketing site. Promotion to a
        # custom domain rewrites it (controlplane.domains.promote_custom_domain).
        "APP_BASE_URL": f"https://{slot.subdomain_fqdn}",
        # Without a transport the instance's verification gate refuses to boot
        # (Decision #236). See PlatformConfig — these are effectively required.
        "RESEND_API_KEY": cfg.resend_api_key,
        "EMAIL_FROM": cfg.email_from,
        "EMAIL_FROM_NAME": cfg.email_from_name,
        "EMAIL_REPLY_TO": cfg.email_reply_to,
        "ANTHROPIC_API_KEY": cfg.anthropic_api_key,
        "ANTHROPIC_MODEL": cfg.anthropic_model,
        # The owner accepts the platform Stripe keys on instances (hosts they control,
        # BUGS #369). The webhook secret is NOT passed: it signs only the control
        # plane's endpoint, and without one the instance's own checkout stays off, so
        # every payment goes through the control plane and its one webhook (#370/#371).
        "STRIPE_SECRET_KEY": cfg.stripe_secret_key,
        "STRIPE_PUBLISHABLE_KEY": cfg.stripe_publishable_key,
        "CONTROL_PLANE_URL": cfg.control_plane_url,
        "DEBUG_MODE": "false",
        "PARALLEL_GENERATION": "true",
        "MAX_CONCURRENT_API_CALLS": "5",
        "ENFORCE_RESOURCE_OWNERSHIP": "false",
    }
    env.update(cfg.extra_env)
    if storage_env:
        # The instance's own bucket and login (deliverables survive redeploys, #344).
        # Applied last; extra_env was already refused from touching these keys.
        env.update(storage_env)
    return env


def _service_spec(
    cfg: PlatformConfig,
    slot: SlotSpec,
    database_url: str,
    storage_env: Mapping[str, str] | None = None,
) -> ServiceSpec:
    return ServiceSpec(
        name=slot.slot_id,
        repo=cfg.render_repo,
        branch=cfg.render_branch,
        plan=cfg.render_plan,
        region=cfg.render_region,
        dockerfile_path=cfg.render_dockerfile_path,
        health_check_path=cfg.render_health_check_path,
        env_vars=_pool_env(cfg, slot, database_url, storage_env),
    )


def _refuse_storage_overrides(cfg: PlatformConfig, storage: StorageProvider) -> None:
    """Refuse a platform ``extra_env`` that would override an instance's storage keys.

    A platform-wide bucket override would point every slot at one bucket (one
    tenant's workspace wipe would then delete the others' files), and a platform
    ``SUPABASE_SERVICE_KEY`` would hand every instance the key to all buckets.
    """
    clash = sorted(set(cfg.extra_env) & storage.env_keys())
    if clash:
        raise ProvisioningError(
            ProvisioningStep.CREATE_BUCKET,
            f"extra_env may not set the per-instance storage keys: {', '.join(clash)}",
        )


def _checkpoint(checkpoint: Callable[[InstanceRecord], None] | None, rec: InstanceRecord) -> None:
    if checkpoint is not None:
        checkpoint(rec)


def provision_blank_instance(
    cfg: PlatformConfig,
    slot: SlotSpec,
    db: DatabaseProvider,
    host: HostProvider,
    dns: DnsProvider,
    *,
    storage: StorageProvider | None = None,
    checkpoint: Callable[[InstanceRecord], None] | None = None,
) -> InstanceRecord:
    """Provision one blank, claimable warm-pool slot (or raise with a partial).

    ``checkpoint(rec)`` is called each time the record's storage claims change,
    before the create call that may make the resource, so a caller can persist
    them and a crash mid-provision cannot strand a bucket or login unrecorded.

    With ``storage``, the slot also gets its own private bucket, created before the
    host service so the instance's first export already has somewhere to go.
    """
    if storage is not None:
        _refuse_storage_overrides(cfg, storage)  # before creating anything
    rec = InstanceRecord(slot_id=slot.slot_id, db_provider=provider_slug(db))
    db_password = secrets.token_urlsafe(_DB_PASSWORD_BYTES)
    step = ProvisioningStep.CREATE_DB
    try:
        # 1. Database
        project = db.create_project(slot.slot_id, cfg.db_region, db_password, shard=slot.db_shard)
        rec.db_ref = project.ref
        rec.db_region = project.region
        rec.db_shard = project.shard

        step = ProvisioningStep.WAIT_DB
        db.wait_ready(project.ref, _DB_READY_TIMEOUT)

        step = ProvisioningStep.APPLY_SCHEMA
        if not cfg.schema_sql.strip():
            # An empty schema would otherwise surface as psycopg2's "can't execute
            # an empty query", which says nothing about the actual cause. Worse, a
            # tenant DB with no tables produces an instance that crashes on its
            # first query — the same failure mode as Bug #239.
            raise ProvisioningError(
                ProvisioningStep.APPLY_SCHEMA,
                "no instance schema configured: set INSTANCE_SCHEMA_SQL or "
                "INSTANCE_SCHEMA_SQL_PATH, or ship provisioning/instance_schema.sql "
                "in the image",
            )
        db.apply_schema(project.ref, cfg.schema_sql)

        step = ProvisioningStep.CONNECTION_STRING
        rec.db_connection_string = db.connection_string(project.ref, db_password)

        # 1b. File storage: the instance's own private bucket and scoped login
        storage_env: dict[str, str] | None = None
        if storage is not None:
            # Each claim is recorded BEFORE its create: a lost response (timeout,
            # 5xx) may have created it, so it must be reaped. Only a definite
            # refusal drops the claim, leaving a pre-existing resource untouched.
            # Ownership proof: the names derive from the slot id, which is fresh
            # per attempt (uuid4, refill._new_slot_id), so no resource by these
            # names can predate the attempt; that is why a lost response may be
            # treated as "ours". Never reuse a slot id across attempts.
            step = ProvisioningStep.CREATE_BUCKET
            bucket = bucket_for_slot(slot.slot_id)
            rec.storage_bucket = bucket
            try:
                _checkpoint(checkpoint, rec)
            except Exception:
                rec.storage_bucket = None  # never created: nothing to reap
                raise
            try:
                storage.create_bucket(bucket)
            except ResourceNotCreated:
                rec.storage_bucket = None
                _checkpoint(checkpoint, rec)
                raise
            step = ProvisioningStep.CREATE_STORAGE_USER
            rec.storage_login_created = True
            try:
                _checkpoint(checkpoint, rec)
            except Exception:
                rec.storage_login_created = False  # never created: nothing to reap
                raise
            try:
                storage_env = storage.create_instance_credentials(slot.slot_id, bucket)
            except ResourceNotCreated:
                rec.storage_login_created = False
                _checkpoint(checkpoint, rec)
                raise

        # 2. Host service (generic pool env — no customer identity yet)
        step = ProvisioningStep.CREATE_SERVICE
        service = host.create_service(
            _service_spec(cfg, slot, rec.db_connection_string, storage_env)
        )
        rec.render_service_id = service.service_id
        rec.render_service_url = service.url

        # 3. Subdomain + cert (done at warm-up so claim is instant, Q2)
        step = ProvisioningStep.CREATE_DNS
        dns_record = dns.create_cname(slot.subdomain_fqdn, _hostname(service.url))
        rec.dns_record_id = dns_record.record_id
        rec.subdomain_fqdn = slot.subdomain_fqdn

        step = ProvisioningStep.ADD_DOMAIN
        domain = host.add_custom_domain(service.service_id, slot.subdomain_fqdn)
        rec.cert_status = domain.cert_status

        step = ProvisioningStep.WAIT_CERT
        host.wait_cert(service.service_id, slot.subdomain_fqdn, _CERT_TIMEOUT)
        rec.cert_status = CertStatus.ISSUED

        # 4. Health-gate
        step = ProvisioningStep.WAIT_HEALTHY
        host.wait_healthy(service.service_id, cfg.render_health_check_path, _HEALTH_TIMEOUT)
    except ProvisioningError as exc:
        exc.partial = rec
        logger.warning("provision failed slot=%s step=%s", slot.slot_id, exc.step.value)
        raise
    except Exception as exc:  # noqa: BLE001 — wrap any unexpected error with partial state
        raise ProvisioningError(
            step, f"unexpected error: {type(exc).__name__}", cause=exc, partial=rec
        ) from exc

    logger.info("provisioned blank slot=%s", slot.slot_id)
    return rec


def provision_or_reap(
    cfg: PlatformConfig,
    slot: SlotSpec,
    db: DatabaseProvider,
    host: HostProvider,
    dns: DnsProvider,
    *,
    storage: StorageProvider | None = None,
    checkpoint: Callable[[InstanceRecord], None] | None = None,
) -> InstanceRecord:
    """Provision a slot; on failure, reap the partial before re-raising (S-01.1f).

    The convenience the refill worker (CP-c) uses so a failed provision never
    strands half-created cloud resources (which would silently bleed cost).
    Reaping is best-effort: if it too fails, that is logged but the original
    provisioning error is what propagates (it is the actionable one).
    """
    try:
        return provision_blank_instance(
            cfg, slot, db, host, dns, storage=storage, checkpoint=checkpoint
        )
    except ProvisioningError as exc:
        if exc.partial is not None:
            try:
                deprovision_instance(exc.partial, db, host, dns, storage=storage)
                logger.info("reaped partial after failed provision slot=%s", slot.slot_id)
            except ProvisioningError:
                logger.error("reap after failed provision INCOMPLETE slot=%s", slot.slot_id)
        raise


def deprovision_instance(
    rec: InstanceRecord,
    db: DatabaseProvider,
    host: HostProvider,
    dns: DnsProvider,
    *,
    storage: StorageProvider | None = None,
) -> None:
    """Delete every resource in ``rec`` (best-effort; reverse of create order).

    With ``storage``, the bucket the record names (``rec.storage_bucket``) is
    emptied and deleted, then the login is revoked if the record says it was
    created (``rec.storage_login_created``). Each is touched only on that evidence
    of ownership: an attempt refused because the slot's bucket or login already
    existed must never reap the one it refused.

    Used for cancellation/lifecycle and for reaping a failed provision's partial
    record. Every deletion is attempted even if an earlier one fails, so as much
    is reclaimed as possible; a summary error is raised if any failed.
    """
    errors: list[ProvisioningError] = []

    if rec.dns_record_id:
        try:
            dns.delete_record(rec.dns_record_id)
        except ProvisioningError as exc:
            errors.append(exc)
    if rec.render_service_id:
        try:
            host.delete_service(rec.render_service_id)
        except ProvisioningError as exc:
            errors.append(exc)
    # The host service is gone by now, so nothing uploads during this. Files first,
    # then the login: Supabase can refuse to delete a user that still owns storage
    # objects. A failed bucket delete still revokes the login.
    # Each claim is cleared only once its deletion succeeded, so after a partial
    # failure ``rec`` says exactly what is still owned; callers persist that for
    # the retry.
    if storage is None and (rec.storage_bucket or rec.storage_login_created):
        # Owned storage with no provider to delete it: fail, so the slot stays
        # retryable instead of being marked deprovisioned with files still live.
        errors.append(
            ProvisioningError(
                ProvisioningStep.DELETE_BUCKET,
                "slot owns shared storage but no storage provider is configured",
            )
        )
    if storage is not None and rec.storage_bucket:
        try:
            storage.delete_bucket(rec.storage_bucket)
            rec.storage_bucket = None
        except ProvisioningError as exc:
            errors.append(exc)
    if storage is not None and rec.storage_login_created:
        try:
            storage.delete_instance_credentials(rec.slot_id)
            rec.storage_login_created = False
        except ProvisioningError as exc:
            errors.append(exc)
    if rec.db_ref:
        try:
            db.delete_project(rec.db_ref)
        except ProvisioningError as exc:
            errors.append(exc)

    if errors:
        raise ProvisioningError(
            ProvisioningStep.DELETE_SERVICE,
            f"deprovision incomplete for slot={rec.slot_id}: "
            f"{len(errors)} error(s): {[str(e) for e in errors]}",
        )
    logger.info("deprovisioned slot=%s", rec.slot_id)
