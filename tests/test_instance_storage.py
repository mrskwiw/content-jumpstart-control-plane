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
    return SupabaseStorageProvider(
        _URL + "/", _KEY, session=session, sleep=lambda _s: None  # type: ignore[arg-type]
    )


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
        return {
            "SUPABASE_URL": _URL,
            "SUPABASE_SERVICE_KEY": _KEY,
            "DELIVERABLE_STORAGE_BUCKET": slot_id,
            "MEDIA_STORAGE_BUCKET": slot_id,
        }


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


_NOT_EMPTY = FakeResponse(
    409, text='{"error":"InvalidRequest","message":"The bucket you tried to delete is not empty"}'
)


def test_delete_waits_for_the_queued_empty_to_finish() -> None:
    session = FakeSession([FakeResponse(200), _NOT_EMPTY, _NOT_EMPTY, FakeResponse(200)])
    _store(session).delete_bucket("slot-a")
    assert [m for m, _, _ in session.calls] == ["POST", "DELETE", "DELETE", "DELETE"]


def test_delete_gives_up_when_the_bucket_never_empties() -> None:
    session = FakeSession([FakeResponse(200)] + [_NOT_EMPTY] * 20)
    with pytest.raises(ProvisioningError) as exc:
        _store(session).delete_bucket("slot-a")
    assert exc.value.step is ProvisioningStep.DELETE_BUCKET
    assert len(session.calls) == 1 + 8  # the empty, then the first try + 7 retries


def test_other_delete_failures_are_not_retried() -> None:
    session = FakeSession([FakeResponse(200), FakeResponse(403, text="denied"), FakeResponse(200)])
    with pytest.raises(ProvisioningError):
        _store(session).delete_bucket("slot-a")
    assert len(session.calls) == 2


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


def test_failure_before_the_bucket_step_never_touches_a_bucket() -> None:
    # A partial from an attempt that failed before creating its bucket must not
    # empty one that shares the slot's name (e.g. from an earlier attempt).
    db, host, dns = SupabaseProvider("wait_ready"), RenderHostProvider(), CloudflareDnsProvider()
    storage = FakeStorage()
    with pytest.raises(ProvisioningError):
        provision_or_reap(_cfg(), _slot(), db, host, dns, storage=storage)  # type: ignore[arg-type]
    assert storage.created == [] and storage.deleted == []


def test_deprovision_deletes_the_named_bucket() -> None:
    db, host, dns = _providers()
    storage = FakeStorage()
    rec = InstanceRecord(
        slot_id="slot-z", db_provider="neon", db_ref="ref9", storage_bucket="slot-z"
    )
    deprovision_instance(rec, db, host, dns, storage=storage)  # type: ignore[arg-type]
    assert storage.deleted == ["slot-z"]
    assert db.deleted == ["ref9"]


def test_registry_rebuilt_record_names_the_slots_bucket() -> None:
    from controlplane.lifecycle import _record_from_instance
    from controlplane.models import Instance

    inst = Instance(id="slot-q", db_provider="neon", subdomain_fqdn="slot-q.example.com")
    assert _record_from_instance(inst).storage_bucket == "slot-q"


def test_extra_env_may_not_redirect_the_bucket() -> None:
    from dataclasses import replace

    db, host, dns = _providers()
    cfg = replace(_cfg(), extra_env={"DELIVERABLE_STORAGE_BUCKET": "shared"})
    with pytest.raises(ProvisioningError) as exc:
        provision_blank_instance(cfg, _slot(), db, host, dns, storage=FakeStorage())  # type: ignore[arg-type]
    assert "DELIVERABLE_STORAGE_BUCKET" in str(exc.value)
    assert db.calls == [] and host.calls == []  # refused before anything was created


def test_deprovision_keeps_going_when_the_bucket_delete_fails() -> None:
    db, host, dns = _providers()
    rec = InstanceRecord(
        slot_id="slot-z", db_provider="neon", db_ref="ref9", storage_bucket="slot-z"
    )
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


def test_no_storage_when_neither_is_set(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from test_provisioning_env import _set_required

    _set_required(monkeypatch)
    monkeypatch.delenv("STORAGE_SUPABASE_URL", raising=False)
    monkeypatch.delenv("STORAGE_SUPABASE_SERVICE_KEY", raising=False)
    cfg = provisioning_env.platform_config_from_env()
    assert cfg is not None  # storage is optional: provisioning still works
    assert provisioning_env.build_storage(cfg) is None
    assert "local disk only" in caplog.text


@pytest.mark.parametrize("missing", ["STORAGE_SUPABASE_URL", "STORAGE_SUPABASE_SERVICE_KEY"])
def test_half_configured_storage_refuses(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    from test_provisioning_env import _set_required

    _set_required(monkeypatch)
    monkeypatch.setenv("STORAGE_SUPABASE_URL", _URL)
    monkeypatch.setenv("STORAGE_SUPABASE_SERVICE_KEY", _KEY)
    monkeypatch.delenv(missing)
    cfg = provisioning_env.platform_config_from_env()
    assert cfg is not None
    with pytest.raises(ValueError, match="set together"):
        provisioning_env.build_storage(cfg)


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
