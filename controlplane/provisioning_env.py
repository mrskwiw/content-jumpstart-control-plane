"""Compose the warm-pool refill worker from deploy env (CP-c wiring).

The one place that turns environment configuration into a ready-to-run refill
callable: it builds a :class:`~provisioning.config.PlatformConfig`, the three live
cloud providers (Neon / Render / Cloudflare), and a :class:`ShardPicker`,
then hands them to :func:`~controlplane.refill.refill_pool`.

Everything downstream stays on the injected boundaries, so this is the only
module that reads provisioning env vars. If the essential cloud credentials are
absent, :func:`refill_runner_from_env` returns ``None`` — the ``/admin/refill``
endpoint then 503s (provisioning simply isn't configured on this deploy), exactly
like the billing/checkout capabilities.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from typing import Any

from controlplane.refill import refill_pool
from controlplane.registry import RegistryService
from controlplane.secrets import SecretStore
from controlplane.sharding import ShardPicker
from provisioning.cloudflare import CloudflareDnsProvider
from provisioning.config import PlatformConfig
from provisioning.interfaces import DatabaseProvider, DnsProvider, HostProvider, StorageProvider
from provisioning.neon import NeonProvider
from provisioning.render import RenderHostProvider
from provisioning.storage import SupabaseStorageProvider

logger = logging.getLogger(__name__)

# Default per-org project ceiling used for headroom checks. Override with
# DB_ORG_CAPACITY (SUPABASE_ORG_CAPACITY still honoured); the real ceiling depends
# on the provider org's plan.
_DEFAULT_ORG_CAPACITY = 50

# Neon region for new tenant databases. NOT interchangeable with Supabase region
# codes: Neon wants "aws-us-west-2", Supabase wanted "us-west-1".
_DEFAULT_DB_REGION = "aws-us-west-2"


def _org_shards() -> tuple[str, ...]:
    """Provider org ids to spread tenant databases across.

    Reads NEON_DB_ORG_SHARDS, falling back to the historical
    SUPABASE_DB_ORG_SHARDS so an instance mid-migration keeps working.
    """
    raw = os.getenv("NEON_DB_ORG_SHARDS") or os.getenv("SUPABASE_DB_ORG_SHARDS") or ""
    return tuple(s.strip() for s in raw.split(",") if s.strip())


# Schema vendored into the image (see provisioning/instance_schema.sql and
# scripts/sync_instance_schema.sh). Resolved relative to this package so it works
# in the container and from a checkout alike.
_BUNDLED_SCHEMA = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "provisioning",
    "instance_schema.sql",
)


def _schema_sql() -> str:
    """The tenant-instance schema applied to each fresh DB.

    Resolution order: inline env → explicit file path → the schema vendored into
    the image. The bundled fallback is what makes provisioning work out of the box:
    the real source lives in the *instance app* repo, which this build can't reach,
    and an empty schema produces a tenant DB with no tables.
    """
    inline = os.getenv("INSTANCE_SCHEMA_SQL")
    if inline:
        return inline
    for path in (os.getenv("INSTANCE_SCHEMA_SQL_PATH"), _BUNDLED_SCHEMA):
        if path and os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                return fh.read()
    return ""


def platform_config_from_env() -> PlatformConfig | None:
    """Build a :class:`PlatformConfig` from env, or ``None`` if provisioning creds are absent.

    Requires the minimum set to provision a slot end to end: a Render host key +
    workspace + repo, a Neon API key + at least one org shard, and a
    Cloudflare DNS token + zone. Any missing ⇒ provisioning is not configured here.
    """
    render_key = os.getenv("RENDER_API_KEY")
    render_workspace = os.getenv("RENDER_WORKSPACE_ID")
    render_repo = os.getenv("RENDER_REPO")
    # Tenant databases are Neon now (see provisioning/neon.py for why).
    db_token = os.getenv("NEON_API_KEY")
    shards = _org_shards()
    dns_token = os.getenv("CLOUDFLARE_DNS_API_TOKEN")
    dns_zone = os.getenv("CLOUDFLARE_ZONE_ID")
    # Email is REQUIRED, not optional: a provisioned instance runs DEBUG_MODE=false
    # with REQUIRE_EMAIL_VERIFICATION defaulting True, so its startup check refuses
    # to boot without a transport (Decision #236). Provisioning without these would
    # reliably create a service that can never start — better to report "not
    # configured" up front than to bill for a dead instance.
    resend_key = os.getenv("RESEND_API_KEY")
    email_from = os.getenv("EMAIL_FROM")

    if not (
        render_key
        and render_workspace
        and render_repo
        and db_token
        and shards
        and dns_token
        and dns_zone
        and resend_key
        and email_from
    ):
        return None

    return PlatformConfig(
        render_api_key=render_key,
        render_workspace_id=render_workspace,
        render_repo=render_repo,
        render_branch=os.getenv("RENDER_BRANCH", "main"),
        render_plan=os.getenv("RENDER_PLAN", "starter"),
        render_region=os.getenv("RENDER_REGION", "oregon"),
        db_access_token=db_token,
        db_org_shards=shards,
        db_region=os.getenv("DB_REGION", _DEFAULT_DB_REGION),
        dns_api_token=dns_token,
        dns_zone_id=dns_zone,
        subdomain_zone=os.getenv("SUBDOMAIN_ZONE", "app.content-jumpstart.com"),
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", ""),
        anthropic_model=os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5"),
        stripe_secret_key=os.getenv("STRIPE_SECRET_KEY", ""),
        stripe_publishable_key=os.getenv("STRIPE_PUBLISHABLE_KEY", ""),
        stripe_webhook_secret=os.getenv("STRIPE_WEBHOOK_SECRET", ""),
        # Where instances reach this control plane. Render sets RENDER_EXTERNAL_URL on
        # every web service; CONTROL_PLANE_PUBLIC_URL overrides it (e.g. a custom domain).
        control_plane_url=(
            os.getenv("CONTROL_PLANE_PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or ""
        )
        .strip()
        .rstrip("/"),
        resend_api_key=resend_key,
        email_from=email_from,
        email_from_name=os.getenv("EMAIL_FROM_NAME", "Content Jumpstart"),
        email_reply_to=os.getenv("EMAIL_REPLY_TO", ""),
        # Shared file storage: each instance gets its own private bucket there.
        storage_supabase_url=os.getenv("STORAGE_SUPABASE_URL", "").strip(),
        storage_service_key=os.getenv("STORAGE_SUPABASE_SERVICE_KEY", "").strip(),
        storage_anon_key=os.getenv("STORAGE_SUPABASE_ANON_KEY", "").strip(),
        schema_sql=_schema_sql(),
    )


def build_providers(cfg: PlatformConfig) -> tuple[DatabaseProvider, HostProvider, DnsProvider]:
    """Construct the three live cloud providers from a resolved config."""
    db = NeonProvider(cfg.db_access_token)
    host = RenderHostProvider(cfg.render_api_key, cfg.render_workspace_id)
    dns = CloudflareDnsProvider(cfg.dns_api_token, cfg.dns_zone_id)
    return db, host, dns


def build_storage(cfg: PlatformConfig) -> StorageProvider | None:
    """The shared file-storage provider, or ``None`` when it isn't configured.

    Unconfigured is allowed (instances then keep files on local disk, which a
    redeploy wipes), but it is logged so the gap stays visible. Some but not all
    of the three settings, or an instance-facing key that is not public, raises
    ``ValueError``.
    """
    values = (cfg.storage_supabase_url, cfg.storage_service_key, cfg.storage_anon_key)
    if all(values):
        return SupabaseStorageProvider(*values)
    if any(values):
        # Half a rollout: refusing beats silently provisioning slots whose files a
        # redeploy wipes (fixing the env later only helps slots made after it).
        raise ValueError(
            "STORAGE_SUPABASE_URL, STORAGE_SUPABASE_SERVICE_KEY and "
            "STORAGE_SUPABASE_ANON_KEY must be set together"
        )
    logger.warning(
        "STORAGE_SUPABASE_* not set: new instances "
        "keep deliverable files on local disk only, which a redeploy wipes"
    )
    return None


def refill_runner_from_env(
    session_factory: Callable[[], Any],
    secret_store: SecretStore,
) -> Callable[[int], int] | None:
    """Return a ``run(target) -> added`` refill callable, or ``None`` if unconfigured.

    The returned callable opens its own session per invocation, builds a shard picker
    bound to that session's live shard counts, and runs one refill pass — persisting
    each provisioned DSN into ``secret_store`` so claimed slots are usable.
    """
    cfg = platform_config_from_env()
    if cfg is None:
        return None
    db, host, dns = build_providers(cfg)
    try:
        storage = build_storage(cfg)
    except ValueError as exc:
        # Refill only: checkout, claims and billing webhooks must stay up. With no
        # runner the refill endpoint answers 503 and no slot is provisioned, so a
        # half-configured rollout can't produce slots with ephemeral files either.
        logger.error("refill disabled: storage configuration error: %s", exc)
        return None
    raw_capacity = (
        os.getenv("DB_ORG_CAPACITY")
        or os.getenv("SUPABASE_ORG_CAPACITY")
        or str(_DEFAULT_ORG_CAPACITY)
    )
    capacity = int(raw_capacity)

    def run(target: int) -> int:
        with session_factory() as session:
            registry = RegistryService(session)
            picker = ShardPicker(
                cfg.db_org_shards, capacity=capacity, count_for=registry.count_slots_for_shard
            )
            return refill_pool(
                target=target,
                registry=registry,
                cfg=cfg,
                db=db,
                host=host,
                dns=dns,
                shard_picker=picker.pick,
                secret_store=secret_store,
                storage=storage,
            )

    return run
