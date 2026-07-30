"""S-01.1a skeleton tests — types, config, errors, and interface conformance.

No behavior exists yet, so these assert the *shapes*: dataclasses construct,
``InstanceRecord.is_complete`` distinguishes partial vs. ready slots, errors
carry the partial record for reaping, and a minimal stub satisfies each
provider Protocol (proving the runtime-checkable seam works).
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from provisioning import (
    CertStatus,
    DatabaseProvider,
    DbProject,
    DnsProvider,
    DnsRecord,
    DomainStatus,
    HostProvider,
    HostService,
    InstanceRecord,
    PlatformConfig,
    ProvisioningError,
    ProvisioningStep,
    ProvisioningTimeout,
    ServiceSpec,
    SlotSpec,
)

# ── Config / types construct ─────────────────────────────────────────────────


def test_platform_config_defaults() -> None:
    cfg = PlatformConfig(
        render_api_key="rnd_x",
        render_workspace_id="ws_x",
        render_repo="https://github.com/acme/app",
    )
    assert cfg.render_branch == "main"
    assert cfg.anthropic_model.startswith("claude-")
    assert cfg.subdomain_zone == "app.content-jumpstart.com"
    assert cfg.db_org_shards == ()
    assert dict(cfg.extra_env) == {}


def test_slot_and_service_spec() -> None:
    slot = SlotSpec(slot_id="slot-abc", subdomain_fqdn="slot-abc.app.content-jumpstart.com")
    assert slot.db_shard is None
    spec = ServiceSpec(
        name="slot-abc",
        repo="https://github.com/acme/app",
        branch="main",
        plan="starter",
        region="oregon",
        dockerfile_path="./Dockerfile",
        health_check_path="/health",
        env_vars={"DEBUG_MODE": "false"},
    )
    assert spec.env_vars["DEBUG_MODE"] == "false"


def test_platform_config_is_frozen() -> None:
    cfg = PlatformConfig(render_api_key="k", render_workspace_id="w", render_repo="r")
    with pytest.raises(FrozenInstanceError):
        cfg.render_api_key = "mutated"  # type: ignore[misc]


# ── InstanceRecord: partial vs complete ──────────────────────────────────────


def _complete_record() -> InstanceRecord:
    return InstanceRecord(
        slot_id="slot-abc",
        db_provider="supabase",
        db_ref="ref123",
        db_region="us-west-1",
        db_connection_string="postgresql://…",  # SECRET in real use
        render_service_id="srv_1",
        render_service_url="https://slot-abc.onrender.com",
        subdomain_fqdn="slot-abc.app.content-jumpstart.com",
        dns_record_id="dns_1",
        cert_status=CertStatus.ISSUED,
    )


def test_fresh_record_is_not_complete() -> None:
    rec = InstanceRecord(slot_id="slot-abc", db_provider="supabase")
    assert rec.is_complete() is False
    assert rec.cert_status is CertStatus.PENDING
    assert rec.created_at is not None


def test_complete_record_is_complete() -> None:
    assert _complete_record().is_complete() is True


def test_record_missing_cert_is_not_complete() -> None:
    rec = _complete_record()
    rec.cert_status = CertStatus.VERIFYING
    assert rec.is_complete() is False


def test_record_missing_db_conn_is_not_complete() -> None:
    rec = _complete_record()
    rec.db_connection_string = None
    assert rec.is_complete() is False


# ── Errors carry step + partial for reaping ──────────────────────────────────


def test_provisioning_error_carries_partial() -> None:
    partial = InstanceRecord(slot_id="slot-abc", db_provider="supabase", db_ref="ref123")
    root = RuntimeError("render 500")
    err = ProvisioningError(
        ProvisioningStep.CREATE_SERVICE,
        "host create failed",
        cause=root,
        partial=partial,
    )
    assert err.step is ProvisioningStep.CREATE_SERVICE
    assert err.partial is partial
    assert err.partial.db_ref == "ref123"  # reapable resource preserved
    assert err.__cause__ is root
    assert "create_service" in str(err)


def test_timeout_is_a_provisioning_error() -> None:
    err = ProvisioningTimeout(ProvisioningStep.WAIT_CERT, "cert not issued in 300s")
    assert isinstance(err, ProvisioningError)
    assert err.partial is None


# ── Provider Protocols are satisfiable (the swap seam) ───────────────────────


class _StubDb:
    def create_project(
        self, name: str, region: str, db_password: str, shard: str | None = None
    ) -> DbProject:
        return DbProject(ref="r", region=region, status="ACTIVE_HEALTHY", shard=shard)

    def wait_ready(self, ref: str, timeout: float) -> None: ...
    def apply_schema(self, ref: str, sql: str) -> None: ...

    def connection_string(self, ref: str, db_password: str) -> str:
        return "postgresql://stub"

    def delete_project(self, ref: str) -> None: ...


class _StubDns:
    def create_cname(self, subdomain_fqdn: str, target: str) -> DnsRecord:
        return DnsRecord(record_id="d", fqdn=subdomain_fqdn, target=target)

    def delete_record(self, record_id: str) -> None: ...


class _StubHost:
    def create_service(self, spec: ServiceSpec) -> HostService:
        return HostService(service_id="s", url="https://x.onrender.com")

    def set_env_var(self, service_id: str, key: str, value: str) -> None: ...

    def add_custom_domain(self, service_id: str, fqdn: str) -> DomainStatus:
        return DomainStatus(fqdn=fqdn, cert_status=CertStatus.PENDING)

    def wait_healthy(self, service_id: str, health_path: str, timeout: float) -> None: ...
    def wait_cert(self, service_id: str, fqdn: str, timeout: float) -> None: ...
    def trigger_deploy(self, service_id: str) -> None: ...
    def delete_service(self, service_id: str) -> None: ...


def test_stubs_satisfy_protocols() -> None:
    assert isinstance(_StubDb(), DatabaseProvider)
    assert isinstance(_StubDns(), DnsProvider)
    assert isinstance(_StubHost(), HostProvider)


def test_stub_db_returns_typed_handle() -> None:
    proj = _StubDb().create_project("slot-abc", "us-west-1", "pw", shard="org2")
    assert isinstance(proj, DbProject)
    assert proj.shard == "org2"
