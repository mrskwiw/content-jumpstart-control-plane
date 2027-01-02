"""S-01.1d — orchestrator: provision_blank_instance + deprovision_instance.

Uses in-memory fake providers (satisfying the Protocols) that record calls and
can be told to fail at a chosen step — so the compose order, the built record,
partial-state-on-failure, and best-effort reaping are all asserted without HTTP.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from cryptography.fernet import Fernet

from provisioning import (
    CertStatus,
    DbProject,
    DnsRecord,
    DomainStatus,
    HostService,
    InstanceRecord,
    PlatformConfig,
    ProvisioningError,
    SlotSpec,
    deprovision_instance,
    provision_blank_instance,
    provision_or_reap,
)
from provisioning.errors import ProvisioningStep


class SupabaseProvider:  # name drives InstanceRecord.db_provider == "supabase"
    def __init__(self, fail_at: str | None = None) -> None:
        self.fail_at = fail_at
        self.calls: list[str] = []
        self.deleted: list[str] = []

    def _maybe_fail(self, step_name: str, prov_step: ProvisioningStep) -> None:
        self.calls.append(step_name)
        if self.fail_at == step_name:
            raise ProvisioningError(prov_step, f"forced fail at {step_name}")

    def create_project(self, name, region, db_password, shard=None):  # type: ignore[no-untyped-def]
        self._maybe_fail("create_project", ProvisioningStep.CREATE_DB)
        return DbProject(ref="ref123", region=region, status="ACTIVE_HEALTHY", shard=shard)

    def wait_ready(self, ref, timeout):  # type: ignore[no-untyped-def]
        self._maybe_fail("wait_ready", ProvisioningStep.WAIT_DB)

    def apply_schema(self, ref, sql):  # type: ignore[no-untyped-def]
        self._maybe_fail("apply_schema", ProvisioningStep.APPLY_SCHEMA)

    def connection_string(self, ref, db_password):  # type: ignore[no-untyped-def]
        return f"postgresql://postgres.{ref}:{db_password}@host:6543/postgres"

    def delete_project(self, ref):  # type: ignore[no-untyped-def]
        self.deleted.append(ref)


class RenderHostProvider:
    def __init__(self, fail_at: str | None = None) -> None:
        self.fail_at = fail_at
        self.calls: list[str] = []
        self.created_spec = None
        self.deleted: list[str] = []

    def _maybe_fail(self, step_name: str, prov_step: ProvisioningStep) -> None:
        self.calls.append(step_name)
        if self.fail_at == step_name:
            raise ProvisioningError(prov_step, f"forced fail at {step_name}")

    def create_service(self, spec):  # type: ignore[no-untyped-def]
        self._maybe_fail("create_service", ProvisioningStep.CREATE_SERVICE)
        self.created_spec = spec
        return HostService(service_id="srv_1", url="https://slot-a.onrender.com")

    def set_env_var(self, service_id, key, value):  # type: ignore[no-untyped-def]
        ...

    def add_custom_domain(self, service_id, fqdn):  # type: ignore[no-untyped-def]
        self._maybe_fail("add_custom_domain", ProvisioningStep.ADD_DOMAIN)
        return DomainStatus(fqdn=fqdn, cert_status=CertStatus.VERIFYING)

    def wait_cert(self, service_id, fqdn, timeout):  # type: ignore[no-untyped-def]
        self._maybe_fail("wait_cert", ProvisioningStep.WAIT_CERT)

    def wait_healthy(self, service_id, health_path, timeout):  # type: ignore[no-untyped-def]
        self._maybe_fail("wait_healthy", ProvisioningStep.WAIT_HEALTHY)

    def trigger_deploy(self, service_id):  # type: ignore[no-untyped-def]
        ...

    def delete_service(self, service_id):  # type: ignore[no-untyped-def]
        self.deleted.append(service_id)


class CloudflareDnsProvider:
    def __init__(self, fail_at: str | None = None) -> None:
        self.fail_at = fail_at
        self.calls: list[str] = []
        self.deleted: list[str] = []

    def create_cname(self, subdomain_fqdn, target):  # type: ignore[no-untyped-def]
        self.calls.append("create_cname")
        if self.fail_at == "create_cname":
            raise ProvisioningError(ProvisioningStep.CREATE_DNS, "forced")
        self.last_target = target
        return DnsRecord(record_id="dns_1", fqdn=subdomain_fqdn, target=target)

    def delete_record(self, record_id):  # type: ignore[no-untyped-def]
        self.deleted.append(record_id)


def _cfg() -> PlatformConfig:
    return PlatformConfig(
        render_api_key="k",
        render_workspace_id="w",
        render_repo="https://github.com/acme/app",
        anthropic_api_key="sk-ant",
        schema_sql="CREATE TABLE t();",
        db_region="us-west-1",
    )


def _slot() -> SlotSpec:
    return SlotSpec(
        slot_id="slot-a", subdomain_fqdn="slot-a.app.content-jumpstart.com", db_shard="org1"
    )


def test_provision_happy_path() -> None:
    db, host, dns = SupabaseProvider(), RenderHostProvider(), CloudflareDnsProvider()
    rec = provision_blank_instance(_cfg(), _slot(), db, host, dns)  # type: ignore[arg-type]

    assert isinstance(rec, InstanceRecord)
    assert rec.is_complete()
    assert rec.db_provider == "supabase"
    assert rec.db_ref == "ref123"
    assert rec.render_service_id == "srv_1"
    assert rec.subdomain_fqdn == "slot-a.app.content-jumpstart.com"
    assert rec.cert_status is CertStatus.ISSUED
    # compose order
    assert db.calls == ["create_project", "wait_ready", "apply_schema"]
    assert host.calls == ["create_service", "add_custom_domain", "wait_cert", "wait_healthy"]
    assert dns.calls == ["create_cname"]
    # CNAME target is the render host (scheme stripped)
    assert dns.last_target == "slot-a.onrender.com"
    # generic pool env: DATABASE_URL wired, CORS = subdomain, NO customer identity
    env = host.created_spec.env_vars
    assert env["DATABASE_URL"].startswith("postgresql://")
    assert env["CORS_ORIGINS"] == "https://slot-a.app.content-jumpstart.com"
    # email links (verify, reset, notifications, invites) point at the slot itself,
    # not the backend's marketing-site default
    assert env["APP_BASE_URL"] == "https://slot-a.app.content-jumpstart.com"
    assert "PRIMARY_ADMIN_EMAIL" not in env
    assert "DEFAULT_USER_PASSWORD" not in env
    assert env["SECRET_KEY"]  # generated


def test_provision_fails_at_create_service_keeps_db_in_partial() -> None:
    db, host, dns = (
        SupabaseProvider(),
        RenderHostProvider(fail_at="create_service"),
        CloudflareDnsProvider(),
    )
    with pytest.raises(ProvisioningError) as ei:
        provision_blank_instance(_cfg(), _slot(), db, host, dns)  # type: ignore[arg-type]
    partial = ei.value.partial
    assert partial is not None
    assert ei.value.step is ProvisioningStep.CREATE_SERVICE
    # DB + conn string were created (reapable); host/dns not yet
    assert partial.db_ref == "ref123"
    assert partial.db_connection_string is not None
    assert partial.render_service_id is None
    assert partial.dns_record_id is None
    assert not partial.is_complete()


def test_provision_fails_at_wait_db_partial_has_no_conn_string() -> None:
    db = SupabaseProvider(fail_at="wait_ready")
    with pytest.raises(ProvisioningError) as ei:
        provision_blank_instance(_cfg(), _slot(), db, RenderHostProvider(), CloudflareDnsProvider())  # type: ignore[arg-type]
    assert ei.value.step is ProvisioningStep.WAIT_DB
    assert ei.value.partial is not None
    assert ei.value.partial.db_ref == "ref123"
    assert ei.value.partial.db_connection_string is None


def test_provision_or_reap_success_no_reap() -> None:
    db, host, dns = SupabaseProvider(), RenderHostProvider(), CloudflareDnsProvider()
    rec = provision_or_reap(_cfg(), _slot(), db, host, dns)  # type: ignore[arg-type]
    assert rec.is_complete()
    assert db.deleted == []  # nothing reaped on success


def test_provision_or_reap_reaps_partial_on_failure() -> None:
    # fail after the DB exists -> reap must delete the DB, then re-raise.
    db, host, dns = (
        SupabaseProvider(),
        RenderHostProvider(fail_at="create_service"),
        CloudflareDnsProvider(),
    )
    with pytest.raises(ProvisioningError) as ei:
        provision_or_reap(_cfg(), _slot(), db, host, dns)  # type: ignore[arg-type]
    assert ei.value.step is ProvisioningStep.CREATE_SERVICE
    assert db.deleted == ["ref123"]  # partial DB reaped


def test_deprovision_deletes_all_resources_reverse_order() -> None:
    db, host, dns = SupabaseProvider(), RenderHostProvider(), CloudflareDnsProvider()
    rec = InstanceRecord(
        slot_id="slot-a",
        db_provider="supabase",
        db_ref="ref123",
        render_service_id="srv_1",
        dns_record_id="dns_1",
    )
    deprovision_instance(rec, db, host, dns)  # type: ignore[arg-type]
    assert dns.deleted == ["dns_1"]
    assert host.deleted == ["srv_1"]
    assert db.deleted == ["ref123"]


def test_deprovision_skips_absent_resources() -> None:
    db, host, dns = SupabaseProvider(), RenderHostProvider(), CloudflareDnsProvider()
    # a partial with only a DB created
    rec = InstanceRecord(slot_id="slot-a", db_provider="supabase", db_ref="ref123")
    deprovision_instance(rec, db, host, dns)  # type: ignore[arg-type]
    assert db.deleted == ["ref123"]
    assert host.deleted == [] and dns.deleted == []


def test_deprovision_is_best_effort_and_reports() -> None:
    class FailingHost(RenderHostProvider):
        def delete_service(self, service_id):  # type: ignore[no-untyped-def]
            raise ProvisioningError(ProvisioningStep.DELETE_SERVICE, "cannot delete")

    db, host, dns = SupabaseProvider(), FailingHost(), CloudflareDnsProvider()
    rec = InstanceRecord(
        slot_id="slot-a",
        db_provider="supabase",
        db_ref="ref123",
        render_service_id="srv_1",
        dns_record_id="dns_1",
    )
    with pytest.raises(ProvisioningError) as ei:
        deprovision_instance(rec, db, host, dns)  # type: ignore[arg-type]
    # DNS + DB still deleted despite the host failure
    assert dns.deleted == ["dns_1"]
    assert db.deleted == ["ref123"]
    assert "incomplete" in str(ei.value)


# ── env baked into a provisioned instance (it must be able to BOOT) ─────────────


def _provisioned_env() -> dict:
    """The env a real provision would write onto the new Render service."""
    host = RenderHostProvider()
    cfg = PlatformConfig(
        render_api_key="k",
        render_workspace_id="w",
        render_repo="https://github.com/acme/app",
        anthropic_api_key="sk-ant",
        schema_sql="CREATE TABLE t();",
        db_region="us-west-1",
        resend_api_key="re_x",
        email_from="noreply@example.com",
        email_reply_to="hello@cj.com",
    )
    provision_blank_instance(cfg, _slot(), SupabaseProvider(), host, CloudflareDnsProvider())  # type: ignore[arg-type]
    return dict(host.created_spec.env_vars)  # type: ignore[attr-defined]


def test_instance_gets_a_stable_settings_encryption_key() -> None:
    # settings_service REFUSES TO BOOT without this when DEBUG_MODE=false (which the
    # pool env sets), and an ephemeral key would orphan every stored API key and
    # OAuth token on each restart.
    env = _provisioned_env()
    key = env.get("SETTINGS_ENCRYPTION_KEY")
    assert key, "provisioned instance would refuse to start"
    Fernet(key.encode())  # must be a valid Fernet key, not just any string


def test_settings_key_is_unique_per_slot() -> None:
    assert (
        _provisioned_env()["SETTINGS_ENCRYPTION_KEY"]
        != _provisioned_env()["SETTINGS_ENCRYPTION_KEY"]
    )


def test_instance_gets_an_email_transport() -> None:
    # Without one, the verification gate refuses to boot (Decision #236).
    env = _provisioned_env()
    assert env["RESEND_API_KEY"] == "re_x"
    assert env["EMAIL_FROM"] == "noreply@example.com"
    assert env["EMAIL_REPLY_TO"] == "hello@cj.com"
    assert env["EMAIL_FROM_NAME"] == "Content Jumpstart"
    assert env["DEBUG_MODE"] == "false"  # the reason the above are mandatory


def test_empty_schema_fails_with_a_useful_message() -> None:
    # Otherwise this surfaces as psycopg2's "can't execute an empty query", or worse
    # yields a tenant DB with no tables (the Bug #239 failure mode).
    cfg = PlatformConfig(
        render_api_key="k",
        render_workspace_id="w",
        render_repo="https://github.com/acme/app",
        schema_sql="   ",
        resend_api_key="re_x",
        email_from="noreply@example.com",
    )
    db, host, dns = SupabaseProvider(), RenderHostProvider(), CloudflareDnsProvider()
    with pytest.raises(ProvisioningError) as exc:
        provision_blank_instance(cfg, _slot(), db, host, dns)  # type: ignore[arg-type]
    assert exc.value.step is ProvisioningStep.APPLY_SCHEMA
    assert "schema" in str(exc.value).lower()


def test_instances_never_get_the_control_planes_webhook_secret() -> None:
    # A Stripe signing secret belongs to one endpoint (the control plane's); on an
    # instance it verifies nothing and only made its own checkout look usable (BUGS #371).
    host = RenderHostProvider()
    cfg = replace(
        _cfg(), stripe_webhook_secret="whsec_cp", resend_api_key="re_x", email_from="n@x.com"
    )
    provision_blank_instance(cfg, _slot(), SupabaseProvider(), host, CloudflareDnsProvider())  # type: ignore[arg-type]
    env = dict(host.created_spec.env_vars)  # type: ignore[attr-defined]
    assert "STRIPE_WEBHOOK_SECRET" not in env
    assert "whsec_cp" not in env.values()


def test_instances_are_told_where_the_control_plane_is() -> None:
    host = RenderHostProvider()
    cfg = replace(
        _cfg(),
        control_plane_url="https://cp.example.com",
        resend_api_key="re_x",
        email_from="n@x.com",
    )
    provision_blank_instance(cfg, _slot(), SupabaseProvider(), host, CloudflareDnsProvider())  # type: ignore[arg-type]
    assert host.created_spec.env_vars["CONTROL_PLANE_URL"] == "https://cp.example.com"  # type: ignore[attr-defined]
