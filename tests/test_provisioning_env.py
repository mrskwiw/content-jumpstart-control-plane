"""CP-c wiring — build the refill runner (config + providers + shard picker) from env."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane import provisioning_env
from controlplane.db import create_all
from controlplane.models import InstanceState
from controlplane.provisioning_env import platform_config_from_env, refill_runner_from_env
from controlplane.registry import RegistryService
from controlplane.secrets import InMemorySecretStore
from provisioning.types import CertStatus, DbProject, DnsRecord, DomainStatus, HostService

_REQUIRED_ENV = {
    "RENDER_API_KEY": "rk",
    "RENDER_WORKSPACE_ID": "tea-1",
    "RENDER_REPO": "https://github.com/acme/app",
    "NEON_API_KEY": "neon_tok",
    "NEON_DB_ORG_SHARDS": "org1, org2",
    "CLOUDFLARE_DNS_API_TOKEN": "cf",
    "CLOUDFLARE_ZONE_ID": "zone1",
    # Email is required: without a transport the provisioned instance refuses to
    # boot (Decision #236), so a config lacking it must not look "configured".
    "RESEND_API_KEY": "re_x",
    "EMAIL_FROM": "noreply@example.com",
}


def _set_required(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in _REQUIRED_ENV.items():
        monkeypatch.setenv(k, v)


@pytest.fixture
def factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    create_all(engine)
    return sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)


# ── platform_config_from_env ────────────────────────────────────────────────────


def test_config_none_when_creds_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in _REQUIRED_ENV:
        monkeypatch.delenv(k, raising=False)
    assert platform_config_from_env() is None


def test_config_none_when_one_required_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_required(monkeypatch)
    monkeypatch.delenv("CLOUDFLARE_ZONE_ID", raising=False)
    assert platform_config_from_env() is None


def test_config_populated_and_parses_shards(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_required(monkeypatch)
    monkeypatch.setenv("SUBDOMAIN_ZONE", "app.cj.com")
    monkeypatch.setenv("DB_REGION", "aws-us-west-2")
    cfg = platform_config_from_env()
    assert cfg is not None
    assert cfg.render_api_key == "rk"
    assert cfg.db_access_token == "neon_tok"
    assert cfg.db_org_shards == ("org1", "org2")  # comma-split + trimmed
    assert cfg.subdomain_zone == "app.cj.com"


# ── refill_runner_from_env ──────────────────────────────────────────────────────


def test_runner_none_when_unconfigured(monkeypatch: pytest.MonkeyPatch, factory) -> None:
    for k in _REQUIRED_ENV:
        monkeypatch.delenv(k, raising=False)
    assert refill_runner_from_env(factory, InMemorySecretStore()) is None


class _Db:
    def create_project(self, name, region, db_password, shard=None):  # type: ignore[no-untyped-def]
        return DbProject(ref=f"ref-{name}", region=region, status="ACTIVE_HEALTHY", shard=shard)

    def wait_ready(self, ref, timeout):  # type: ignore[no-untyped-def]
        ...

    def apply_schema(self, ref, sql):  # type: ignore[no-untyped-def]
        ...

    def connection_string(self, ref, db_password):  # type: ignore[no-untyped-def]
        return f"postgresql://{ref}/postgres"

    def delete_project(self, ref):  # type: ignore[no-untyped-def]
        ...


class _Host:
    def create_service(self, spec):  # type: ignore[no-untyped-def]
        return HostService(service_id=f"srv-{spec.name}", url=f"https://{spec.name}.onrender.com")

    def set_env_var(self, *a):  # type: ignore[no-untyped-def]
        ...

    def add_custom_domain(self, service_id, fqdn):  # type: ignore[no-untyped-def]
        return DomainStatus(fqdn=fqdn, cert_status=CertStatus.VERIFYING)

    def wait_cert(self, *a):  # type: ignore[no-untyped-def]
        ...

    def wait_healthy(self, *a):  # type: ignore[no-untyped-def]
        ...

    def delete_service(self, service_id):  # type: ignore[no-untyped-def]
        ...


class _Dns:
    def create_cname(self, fqdn, target):  # type: ignore[no-untyped-def]
        return DnsRecord(record_id=f"dns-{fqdn}", fqdn=fqdn, target=target)

    def delete_record(self, record_id):  # type: ignore[no-untyped-def]
        ...


def test_runner_provisions_and_stores_dsns(monkeypatch: pytest.MonkeyPatch, factory) -> None:
    _set_required(monkeypatch)
    monkeypatch.setenv("SUBDOMAIN_ZONE", "app.cj.com")
    # Swap the live cloud providers for fakes; everything else is the real wiring.
    monkeypatch.setattr(provisioning_env, "build_providers", lambda cfg: (_Db(), _Host(), _Dns()))

    store = InMemorySecretStore()
    runner = refill_runner_from_env(factory, store)
    assert runner is not None

    added = runner(2)
    assert added == 2

    with factory() as s:
        reg = RegistryService(s)
        assert reg.count_slots([InstanceState.AVAILABLE]) == 2
        # Each available slot has its DSN persisted in the store under its ref.
        inst = reg.next_available()
        assert inst is not None and inst.secret_ref is not None
        assert store.get(inst.secret_ref).startswith("postgresql://ref-")


# ── registry shard headroom count (feeds ShardPicker) ───────────────────────────


def test_count_slots_for_shard(factory) -> None:
    with factory() as s:
        reg = RegistryService(s)
        reg.create_pool_instance(
            db_provider="supabase", db_org_shard="orgA", subdomain_fqdn="a.cj.com"
        )
        reg.create_pool_instance(
            db_provider="supabase", db_org_shard="orgA", subdomain_fqdn="b.cj.com"
        )
        reg.create_pool_instance(
            db_provider="supabase", db_org_shard="orgB", subdomain_fqdn="c.cj.com"
        )
        assert reg.count_slots_for_shard("orgA") == 2
        assert reg.count_slots_for_shard("orgB") == 1
        assert reg.count_slots_for_shard("orgC") == 0


def test_legacy_supabase_shard_env_still_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """An instance mid-migration keeps working on the old var name.

    The database provider moved Supabase→Neon; the shard list is the one setting whose
    old name may still be set in a deployed environment, so it is read as a fallback.
    """
    _set_required(monkeypatch)
    monkeypatch.delenv("NEON_DB_ORG_SHARDS", raising=False)
    monkeypatch.setenv("SUPABASE_DB_ORG_SHARDS", "legacy-org")
    cfg = platform_config_from_env()
    assert cfg is not None
    assert cfg.db_org_shards == ("legacy-org",)


# ── email + schema wiring (provisioned instances must actually boot) ────────────


@pytest.mark.parametrize("missing", ["RESEND_API_KEY", "EMAIL_FROM"])
def test_config_none_without_email_transport(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    # A provisioned instance runs DEBUG_MODE=false with verification enforced, so
    # no transport => it can never start. Report "not configured" instead of
    # billing for a dead service.
    _set_required(monkeypatch)
    monkeypatch.delenv(missing, raising=False)
    assert platform_config_from_env() is None


def test_email_values_reach_the_config(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_required(monkeypatch)
    monkeypatch.setenv("EMAIL_REPLY_TO", "hello@cj.com")
    monkeypatch.setenv("EMAIL_FROM_NAME", "CJ")
    cfg = platform_config_from_env()
    assert cfg is not None
    assert (cfg.resend_api_key, cfg.email_from) == ("re_x", "noreply@example.com")
    assert (cfg.email_reply_to, cfg.email_from_name) == ("hello@cj.com", "CJ")


def test_schema_falls_back_to_the_bundled_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    # The real schema lives in the instance-app repo, which this build cannot reach;
    # the vendored copy is what makes provisioning work with no extra config.
    _set_required(monkeypatch)
    monkeypatch.delenv("INSTANCE_SCHEMA_SQL", raising=False)
    monkeypatch.delenv("INSTANCE_SCHEMA_SQL_PATH", raising=False)
    cfg = platform_config_from_env()
    assert cfg is not None
    assert "CREATE TABLE" in cfg.schema_sql.upper()
    assert "must_change_password" in cfg.schema_sql  # the column behind Bug #239


def test_inline_schema_wins_over_the_bundled_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_required(monkeypatch)
    monkeypatch.setenv("INSTANCE_SCHEMA_SQL", "CREATE TABLE only_this (id int);")
    cfg = platform_config_from_env()
    assert cfg is not None
    assert cfg.schema_sql == "CREATE TABLE only_this (id int);"


def test_control_plane_url_prefers_the_explicit_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_required(monkeypatch)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://cp.onrender.com")
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://billing.example.com/")
    cfg = platform_config_from_env()
    assert cfg is not None and cfg.control_plane_url == "https://billing.example.com"


def test_control_plane_url_falls_back_to_renders_own_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_required(monkeypatch)
    monkeypatch.delenv("CONTROL_PLANE_PUBLIC_URL", raising=False)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://cp.onrender.com")
    cfg = platform_config_from_env()
    assert cfg is not None and cfg.control_plane_url == "https://cp.onrender.com"
