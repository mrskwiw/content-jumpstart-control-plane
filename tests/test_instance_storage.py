"""Per-instance private buckets in a shared Supabase project (instance BUGS #344).

New tenants run on Neon, so they have no Supabase project of their own to keep
deliverable files in. The control plane gives each instance its own private bucket
in one platform project and reaps it with the slot. HTTP is faked throughout.
"""

from __future__ import annotations

import pytest
import requests
from conftest import FakeResponse, FakeSession
from test_orchestrator import (
    CloudflareDnsProvider,
    RenderHostProvider,
    SupabaseProvider,
    _cfg,
    _slot,
)

from controlplane import provisioning_env
from provisioning import (
    InstanceRecord,
    ProvisioningError,
    deprovision_instance,
    provision_blank_instance,
    provision_or_reap,
)
from provisioning.errors import ProvisioningStep
from provisioning.interfaces import StorageProvider
from provisioning.storage import SupabaseStorageProvider, bucket_for_slot

_URL = "https://platform.supabase.co"
_KEY = "service-role-SECRET"


def _store(session: FakeSession) -> SupabaseStorageProvider:
    return SupabaseStorageProvider(_URL + "/", _KEY, session=session)  # type: ignore[arg-type]


class FakeStorage:
    """Records bucket calls; can fail one of them."""

    def __init__(self, fail_at: str | None = None) -> None:
        self.fail_at = fail_at
        self.created: list[str] = []
        self.deleted: list[str] = []

    def create_bucket(self, name: str) -> None:
        if self.fail_at == "create_bucket":
            raise ProvisioningError(ProvisioningStep.CREATE_BUCKET, "forced")
        self.created.append(name)

    def delete_bucket(self, name: str) -> None:
        if self.fail_at == "delete_bucket":
            raise ProvisioningError(ProvisioningStep.DELETE_BUCKET, "forced")
        self.deleted.append(name)

    def instance_env(self, slot_id: str) -> dict[str, str]:
        return {"SUPABASE_URL": _URL, "SUPABASE_SERVICE_KEY": _KEY, "MEDIA_STORAGE_BUCKET": slot_id}


# ── SupabaseStorageProvider (HTTP) ──────────────────────────────────────────────


def test_satisfies_protocol() -> None:
    assert isinstance(_store(FakeSession([FakeResponse()])), StorageProvider)


def test_create_bucket_is_private_and_authenticated() -> None:
    session = FakeSession([FakeResponse(200, {"name": "slot-a"})])
    store = _store(session)
    store.create_bucket("slot-a")
    method, url, kwargs = session.calls[0]
    assert (method, url) == ("POST", f"{_URL}/storage/v1/bucket")
    assert kwargs["json"] == {"id": "slot-a", "name": "slot-a", "public": False}
    assert session.headers["Authorization"] == f"Bearer {_KEY}"
    assert session.headers["apikey"] == _KEY


@pytest.mark.parametrize("status", [400, 409])
def test_create_bucket_that_already_exists_is_fine(status: int) -> None:
    body = '{"statusCode":"409","error":"Duplicate","message":"The resource already exists"}'
    _store(FakeSession([FakeResponse(status, text=body)])).create_bucket("slot-a")


def test_create_bucket_failure_raises_without_the_key() -> None:
    session = FakeSession([FakeResponse(403, text="new row violates row-level security")])
    with pytest.raises(ProvisioningError) as exc:
        _store(session).create_bucket("slot-a")
    assert exc.value.step is ProvisioningStep.CREATE_BUCKET
    assert "HTTP 403" in str(exc.value)
    assert _KEY not in str(exc.value)


def test_transport_error_is_wrapped() -> None:
    session = FakeSession([requests.ConnectionError("boom")])
    with pytest.raises(ProvisioningError) as exc:
        _store(session).create_bucket("slot-a")
    assert exc.value.step is ProvisioningStep.CREATE_BUCKET


