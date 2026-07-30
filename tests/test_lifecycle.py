"""CP-g core — deprovision_claimed composes registry transitions + the reaper."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.db import create_all
from controlplane.lifecycle import deprovision_claimed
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


def _available_slot(reg: RegistryService) -> Instance:
    inst = reg.create_pool_instance(
        db_provider="supabase", db_org_shard="org1", subdomain_fqdn="s.app.cj.com", slot_id="slot-a"
    )
    rec = InstanceRecord(
        slot_id="slot-a",
        db_provider="supabase",
        db_ref="ref1",
        db_region="us-west-1",
        db_shard="org1",
        db_connection_string="postgresql://x",
        render_service_id="srv1",
        render_service_url="https://slot-a.onrender.com",
        subdomain_fqdn="s.app.cj.com",
        dns_record_id="dns1",
        cert_status=CertStatus.ISSUED,
    )
    reg.record_provisioned(inst.id, rec, secret_ref="secret://slot-a")
    return inst


def test_deprovision_reaps_and_marks_deprovisioned(registry):
    inst = _available_slot(registry)
    captured: list[InstanceRecord] = []

    deprovision_claimed(registry, inst.id, reap=captured.append)

    # reaper got the reapable identifiers (incl. dns_record_id — the gap we closed)
    assert len(captured) == 1
    rec = captured[0]
    assert rec.db_ref == "ref1"
    assert rec.render_service_id == "srv1"
    assert rec.dns_record_id == "dns1"
    # final state + audit
    done = registry.get_instance(inst.id)
    assert done.state == InstanceState.DEPROVISIONED.value
    assert done.deprovisioned_at is not None
    events = registry.session.query(ProvisioningEvent).all()
    assert any(e.event_type == "deprovisioned" for e in events)


def test_deprovision_reap_failure_marks_failed_and_raises(registry):
    inst = _available_slot(registry)

    def boom(_rec: InstanceRecord) -> None:
        raise RuntimeError("render delete failed")

    with pytest.raises(RuntimeError):
        deprovision_claimed(registry, inst.id, reap=boom)

    failed = registry.get_instance(inst.id)
    assert failed.state == InstanceState.FAILED.value  # retryable, resources visible
    assert "deprovision failed" in (failed.error_message or "")
    events = registry.session.query(ProvisioningEvent).all()
    assert any(e.event_type == "deprovision_failed" for e in events)
