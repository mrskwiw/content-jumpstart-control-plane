"""Typed, source-agnostic configuration for the provisioning library.

The library never reads a file or an environment variable itself — the caller
constructs these objects and injects them. The interactive CLI wrapper
(``provision_customer.py``, S-01.1e) reads ``platform-config.json``; the control
plane reads its secrets manager. Either way the library sees only these typed
values (spec §3.3, §6).

Two lifetimes are deliberately separated:

* **Platform-lifetime / fixed** config (API keys, region defaults, the shared
  app keys baked into every instance's env) → :class:`PlatformConfig`.
* **Per-slot** config (the deterministic slot id + its subdomain + chosen DB
  shard) → :class:`SlotSpec`.

:class:`ServiceSpec` is the fully-resolved host-service creation request the
orchestrator hands to a :class:`~provisioning.interfaces.HostProvider`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class PlatformConfig:
    """Platform-level provisioning configuration, shared across all slots.

    Everything here is either an API credential or a value fixed for an
    instance's entire lifetime (so it is safe to bake into the host env at
    creation). Anything that can change *during* a tenant's life (plan tier,
    CORS origins, canonical domain) is NOT here — it lives in the instance's
    ``settings`` table and is written at runtime by the control plane (S-01.4).
    """

    # ── Host (Render) ────────────────────────────────────────────────────────
    render_api_key: str
    render_workspace_id: str
    render_repo: str
    render_branch: str = "main"
    render_plan: str = "starter"
    render_region: str = "oregon"
    render_dockerfile_path: str = "./Dockerfile"
    render_health_check_path: str = "/health"

    # ── Database provider (Supabase now; Neon later — Q4 swap) ───────────────
    db_access_token: str = ""
    # One or more provider-org ids; the control plane picks a shard with
    # headroom to sidestep per-org project-count ceilings (Q4).
    db_org_shards: tuple[str, ...] = ()
    db_region: str = "us-west-1"

    # ── DNS (Cloudflare) ─────────────────────────────────────────────────────
    dns_api_token: str = ""
    dns_zone_id: str = ""
    # The wildcard zone every slot subdomain lives under, e.g.
    # ``slot-<id>.app.content-jumpstart.com`` (Q2).
    subdomain_zone: str = "app.content-jumpstart.com"

    # ── Shared app keys injected into each instance's env (fixed lifetime) ────
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-5"
    stripe_secret_key: str = ""
    stripe_publishable_key: str = ""
    stripe_webhook_secret: str = ""
    # The control plane's public base URL, given to each instance as CONTROL_PLANE_URL
    # so it can start top-up / subscription checkouts there (BUGS #371).
    control_plane_url: str = ""

    # ── Outbound email for the instance ──────────────────────────────────────
    # NOT optional in practice: a provisioned instance runs with DEBUG_MODE=false
    # and REQUIRE_EMAIL_VERIFICATION defaults to True, so its startup check
    # (Decision #236) REFUSES TO BOOT without a transport. Provisioning without
    # these produces a service that can never start.
    resend_api_key: str = ""
    email_from: str = ""
    email_from_name: str = "Content Jumpstart"
    email_reply_to: str = ""

    # ── Shared file storage (optional) ───────────────────────────────────────
    # One platform-owned Supabase project; every instance gets its own private
    # bucket there for deliverables and media (instance BUGS #344), and its own
    # login confined to that bucket. The service key stays here; instances get
    # the public anon key plus their login. All empty ⇒ instances keep files on
    # local disk, which a redeploy wipes.
    storage_supabase_url: str = ""
    storage_service_key: str = ""
    storage_anon_key: str = ""

    # Contents of ``scripts/schema.sql`` applied to a fresh DB.
    schema_sql: str = ""

    # Any additional env vars (optional research keys, etc.) passed through to
    # the instance verbatim.
    extra_env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SlotSpec:
    """Identity of a single warm-pool slot to provision.

    ``slot_id`` is deterministic (e.g. ``"slot-<uuid>"``) so a retried provision
    reuses the same resource names and cannot silently duplicate a DB or host
    service (idempotency, D-P-4).
    """

    slot_id: str
    subdomain_fqdn: str
    db_shard: str | None = None


@dataclass(frozen=True)
class ServiceSpec:
    """Fully-resolved request to create one host (Render) web service.

    Built by the orchestrator from :class:`PlatformConfig` + :class:`SlotSpec`;
    a :class:`~provisioning.interfaces.HostProvider` turns it into a real
    service. ``env_vars`` are the *generic pool* env — no customer identity is
    present until claim (spec §6.1 step 2).
    """

    name: str
    repo: str
    branch: str
    plan: str
    region: str
    dockerfile_path: str
    health_check_path: str
    env_vars: Mapping[str, str] = field(default_factory=dict)