def test_delete_bucket_empties_then_deletes() -> None:
    session = FakeSession([FakeResponse(200), FakeResponse(200)])
    _store(session).delete_bucket("slot-a")
    assert [(m, u) for m, u, _ in session.calls] == [
        ("POST", f"{_URL}/storage/v1/bucket/slot-a/empty"),
        ("DELETE", f"{_URL}/storage/v1/bucket/slot-a"),
    ]


@pytest.mark.parametrize(
    "missing", [FakeResponse(404), FakeResponse(400, text='{"error":"Bucket not found"}')]
)
def test_delete_missing_bucket_is_fine(missing: FakeResponse) -> None:
    _store(FakeSession([missing, missing])).delete_bucket("slot-a")


def test_delete_bucket_failure_raises() -> None:
    session = FakeSession([FakeResponse(200), FakeResponse(500, text="oops")])
    with pytest.raises(ProvisioningError) as exc:
        _store(session).delete_bucket("slot-a")
    assert exc.value.step is ProvisioningStep.DELETE_BUCKET


def test_empty_failure_stops_before_delete() -> None:
    session = FakeSession([FakeResponse(500, text="oops"), FakeResponse(200)])
    with pytest.raises(ProvisioningError):
        _store(session).delete_bucket("slot-a")
    assert len(session.calls) == 1


def test_instance_env_points_at_the_slots_own_bucket() -> None:
    env = _store(FakeSession([FakeResponse()])).instance_env("slot-a")
    assert env == {
        "SUPABASE_URL": _URL,
        "SUPABASE_SERVICE_KEY": _KEY,
        "DELIVERABLE_STORAGE_BUCKET": "slot-a",
        "MEDIA_STORAGE_BUCKET": "slot-a",
    }


def test_bucket_name_is_the_slot_id() -> None:
    # A workspace wipe deletes every deliverables/ object in the instance's bucket,
    # so the name must be unique per slot.
    assert bucket_for_slot("slot-a") == "slot-a"
    assert bucket_for_slot("slot-a") != bucket_for_slot("slot-b")


# ── orchestrator ────────────────────────────────────────────────────────────────


def _providers() -> tuple[SupabaseProvider, RenderHostProvider, CloudflareDnsProvider]:
    return SupabaseProvider(), RenderHostProvider(), CloudflareDnsProvider()


def test_provision_creates_the_bucket_and_wires_the_env() -> None:
    db, host, dns = _providers()
    storage = FakeStorage()
    rec = provision_blank_instance(
        _cfg(), _slot(), db, host, dns, storage=storage  # type: ignore[arg-type]
    )
    assert storage.created == ["slot-a"]
    assert rec.storage_bucket == "slot-a"
    env = host.created_spec.env_vars  # type: ignore[union-attr]
    assert env["SUPABASE_URL"] == _URL
    assert env["SUPABASE_SERVICE_KEY"] == _KEY
    assert env["MEDIA_STORAGE_BUCKET"] == "slot-a"


def test_without_storage_nothing_changes() -> None:
    db, host, dns = _providers()
    rec = provision_blank_instance(_cfg(), _slot(), db, host, dns)  # type: ignore[arg-type]
    assert rec.storage_bucket is None
    env = host.created_spec.env_vars  # type: ignore[union-attr]
    assert "SUPABASE_URL" not in env and "SUPABASE_SERVICE_KEY" not in env


def test_bucket_failure_keeps_the_db_in_the_partial_and_creates_no_service() -> None:
    db, host, dns = _providers()
    with pytest.raises(ProvisioningError) as exc:
        provision_blank_instance(
            _cfg(), _slot(), db, host, dns, storage=FakeStorage("create_bucket")  # type: ignore[arg-type]
        )
    assert exc.value.step is ProvisioningStep.CREATE_BUCKET
    assert exc.value.partial is not None and exc.value.partial.db_ref == "ref123"
    assert host.calls == []


