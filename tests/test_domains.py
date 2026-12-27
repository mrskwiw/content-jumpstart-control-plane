"""CP-f — custom-domain promotion: attach, verify cert, flip canonical."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.db import create_all
from controlplane.domains import promote_custom_domain
from controlplane.models import Domain, ProvisioningEvent
from controlplane.registry import RegistryService
from provisioning.errors import ProvisioningStep, ProvisioningTimeout
from provisioning.types import CertStatus, DomainStatus, InstanceRecord


@pytest.fixture
def registry() -> Iterator[RegistryService]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)
    with factory() as s:
        yield RegistryService(s)


class FakeHost:
    def __init__(self, *, fail_cert: bool = False, fail_env: bool = False) -> None:
        self.added: list[tuple] = []
        self.waited: list[str] = []
        self.env: dict[str, str] = {}
        self.deploys: list[str] = []
        self.calls: list[str] = []
        self.fail_cert = fail_cert
        self.fail_env = fail_env

    def set_env_var(self, service_id, key, value):  # type: ignore[no-untyped-def]
        self.calls.append(f"set_env_var:{key}")
        if self.fail_env:
            raise RuntimeError("render 500")
        self.env[key] = value

    def trigger_deploy(self, service_id):  # type: ignore[no-untyped-def]
        self.calls.append("trigger_deploy")
        self.deploys.append(service_id)

    def add_custom_domain(self, service_id, fqdn):  # type: ignore[no-untyped-def]
        self.added.append((service_id, fqdn))
        return DomainStatus(fqdn=fqdn, cert_status=CertStatus.VERIFYING)

    def wait_cert(self, service_id, fqdn, timeout):  # type: ignore[no-untyped-def]
        self.waited.append(fqdn)
        if self.fail_cert:
            raise ProvisioningTimeout(ProvisioningStep.WAIT_CERT, "cert not issued")


class FakeWriter:
    def __init__(self) -> None:
        self.config: dict[str, str] = {}

    def set_instance_config(self, key, value):  # type: ignore[no-untyped-def]
        self.config[key] = value


def _slot(reg: RegistryService) -> str:
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn="s.app.cj.com", slot_id="slot-a"
    )
    rec = InstanceRecord(
        slot_id="slot-a",
        db_provider="supabase",
        db_ref="ref1",
        db_region="us-west-1",
        db_connection_string="postgresql://x",
        render_service_id="srv1",
        render_service_url="https://slot-a.onrender.com",
        subdomain_fqdn="s.app.cj.com",
        cert_status=CertStatus.ISSUED,
    )
    reg.record_provisioned(inst.id, rec, secret_ref="secret://slot-a")
    return inst.id


def test_promote_flips_canonical_on_cert_issued(registry):
    iid = _slot(registry)
    host, writer = FakeHost(), FakeWriter()

    promote_custom_domain(registry, iid, "app.acme.com", host=host, writer=writer)

    assert host.added == [("srv1", "app.acme.com")]
    assert host.waited == ["app.acme.com"]
    # domain row created, verified + canonical
    domain = registry.session.query(Domain).filter(Domain.hostname == "app.acme.com").first()
    assert domain is not None
    assert domain.is_canonical is True
    assert domain.cert_status == "issued"
    assert domain.verified_at is not None
    # instance canonical_domain config written for the runtime read
    assert writer.config["canonical_domain"] == "app.acme.com"
    events = registry.session.query(ProvisioningEvent).all()
    assert any(e.event_type == "promote_canonical" for e in events)


def test_promote_cert_timeout_leaves_noncanonical(registry):
    iid = _slot(registry)
    host, writer = FakeHost(fail_cert=True), FakeWriter()

    with pytest.raises(ProvisioningTimeout):
        promote_custom_domain(registry, iid, "app.acme.com", host=host, writer=writer)

    # domain was registered but NOT promoted (wildcard stays canonical)
    domain = registry.session.query(Domain).filter(Domain.hostname == "app.acme.com").first()
    assert domain is not None and domain.is_canonical is False
    assert "canonical_domain" not in writer.config


def test_promote_points_email_links_and_cors_at_the_custom_domain(registry):
    iid = _slot(registry)
    host, writer = FakeHost(), FakeWriter()

    promote_custom_domain(registry, iid, "app.acme.com", host=host, writer=writer)

    assert host.env["APP_BASE_URL"] == "https://app.acme.com"
    # the old subdomain stays allowed: open sessions on it keep working through the redirect
    assert host.env["CORS_ORIGINS"] == "https://app.acme.com,https://s.app.cj.com"
    # env changes only take effect on a deploy, which comes after both are set
    assert host.deploys == ["srv1"]
    assert host.calls[-1] == "trigger_deploy"


def test_promote_cert_timeout_changes_no_env(registry):
    iid = _slot(registry)
    host, writer = FakeHost(fail_cert=True), FakeWriter()
    with pytest.raises(ProvisioningTimeout):
        promote_custom_domain(registry, iid, "app.acme.com", host=host, writer=writer)
    assert host.env == {} and host.deploys == []


def test_promote_env_failure_leaves_the_domain_retryable(registry):
    """If the env update fails, the domain is not canonical yet, so the caller's retry
    redoes the whole promotion instead of leaving links on the old host."""
    iid = _slot(registry)
    host, writer = FakeHost(fail_env=True), FakeWriter()
    with pytest.raises(RuntimeError):
        promote_custom_domain(registry, iid, "app.acme.com", host=host, writer=writer)
    domain = registry.session.query(Domain).filter(Domain.hostname == "app.acme.com").first()
    assert domain is not None and domain.is_canonical is False
    assert "canonical_domain" not in writer.config
    assert host.deploys == []
