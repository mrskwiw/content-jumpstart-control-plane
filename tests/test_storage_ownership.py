"""Storage ownership survives in the registry across failed teardowns (BUGS #344).

A slot's shared-storage bucket and login are recorded on its registry row as
provisioning creates them, and cleared only when their deletion succeeds. A
retry reloads exactly what is still owned, so it finishes the job, and a row
that never owned storage never touches it.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from test_instance_storage import FakeStorage
from test_refill import HappyDb, HappyDns, HappyHost, _cfg

from controlplane.db import create_all
from controlplane.lifecycle import _record_from_instance, deprovision_claimed
from controlplane.models import InstanceState
from controlplane.refill import refill_pool
from controlplane.registry import RegistryService
from provisioning import deprovision_instance
from provisioning.errors import ProvisioningError, ProvisioningStep


@pytest.fixture
def registry() -> Iterator[RegistryService]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)
    with factory() as s:
        yield RegistryService(s)


class FailingHost(HappyHost):
    def wait_healthy(self, service_id, health_path, timeout):  # type: ignore[no-untyped-def]
        raise ProvisioningError(ProvisioningStep.WAIT_HEALTHY, "unhealthy")


def _refill(registry: RegistryService, storage: FakeStorage, host: object = None) -> None:
    refill_pool(
        target=1,
        registry=registry,
        cfg=_cfg(),
        db=HappyDb(),  # type: ignore[arg-type]
        host=host or HappyHost(),  # type: ignore[arg-type]
        dns=HappyDns(),  # type: ignore[arg-type]
        shard_picker=lambda: "org1",
        make_slot_id=lambda: "slot-a",
        max_attempts=1,
        storage=storage,  # type: ignore[arg-type]
    )


def test_a_provisioned_slot_records_its_storage(registry: RegistryService) -> None:
    _refill(registry, FakeStorage())
    inst = registry.get_instance("slot-a")
    assert inst.state == InstanceState.AVAILABLE.value
    assert inst.storage_bucket == "slot-a" and inst.storage_login_created is True


def test_a_failed_immediate_reap_keeps_what_is_left_then_a_retry_finishes(
    registry: RegistryService,
) -> None:
    # Host fails, and the rollback can't delete the bucket: the FAILED row must
    # still say the bucket is owned, so a later cleanup retry deletes it.
    _refill(registry, FakeStorage("delete_bucket:slot-a"), host=FailingHost())
    inst = registry.get_instance("slot-a")
    assert inst.state == InstanceState.FAILED.value
    assert inst.storage_bucket == "slot-a"
    assert inst.storage_login_created is False  # that deletion succeeded

    storage = FakeStorage()

    def reap(rec):  # type: ignore[no-untyped-def]
        deprovision_instance(rec, HappyDb(), HappyHost(), HappyDns(), storage=storage)  # type: ignore[arg-type]

    deprovision_claimed(registry, "slot-a", reap=reap)
    assert storage.calls == ["delete_bucket:slot-a"]  # only what was still owned
    assert registry.get_instance("slot-a").state == InstanceState.DEPROVISIONED.value


def test_a_refused_bucket_is_never_reaped_by_a_later_cleanup(registry: RegistryService) -> None:
    _refill(registry, FakeStorage("create_bucket:slot-a"))
    inst = registry.get_instance("slot-a")
    assert inst.state == InstanceState.FAILED.value
    assert inst.storage_bucket is None and inst.storage_login_created is False
    rec = _record_from_instance(inst)
    storage = FakeStorage()
    deprovision_instance(rec, HappyDb(), HappyHost(), HappyDns(), storage=storage)  # type: ignore[arg-type]
    assert storage.calls == []


def test_a_failed_lifecycle_reap_persists_the_remainder(registry: RegistryService) -> None:
    _refill(registry, FakeStorage())
    storage = FakeStorage("delete_user:slot-a")

    def reap(rec):  # type: ignore[no-untyped-def]
        deprovision_instance(rec, HappyDb(), HappyHost(), HappyDns(), storage=storage)  # type: ignore[arg-type]

    with pytest.raises(ProvisioningError):
        deprovision_claimed(registry, "slot-a", reap=reap)
    inst = registry.get_instance("slot-a")
    assert inst.state == InstanceState.FAILED.value
    assert inst.storage_bucket is None  # deleted
    assert inst.storage_login_created is True  # still to revoke


def test_a_secret_store_failure_reap_persists_the_remainder(registry: RegistryService) -> None:
    class BrokenStore:
        def put(self, ref: str, value: str) -> None:
            raise RuntimeError("store down")

    refill_pool(
        target=1,
        registry=registry,
        cfg=_cfg(),
        db=HappyDb(),  # type: ignore[arg-type]
        host=HappyHost(),  # type: ignore[arg-type]
        dns=HappyDns(),  # type: ignore[arg-type]
        shard_picker=lambda: "org1",
        make_slot_id=lambda: "slot-a",
        max_attempts=1,
        secret_store=BrokenStore(),  # type: ignore[arg-type]
        storage=FakeStorage("delete_bucket:slot-a"),  # type: ignore[arg-type]
    )
    inst = registry.get_instance("slot-a")
    assert inst.state == InstanceState.FAILED.value
    assert inst.storage_bucket == "slot-a"


# ── the column migration ────────────────────────────────────────────────────────


def test_create_all_adds_the_storage_columns_to_an_existing_table() -> None:
    engine = create_engine("sqlite://", poolclass=StaticPool, future=True)
    with engine.begin() as conn:  # an instances table from before shared storage
        conn.execute(text("CREATE TABLE instances (id VARCHAR(32) PRIMARY KEY)"))
        conn.execute(text("INSERT INTO instances (id) VALUES ('old')"))
    create_all(engine)
    create_all(engine)  # idempotent
    cols = {c["name"] for c in inspect(engine).get_columns("instances")}
    assert {"storage_bucket", "storage_login_created"} <= cols
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT storage_bucket, storage_login_created FROM instances")
        ).one()
    assert row == (None, 0)  # legacy rows own no storage


def test_claims_reach_the_row_before_each_create(registry: RegistryService) -> None:
    # A crash mid-provision must not strand storage unrecorded.
    seen: list[tuple[str | None, bool]] = []

    class Watching(FakeStorage):
        def create_bucket(self, name: str) -> None:
            inst = registry.get_instance("slot-a")
            seen.append((inst.storage_bucket, inst.storage_login_created))
            super().create_bucket(name)

        def create_instance_credentials(self, slot_id: str, bucket: str) -> dict[str, str]:
            inst = registry.get_instance("slot-a")
            seen.append((inst.storage_bucket, inst.storage_login_created))
            return super().create_instance_credentials(slot_id, bucket)

    _refill(registry, Watching())
    assert seen == [("slot-a", False), ("slot-a", True)]


def test_a_refused_create_clears_its_checkpointed_claim(registry: RegistryService) -> None:
    _refill(registry, FakeStorage("create_user:slot-a"))
    inst = registry.get_instance("slot-a")
    assert inst.storage_login_created is False


def test_owned_storage_without_a_provider_is_a_failed_teardown(registry: RegistryService) -> None:
    _refill(registry, FakeStorage())

    def reap(rec):  # type: ignore[no-untyped-def]
        deprovision_instance(rec, HappyDb(), HappyHost(), HappyDns(), storage=None)  # type: ignore[arg-type]

    with pytest.raises(ProvisioningError, match="no storage provider"):
        deprovision_claimed(registry, "slot-a", reap=reap)
    inst = registry.get_instance("slot-a")
    assert inst.state == InstanceState.FAILED.value  # retryable, not DEPROVISIONED
    assert inst.storage_bucket == "slot-a" and inst.storage_login_created is True


def test_postgres_adds_columns_with_if_not_exists() -> None:
    from unittest.mock import MagicMock, patch

    from controlplane import db as cpdb

    engine = MagicMock()
    engine.dialect.name = "postgresql"
    conn = engine.begin.return_value.__enter__.return_value
    inspector = MagicMock()
    inspector.has_table.return_value = True
    inspector.get_columns.return_value = [{"name": "id"}]
    with patch.object(cpdb, "inspect", return_value=inspector):
        cpdb._add_missing_columns(engine)
    sql = [str(c.args[0]) for c in conn.execute.call_args_list]
    assert sql and all("ADD COLUMN IF NOT EXISTS" in s for s in sql)


def test_a_secret_store_failure_with_a_clean_reap_clears_the_claims(
    registry: RegistryService,
) -> None:
    class BrokenStore:
        def put(self, ref: str, value: str) -> None:
            raise RuntimeError("store down")

    refill_pool(
        target=1,
        registry=registry,
        cfg=_cfg(),
        db=HappyDb(),  # type: ignore[arg-type]
        host=HappyHost(),  # type: ignore[arg-type]
        dns=HappyDns(),  # type: ignore[arg-type]
        shard_picker=lambda: "org1",
        make_slot_id=lambda: "slot-a",
        max_attempts=1,
        secret_store=BrokenStore(),  # type: ignore[arg-type]
        storage=FakeStorage(),  # type: ignore[arg-type]
    )
    registry.session.expire_all()  # read what was committed
    inst = registry.get_instance("slot-a")
    assert inst.storage_bucket is None and inst.storage_login_created is False


def test_a_failed_checkpoint_still_marks_the_slot_failed(registry: RegistryService) -> None:
    # The pool must not count a dead PROVISIONING row as capacity.
    from sqlalchemy.exc import OperationalError

    real = registry.record_storage_ownership
    calls = {"n": 0}

    def flaky(instance_id, rec):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            # A failed flush: the session now refuses all work until rolled back.
            registry.get_instance(instance_id).db_provider = None  # NOT NULL
            registry.session.commit()
        return real(instance_id, rec)

    registry.record_storage_ownership = flaky  # type: ignore[method-assign]
    try:
        _refill(registry, FakeStorage())
    except OperationalError:  # pragma: no cover - the bug this guards against
        pytest.fail("checkpoint failure escaped refill")
    inst = registry.get_instance("slot-a")
    assert inst.state == InstanceState.FAILED.value


@pytest.mark.parametrize("failing_call", [1, 2])
def test_a_failed_pre_create_checkpoint_never_reaps_the_skipped_resource(
    failing_call: int,
) -> None:
    # Checkpoint 1 precedes the bucket create, checkpoint 2 the login create.
    from test_orchestrator import CloudflareDnsProvider, RenderHostProvider, SupabaseProvider, _slot
    from test_orchestrator import _cfg as orch_cfg

    from provisioning import provision_or_reap

    calls = {"n": 0}

    def checkpoint(rec):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == failing_call:
            raise RuntimeError("registry down")

    storage = FakeStorage()
    with pytest.raises(ProvisioningError):
        provision_or_reap(
            orch_cfg(),
            _slot(),
            SupabaseProvider(),
            RenderHostProvider(),
            CloudflareDnsProvider(),
            storage=storage,  # type: ignore[arg-type]
            checkpoint=checkpoint,
        )
    if failing_call == 1:
        assert storage.calls == []  # bucket never created, never deleted
    else:
        # the bucket was created and is reaped; the login was never created
        assert storage.calls == ["create_bucket:slot-a", "delete_bucket:slot-a"]