def test_reap_after_a_later_failure_deletes_the_bucket() -> None:
    db, host, dns = SupabaseProvider(), RenderHostProvider("wait_healthy"), CloudflareDnsProvider()
    storage = FakeStorage()
    with pytest.raises(ProvisioningError):
        provision_or_reap(_cfg(), _slot(), db, host, dns, storage=storage)  # type: ignore[arg-type]
    assert storage.deleted == ["slot-a"]
    assert db.deleted == ["ref123"]


def test_deprovision_derives_the_bucket_for_a_record_rebuilt_from_the_registry() -> None:
    db, host, dns = _providers()
    storage = FakeStorage()
    rec = InstanceRecord(slot_id="slot-z", db_provider="neon", db_ref="ref9")  # no storage_bucket
    deprovision_instance(rec, db, host, dns, storage=storage)  # type: ignore[arg-type]
    assert storage.deleted == ["slot-z"]
    assert db.deleted == ["ref9"]


def test_deprovision_keeps_going_when_the_bucket_delete_fails() -> None:
    db, host, dns = _providers()
    rec = InstanceRecord(slot_id="slot-z", db_provider="neon", db_ref="ref9")
    with pytest.raises(ProvisioningError):
        deprovision_instance(rec, db, host, dns, storage=FakeStorage("delete_bucket"))  # type: ignore[arg-type]
    assert db.deleted == ["ref9"]


# ── env wiring ──────────────────────────────────────────────────────────────────


def test_config_reads_the_storage_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from test_provisioning_env import _set_required

    _set_required(monkeypatch)
    monkeypatch.setenv("STORAGE_SUPABASE_URL", _URL)
    monkeypatch.setenv("STORAGE_SUPABASE_SERVICE_KEY", _KEY)
    cfg = provisioning_env.platform_config_from_env()
    assert cfg is not None
    store = provisioning_env.build_storage(cfg)
    assert isinstance(store, SupabaseStorageProvider)
    assert store.base_url == _URL


@pytest.mark.parametrize("missing", ["STORAGE_SUPABASE_URL", "STORAGE_SUPABASE_SERVICE_KEY"])
def test_no_storage_unless_both_are_set(
    monkeypatch: pytest.MonkeyPatch, missing: str, caplog: pytest.LogCaptureFixture
) -> None:
    from test_provisioning_env import _set_required

    _set_required(monkeypatch)
    monkeypatch.setenv("STORAGE_SUPABASE_URL", _URL)
    monkeypatch.setenv("STORAGE_SUPABASE_SERVICE_KEY", _KEY)
    monkeypatch.delenv(missing)
    cfg = provisioning_env.platform_config_from_env()
    assert cfg is not None  # storage is optional: provisioning still works
    assert provisioning_env.build_storage(cfg) is None
    assert "local disk only" in caplog.text


def test_refill_runner_passes_storage_to_the_refill(monkeypatch: pytest.MonkeyPatch) -> None:
    from test_provisioning_env import _set_required

    _set_required(monkeypatch)
    monkeypatch.setenv("STORAGE_SUPABASE_URL", _URL)
    monkeypatch.setenv("STORAGE_SUPABASE_SERVICE_KEY", _KEY)
    seen: dict[str, object] = {}

    def fake_refill(**kwargs: object) -> int:
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(provisioning_env, "refill_pool", fake_refill)

    class _Ctx:
        def __enter__(self) -> object:
            return object()

        def __exit__(self, *a: object) -> None:
            return None

    monkeypatch.setattr(
        provisioning_env,
        "RegistryService",
        lambda s: type("R", (), {"count_slots_for_shard": lambda *a: 0})(),
    )
    run = provisioning_env.refill_runner_from_env(lambda: _Ctx(), secret_store=None)  # type: ignore[arg-type]
    assert run is not None
    run(1)
    assert isinstance(seen["storage"], SupabaseStorageProvider)
