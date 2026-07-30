"""FLEET-MIGRATE FM-4 — migrate_fleet: apply across instances, isolate failures."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.db import create_all
from controlplane.fleet_migrate import migrate_fleet
from controlplane.models import Instance, InstanceState, ProvisioningEvent
from controlplane.registry import RegistryService
from provisioning.types import CertStatus, InstanceRecord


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


def _available(reg: RegistryService, slot_id: str) -> Instance:
    inst = reg.create_pool_instance(
        db_provider="supabase",
        db_org_shard="org1",
        subdomain_fqdn=f"{slot_id}.app.cj.com",
        slot_id=slot_id,
    )
    rec = InstanceRecord(
        slot_id=slot_id,
        db_provider="supabase",
        db_ref=f"r-{slot_id}",
        db_region="us-west-1",
        db_connection_string="postgresql://x",
        render_service_id=f"srv-{slot_id}",
        render_service_url=f"https://{slot_id}.onrender.com",
        subdomain_fqdn=f"{slot_id}.app.cj.com",
        cert_status=CertStatus.ISSUED,
    )
    reg.record_provisioned(inst.id, rec, secret_ref=f"secret://{slot_id}")
    return inst


def test_migrates_all_and_tracks_version(registry):
    _available(registry, "slot-a")
    _available(registry, "slot-b")

    report = migrate_fleet(registry, migrate_one=lambda _inst: "0007")

    assert report.total == 2
    assert len(report.migrated) == 2
    assert report.ok is True
    # each instance's schema_version recorded
    for inst in registry.list_instances([InstanceState.AVAILABLE]):
        assert inst.schema_version == "0007"


def test_partial_failure_is_isolated(registry):
    a = _available(registry, "slot-a")
    _available(registry, "slot-b")

    def migrate_one(inst: Instance) -> str:
        if inst.id == a.id:
            raise RuntimeError("connection refused")
        return "0007"

    report = migrate_fleet(registry, migrate_one=migrate_one)

    assert report.total == 2
    assert a.id in report.failed and "connection refused" in report.failed[a.id]
    assert len(report.migrated) == 1  # the other still migrated
    assert report.ok is False
    events = registry.session.query(ProvisioningEvent).all()
    assert any(e.event_type == "migration_failed" for e in events)
    assert any(e.event_type == "migrated" for e in events)


def test_skips_deprovisioned(registry):
    inst = _available(registry, "slot-a")
    registry.begin_deprovision(inst.id)
    registry.mark_deprovisioned(inst.id)  # not migratable
    report = migrate_fleet(registry, migrate_one=lambda _inst: "0007")
    assert report.total == 0


def test_empty_fleet(registry):
    report = migrate_fleet(registry, migrate_one=lambda _inst: "0007")
    assert report.total == 0 and report.ok is True
