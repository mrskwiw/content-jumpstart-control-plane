"""CP-c — warm-pool refill worker."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.db import create_all
from controlplane.models import InstanceState
from controlplane.refill import refill_pool
from controlplane.registry import RegistryService
from provisioning.config import PlatformConfig
from provisioning.errors import ProvisioningError, ProvisioningStep
from provisioning.types import CertStatus, DbProject, DnsRecord, DomainStatus, HostService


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


class HappyDb:
    def create_project(self, name, region, db_password, shard=None):  # type: ignore[no-untyped-def]
        return DbProject(ref=f"ref-{name}", region=region, status="ACTIVE_HEALTHY", shard=shard)

    def wait_ready(self, ref, timeout):  # type: ignore[no-untyped-def]
        ...

    def apply_schema(self, ref, sql):  # type: ignore[no-untyped-def]
        ...

    def connection_string(self, ref, db_password):  # type: ignore[no-untyped-def]
        return f"postgresql://{ref}:pw@host/postgres"

    def delete_project(self, ref):  # type: ignore[no-untyped-def]
        ...


class HappyHost:
    def create_service(self, spec):  # type: ignore[no-untyped-def]
        return HostService(service_id=f"srv-{spec.name}", url=f"https://{spec.name}.onrender.com")

    def set_env_var(self, service_id, key, value):  # type: ignore[no-untyped-def]
        ...

    def add_custom_domain(self, service_id, fqdn):  # type: ignore[no-untyped-def]
        return DomainStatus(fqdn=fqdn, cert_status=CertStatus.VERIFYING)

    def wait_cert(self, service_id, fqdn, timeout):  # type: ignore[no-untyped-def]
        ...

    def wait_healthy(self, service_id, health_path, timeout):  # type: ignore[no-untyped-def]
        ...

    def trigger_deploy(self, service_id):  # type: ignore[no-untyped-def]
        ...

    def delete_service(self, service_id):  # type: ignore[no-untyped-def]
        ...


class HappyDns:
    def create_cname(self, subdomain_fqdn, target):  # type: ignore[no-untyped-def]
        return DnsRecord(record_id=f"dns-{subdomain_fqdn}", fqdn=subdomain_fqdn, target=target)

    def delete_record(self, record_id):  # type: ignore[no-untyped-def]
        ...


def _cfg() -> PlatformConfig:
    return PlatformConfig(
        render_api_key="k",
        render_workspace_id="w",
        render_repo="https://github.com/acme/app",
        schema_sql="CREATE TABLE t();",
        subdomain_zone="app.cj.com",
    )


def _refill(registry: RegistryService, target: int, host: object = None, **kw: object) -> int:
    return refill_pool(
        target=target,
        registry=registry,
        cfg=_cfg(),
        db=HappyDb(),  # type: ignore[arg-type]
        host=host or HappyHost(),  # type: ignore[arg-type]
        dns=HappyDns(),  # type: ignore[arg-type]
        shard_picker=kw.get("shard_picker", lambda: "org1"),  # type: ignore[arg-type]
        max_attempts=kw.get("max_attempts"),  # type: ignore[arg-type]
    )


def test_refill_fills_to_target(registry: RegistryService) -> None:
    added = _refill(registry, 3)
    assert added == 3
    assert registry.count_slots([InstanceState.AVAILABLE]) == 3


def test_refill_noop_when_already_full(registry: RegistryService) -> None:
    _refill(registry, 2)
    added_again = _refill(registry, 2)
    assert added_again == 0
    assert registry.count_slots([InstanceState.AVAILABLE]) == 2


def test_refill_tops_up_partial_pool(registry: RegistryService) -> None:
    _refill(registry, 2)
    added = _refill(registry, 5)  # need 3 more
    assert added == 3
    assert registry.count_slots([InstanceState.AVAILABLE]) == 5


class FailHost(HappyHost):
    def create_service(self, spec):  # type: ignore[no-untyped-def]
        raise ProvisioningError(ProvisioningStep.CREATE_SERVICE, "render down")


def test_refill_marks_failed_and_caps_attempts(registry: RegistryService) -> None:
    added = _refill(registry, 2, host=FailHost(), max_attempts=4)
    assert added == 0
    assert registry.count_slots([InstanceState.FAILED]) == 4  # capped, not infinite
    assert registry.count_slots([InstanceState.AVAILABLE]) == 0


def test_refill_records_shard_and_slot_naming(registry: RegistryService) -> None:
    _refill(registry, 1, shard_picker=lambda: "org7")
    inst = registry.next_available()
    assert inst is not None
    assert inst.db_org_shard == "org7"
    assert inst.id.startswith("slot-")
    assert inst.subdomain_fqdn == f"{inst.id}.app.cj.com"
    assert inst.secret_ref is not None  # secret_ref pointer set at record_provisioned
