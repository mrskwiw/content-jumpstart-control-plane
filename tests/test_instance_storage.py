"""Per-instance buckets and scoped logins in a shared Supabase project (BUGS #344).

New tenants run on Neon, so they have no Supabase project of their own to keep
deliverable files in. The control plane gives each instance its own private
bucket in one platform project and its own Auth user confined to that bucket by
the project's storage policies. The service key never reaches an instance.
HTTP is faked throughout; ``scripts/verify_shared_storage.py`` proves the
isolation against the real project.
"""

from __future__ import annotations

from dataclasses import replace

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
from provisioning.errors import ProvisioningStep, ResourceNotCreated
from provisioning.interfaces import StorageProvider
from provisioning.storage import (
    STORAGE_ENV_KEYS,
    SupabaseStorageProvider,
    bucket_for_slot,
    check_public_key,
    storage_user_email,
    storage_user_id,
)

_URL = "https://platform.supabase.co"
_KEY = "service-role-SECRET"  # pragma: allowlist secret
_ANON = "sb_publishable_test"

_STORAGE_ENV = {
    "STORAGE_SUPABASE_URL": _URL,
    "STORAGE_SUPABASE_SERVICE_KEY": _KEY,
    "STORAGE_SUPABASE_ANON_KEY": _ANON,
}


def _store(session: FakeSession) -> SupabaseStorageProvider:
    return SupabaseStorageProvider(
        _URL + "/", _KEY, _ANON, session=session, sleep=lambda _s: None  # type: ignore[arg-type]
    )


class FakeStorage:
    """Records calls; can fail one of them.

    A failing create is a definite refusal (ResourceNotCreated) unless
    ``lost=True``, which models a lost response (timeout/5xx): it may exist.
    """

    def __init__(self, fail_at: str | None = None, *, lost: bool = False) -> None:
        self.fail_at = fail_at
        self.lost = lost
        self.calls: list[str] = []

    def _maybe_fail(self, name: str, step: ProvisioningStep) -> None:
        self.calls.append(name)
        if self.fail_at == name:
            if name.startswith("create_") and not self.lost:
                raise ResourceNotCreated(step, "forced refusal")
            raise ProvisioningError(step, "forced")

    def env_keys(self) -> frozenset[str]:
        return STORAGE_ENV_KEYS

    def create_bucket(self, name: str) -> None:
        self._maybe_fail(f"create_bucket:{name}", ProvisioningStep.CREATE_BUCKET)

    def delete_bucket(self, name: str) -> None:
        self._maybe_fail(f"delete_bucket:{name}", ProvisioningStep.DELETE_BUCKET)

    def create_instance_credentials(self, slot_id: str, bucket: str) -> dict[str, str]:
        self._maybe_fail(f"create_user:{slot_id}", ProvisioningStep.CREATE_STORAGE_USER)
        return {
            "SUPABASE_URL": _URL,
            "SUPABASE_ANON_KEY": _ANON,
            "SUPABASE_STORAGE_EMAIL": f"{slot_id}@x",
            "SUPABASE_STORAGE_PASSWORD": "pw",
            "DELIVERABLE_STORAGE_BUCKET": bucket,
            "MEDIA_STORAGE_BUCKET": bucket,
        }

    def delete_instance_credentials(self, slot_id: str) -> None:
        self._maybe_fail(f"delete_user:{slot_id}", ProvisioningStep.DELETE_STORAGE_USER)


# ── SupabaseStorageProvider: buckets ────────────────────────────────────────────


def test_satisfies_protocol() -> None:
    assert isinstance(_store(FakeSession([FakeResponse()])), StorageProvider)
    assert isinstance(FakeStorage(), StorageProvider)


def test_create_bucket_is_private_and_uses_the_service_key() -> None:
    session = FakeSession([FakeResponse(200, {"name": "slot-a"})])
    _store(session).create_bucket("slot-a")
    method, url, kwargs = session.calls[0]
    assert (method, url) == ("POST", f"{_URL}/storage/v1/bucket")
    assert kwargs["json"] == {"id": "slot-a", "name": "slot-a", "public": False}
    assert session.headers["Authorization"] == f"Bearer {_KEY}"
    assert session.headers["apikey"] == _KEY


@pytest.mark.parametrize("status", [400, 409])
def test_an_existing_bucket_is_refused_not_adopted(status: int) -> None:
    # Adopting it would let a later failure in this attempt reap someone's files.
    body = '{"statusCode":"409","error":"Duplicate","message":"The resource already exists"}'
    with pytest.raises(ResourceNotCreated) as exc:
        _store(FakeSession([FakeResponse(status, text=body)])).create_bucket("slot-a")
    assert exc.value.step is ProvisioningStep.CREATE_BUCKET


@pytest.mark.parametrize("status", [500, 503])
def test_a_create_server_error_is_ambiguous(status: int) -> None:
    # The bucket may exist: not a ResourceNotCreated, so the caller keeps its claim.
    with pytest.raises(ProvisioningError) as exc:
        _store(FakeSession([FakeResponse(status, text="oops")])).create_bucket("slot-a")
    assert not isinstance(exc.value, ResourceNotCreated)


def test_a_create_timeout_is_ambiguous() -> None:
    with pytest.raises(ProvisioningError) as exc:
        _store(FakeSession([requests.ReadTimeout("lost")])).create_instance_credentials("s", "s")
    assert not isinstance(exc.value, ResourceNotCreated)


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


def _listing(*entries: dict[str, object]) -> FakeResponse:
    return FakeResponse(200, list(entries))


def test_delete_bucket_deletes_every_object_then_the_bucket() -> None:
    session = FakeSession(
        [
            _listing({"name": "deliverables"}, {"name": "top.txt", "id": "1"}),  # root
            _listing({"name": "a.md", "id": "2"}, {"name": "c1"}),  # deliverables/
            _listing({"name": "b.md", "id": "3"}),  # deliverables/c1/
            FakeResponse(200, []),  # batch delete
            FakeResponse(200, {"message": "Successfully deleted"}),  # bucket
        ]
    )
    _store(session).delete_bucket("slot-a")
    method, url, kwargs = session.calls[3]
    assert (method, url) == ("DELETE", f"{_URL}/storage/v1/object/slot-a")
    assert sorted(kwargs["json"]["prefixes"]) == [
        "deliverables/a.md",
        "deliverables/c1/b.md",
        "top.txt",
    ]
    assert session.calls[4][:2] == ("DELETE", f"{_URL}/storage/v1/bucket/slot-a")
    assert all("/empty" not in url for _, url, _ in session.calls)  # queued, too slow


def test_delete_bucket_pages_a_large_folder() -> None:
    page = [{"name": f"f{i}", "id": str(i)} for i in range(1000)]
    session = FakeSession(
        [FakeResponse(200, page), _listing({"name": "last", "id": "x"})]
        + [FakeResponse(200, [])] * 11  # 1001 keys → 11 batches of ≤100
        + [FakeResponse(200, {})]
    )
    _store(session).delete_bucket("slot-a")
    assert session.calls[1][2]["json"]["offset"] == 1000
    deletes = [c for c in session.calls if c[0] == "DELETE" and c[1].endswith("/object/slot-a")]
    assert sum(len(c[2]["json"]["prefixes"]) for c in deletes) == 1001
    assert max(len(c[2]["json"]["prefixes"]) for c in deletes) == 100


@pytest.mark.parametrize(
    "missing", [FakeResponse(404), FakeResponse(400, text='{"error":"Bucket not found"}')]
)
def test_delete_missing_bucket_is_fine(missing: FakeResponse) -> None:
    session = FakeSession([missing, missing])
    _store(session).delete_bucket("slot-a")


_NOT_EMPTY = FakeResponse(
    400, text='{"statusCode":"409","error":"ResourceNotEmpty","message":"is not empty"}'
)


def test_delete_retries_a_bucket_that_still_holds_a_late_object() -> None:
    session = FakeSession([_listing(), _NOT_EMPTY, FakeResponse(200, {})])
    _store(session).delete_bucket("slot-a")
    assert [m for m, _, _ in session.calls] == ["POST", "DELETE", "DELETE"]


def test_delete_gives_up_when_the_bucket_never_empties() -> None:
    session = FakeSession([_listing()] + [_NOT_EMPTY] * 10)
    with pytest.raises(ProvisioningError) as exc:
        _store(session).delete_bucket("slot-a")
    assert exc.value.step is ProvisioningStep.DELETE_BUCKET
    assert len(session.calls) == 1 + 5  # the listing, then the first try + 4 retries


def test_other_delete_failures_are_not_retried() -> None:
    session = FakeSession([_listing(), FakeResponse(403, text="denied"), FakeResponse(200)])
    with pytest.raises(ProvisioningError):
        _store(session).delete_bucket("slot-a")
    assert len(session.calls) == 2


def test_a_failed_listing_raises() -> None:
    with pytest.raises(ProvisioningError) as exc:
        _store(FakeSession([FakeResponse(500, text="oops")])).delete_bucket("slot-a")
    assert exc.value.step is ProvisioningStep.DELETE_BUCKET


def test_a_failed_object_delete_raises() -> None:
    session = FakeSession([_listing({"name": "a", "id": "1"}), FakeResponse(500, text="oops")])
    with pytest.raises(ProvisioningError):
        _store(session).delete_bucket("slot-a")
    assert len(session.calls) == 2  # never reached the bucket delete


def test_bucket_name_is_the_slot_id() -> None:
    # A workspace wipe deletes every deliverables/ object in the instance's bucket,
    # so the name must be unique per slot.
    assert bucket_for_slot("slot-a") == "slot-a"
    assert bucket_for_slot("slot-a") != bucket_for_slot("slot-b")


# ── SupabaseStorageProvider: the scoped login ───────────────────────────────────


def test_create_credentials_makes_a_confined_user() -> None:
    session = FakeSession([FakeResponse(200, {"id": storage_user_id("slot-a")})])
    env = _store(session).create_instance_credentials("slot-a", "slot-a")
    method, url, kwargs = session.calls[0]
    assert (method, url) == ("POST", f"{_URL}/auth/v1/admin/users")
    body = kwargs["json"]
    assert body["id"] == storage_user_id("slot-a")
    assert body["email"] == storage_user_email("slot-a") == "slot-a@storage.invalid"
    assert body["email_confirm"] is True
    # app_metadata, never user_metadata: only the service role can write it.
    assert body["app_metadata"] == {"storage_bucket": "slot-a"}
    assert "user_metadata" not in body
    assert len(body["password"]) >= 40
    assert env == {
        "SUPABASE_URL": _URL,
        "SUPABASE_ANON_KEY": _ANON,
        "SUPABASE_STORAGE_EMAIL": "slot-a@storage.invalid",
        "SUPABASE_STORAGE_PASSWORD": body["password"],
        "DELIVERABLE_STORAGE_BUCKET": "slot-a",
        "MEDIA_STORAGE_BUCKET": "slot-a",
    }


def test_the_instance_never_gets_the_service_key() -> None:
    env = _store(FakeSession([FakeResponse(200, {})])).create_instance_credentials("s", "s")
    assert "SUPABASE_SERVICE_KEY" not in env
    assert _KEY not in env.values()


def test_passwords_differ_per_call() -> None:
    session = FakeSession([FakeResponse(200, {})])
    store = _store(session)
    a = store.create_instance_credentials("slot-a", "slot-a")["SUPABASE_STORAGE_PASSWORD"]
    b = store.create_instance_credentials("slot-b", "slot-b")["SUPABASE_STORAGE_PASSWORD"]
    assert a != b


def test_user_ids_are_stable_and_distinct() -> None:
    assert storage_user_id("slot-a") == storage_user_id("slot-a")
    assert storage_user_id("slot-a") != storage_user_id("slot-b")


@pytest.mark.parametrize(
    "conflict",
    [
        FakeResponse(
            422, text='{"code":422,"error_code":"email_exists","msg":"already been registered"}'
        ),
        FakeResponse(400, text='{"msg":"A user with this ID already exists"}'),
    ],
)
def test_an_existing_user_is_refused_not_reset(conflict: FakeResponse) -> None:
    session = FakeSession([conflict, FakeResponse(200, {})])
    with pytest.raises(ResourceNotCreated) as exc:
        _store(session).create_instance_credentials("slot-a", "slot-a")
    assert exc.value.step is ProvisioningStep.CREATE_STORAGE_USER
    assert len(session.calls) == 1  # no password reset of someone else's login


def test_a_failed_create_raises_without_the_password() -> None:
    session = FakeSession([FakeResponse(500, text="boom")])
    with pytest.raises(ProvisioningError) as exc:
        _store(session).create_instance_credentials("slot-a", "slot-a")
    assert exc.value.step is ProvisioningStep.CREATE_STORAGE_USER
    sent = session.calls[0][2]["json"]["password"]
    assert sent not in str(exc.value) and _KEY not in str(exc.value)


def test_delete_credentials() -> None:
    session = FakeSession([FakeResponse(200, {})])
    _store(session).delete_instance_credentials("slot-a")
    assert session.calls[0][:2] == (
        "DELETE",
        f"{_URL}/auth/v1/admin/users/{storage_user_id('slot-a')}",
    )


def test_delete_missing_credentials_is_fine() -> None:
    _store(FakeSession([FakeResponse(404, text="user_not_found")])).delete_instance_credentials(
        "slot-a"
    )


def test_delete_credentials_failure_raises() -> None:
    with pytest.raises(ProvisioningError) as exc:
        _store(FakeSession([FakeResponse(500, text="x")])).delete_instance_credentials("slot-a")
    assert exc.value.step is ProvisioningStep.DELETE_STORAGE_USER


# ── orchestrator ────────────────────────────────────────────────────────────────


def _providers() -> tuple[SupabaseProvider, RenderHostProvider, CloudflareDnsProvider]:
    return SupabaseProvider(), RenderHostProvider(), CloudflareDnsProvider()


def test_provision_creates_bucket_then_login_and_wires_the_env() -> None:
    db, host, dns = _providers()
    storage = FakeStorage()
    rec = provision_blank_instance(
        _cfg(), _slot(), db, host, dns, storage=storage  # type: ignore[arg-type]
    )
    assert storage.calls == ["create_bucket:slot-a", "create_user:slot-a"]
    assert rec.storage_bucket == "slot-a" and rec.storage_login_created is True
    env = host.created_spec.env_vars  # type: ignore[union-attr]
    assert env["SUPABASE_STORAGE_EMAIL"] == "slot-a@x"
    assert env["DELIVERABLE_STORAGE_BUCKET"] == "slot-a"
    assert "SUPABASE_SERVICE_KEY" not in env


def test_without_storage_nothing_changes() -> None:
    db, host, dns = _providers()
    rec = provision_blank_instance(_cfg(), _slot(), db, host, dns)  # type: ignore[arg-type]
    assert rec.storage_bucket is None
    env = host.created_spec.env_vars  # type: ignore[union-attr]
    assert not set(env) & STORAGE_ENV_KEYS


def test_bucket_failure_keeps_the_db_in_the_partial_and_creates_no_service() -> None:
    db, host, dns = _providers()
    with pytest.raises(ProvisioningError) as exc:
        provision_blank_instance(
            _cfg(), _slot(), db, host, dns, storage=FakeStorage("create_bucket:slot-a")  # type: ignore[arg-type]
        )
    assert exc.value.step is ProvisioningStep.CREATE_BUCKET
    assert exc.value.partial is not None and exc.value.partial.db_ref == "ref123"
    assert exc.value.partial.storage_bucket is None
    assert host.calls == []


@pytest.mark.parametrize("fail", ["create_bucket:slot-a", "create_user:slot-a"])
def test_a_lost_create_response_is_still_reaped(fail: str) -> None:
    # A timeout may have created it: keep the claim, so the reaper deletes it.
    db, host, dns = _providers()
    storage = FakeStorage(fail, lost=True)
    with pytest.raises(ProvisioningError):
        provision_or_reap(_cfg(), _slot(), db, host, dns, storage=storage)  # type: ignore[arg-type]
    assert "delete_bucket:slot-a" in storage.calls
    assert ("delete_user:slot-a" in storage.calls) is (fail == "create_user:slot-a")


def test_a_failed_reap_leaves_the_claims_it_could_not_clear() -> None:
    db, host, dns = SupabaseProvider(), RenderHostProvider("wait_healthy"), CloudflareDnsProvider()
    storage = FakeStorage("delete_bucket:slot-a")
    with pytest.raises(ProvisioningError) as exc:
        provision_or_reap(_cfg(), _slot(), db, host, dns, storage=storage)  # type: ignore[arg-type]
    partial = exc.value.partial
    assert partial is not None
    assert partial.storage_bucket == "slot-a"  # still there: kept for the retry
    assert partial.storage_login_created is False  # deleted: cleared


def test_a_refused_login_survives_the_rollback() -> None:
    # The slot's login already existed, so this attempt never created it: reap the
    # new bucket only, never the login it refused to adopt.
    db, host, dns = _providers()
    storage = FakeStorage("create_user:slot-a")
    with pytest.raises(ProvisioningError) as exc:
        provision_or_reap(_cfg(), _slot(), db, host, dns, storage=storage)  # type: ignore[arg-type]
    assert exc.value.step is ProvisioningStep.CREATE_STORAGE_USER
    assert exc.value.partial is not None
    assert exc.value.partial.storage_login_created is False
    assert storage.calls == ["create_bucket:slot-a", "create_user:slot-a", "delete_bucket:slot-a"]
    assert host.calls == []


def test_reap_after_a_later_failure_deletes_files_then_the_login() -> None:
    # Supabase can refuse to delete a user that still owns storage objects.
    db, host, dns = SupabaseProvider(), RenderHostProvider("wait_healthy"), CloudflareDnsProvider()
    storage = FakeStorage()
    with pytest.raises(ProvisioningError):
        provision_or_reap(_cfg(), _slot(), db, host, dns, storage=storage)  # type: ignore[arg-type]
    assert storage.calls[-2:] == ["delete_bucket:slot-a", "delete_user:slot-a"]
    assert db.deleted == ["ref123"]


def test_a_conflicting_bucket_is_never_reaped() -> None:
    # A duplicate attempt followed by the failure must leave the existing bucket alone.
    db, host, dns = _providers()
    storage = FakeStorage("create_bucket:slot-a")
    with pytest.raises(ProvisioningError):
        provision_or_reap(_cfg(), _slot(), db, host, dns, storage=storage)  # type: ignore[arg-type]
    assert storage.calls == ["create_bucket:slot-a"]  # no delete_bucket, no delete_user


def test_failure_before_the_bucket_step_never_touches_storage() -> None:
    # A partial from an attempt that failed before creating its bucket must not
    # empty one that shares the slot's name (e.g. from an earlier attempt).
    db, host, dns = SupabaseProvider("wait_ready"), RenderHostProvider(), CloudflareDnsProvider()
    storage = FakeStorage()
    with pytest.raises(ProvisioningError):
        provision_or_reap(_cfg(), _slot(), db, host, dns, storage=storage)  # type: ignore[arg-type]
    assert storage.calls == []


def test_deprovision_deletes_the_named_bucket_then_revokes_the_login() -> None:
    db, host, dns = _providers()
    storage = FakeStorage()
    rec = InstanceRecord(
        slot_id="slot-z",
        db_provider="neon",
        db_ref="ref9",
        storage_bucket="slot-z",
        storage_login_created=True,
    )
    deprovision_instance(rec, db, host, dns, storage=storage)  # type: ignore[arg-type]
    assert storage.calls == ["delete_bucket:slot-z", "delete_user:slot-z"]
    assert db.deleted == ["ref9"]


@pytest.mark.parametrize("fail", ["delete_user:slot-z", "delete_bucket:slot-z"])
def test_deprovision_keeps_going_when_storage_teardown_fails(fail: str) -> None:
    db, host, dns = _providers()
    storage = FakeStorage(fail)
    rec = InstanceRecord(
        slot_id="slot-z",
        db_provider="neon",
        db_ref="ref9",
        storage_bucket="slot-z",
        storage_login_created=True,
    )
    with pytest.raises(ProvisioningError):
        deprovision_instance(rec, db, host, dns, storage=storage)  # type: ignore[arg-type]
    # Either failure still attempts the other: files go, and the login is revoked.
    assert storage.calls == ["delete_bucket:slot-z", "delete_user:slot-z"]
    assert db.deleted == ["ref9"]


def test_a_registry_row_reaps_only_the_storage_it_records() -> None:
    from controlplane.lifecycle import _record_from_instance
    from controlplane.models import Instance

    inst = Instance(
        id="slot-q",
        db_provider="neon",
        subdomain_fqdn="slot-q.example.com",
        storage_bucket="slot-q",
        storage_login_created=True,
    )
    rec = _record_from_instance(inst)
    assert rec.storage_bucket == "slot-q" and rec.storage_login_created is True


def test_a_row_without_recorded_storage_never_reaps_it() -> None:
    # A FAILED row refused because the slot's bucket existed, or a slot provisioned
    # before shared storage was enabled (render_service_id set, no storage
    # recorded): neither may touch a bucket or login it never created.
    from controlplane.lifecycle import _record_from_instance
    from controlplane.models import Instance

    inst = Instance(
        id="slot-q",
        db_provider="neon",
        subdomain_fqdn="slot-q.example.com",
        render_service_id="srv-1",
    )
    rec = _record_from_instance(inst)
    assert rec.storage_bucket is None and rec.storage_login_created is False
    db, host, dns = _providers()
    storage = FakeStorage()
    deprovision_instance(rec, db, host, dns, storage=storage)  # type: ignore[arg-type]
    assert storage.calls == []


@pytest.mark.parametrize(
    "key", ["DELIVERABLE_STORAGE_BUCKET", "SUPABASE_SERVICE_KEY", "SUPABASE_STORAGE_PASSWORD"]
)
def test_extra_env_may_not_touch_storage_keys(key: str) -> None:
    db, host, dns = _providers()
    cfg = replace(_cfg(), extra_env={key: "shared"})
    with pytest.raises(ProvisioningError) as exc:
        provision_blank_instance(cfg, _slot(), db, host, dns, storage=FakeStorage())  # type: ignore[arg-type]
    assert key in str(exc.value)
    assert db.calls == [] and host.calls == []  # refused before anything was created


# ── the instance-facing key must be public ──────────────────────────────────────


def _jwt(role: str) -> str:
    import base64
    import json

    def seg(d: dict[str, str]) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")

    return f"{seg({'alg': 'HS256'})}.{seg({'role': role, 'iss': 'supabase'})}.sig"


@pytest.mark.parametrize("key", ["sb_publishable_abc", _jwt("anon")])
def test_public_keys_are_accepted(key: str) -> None:
    check_public_key(key, _KEY)


@pytest.mark.parametrize(
    "key,why",
    [
        (_KEY, "is the service key"),
        ("sb_secret_abc", "secret key"),
        (_jwt("service_role"), "role 'service_role'"),
        ("not-a-key", "role None"),
        ("a.%%%.c", "role None"),
    ],
)
def test_a_privileged_or_unknown_instance_key_is_refused(key: str, why: str) -> None:
    with pytest.raises(ValueError, match=why):
        check_public_key(key, _KEY)


def test_the_provider_refuses_the_service_key_as_the_anon_key() -> None:
    with pytest.raises(ValueError, match="service key"):
        SupabaseStorageProvider(_URL, _KEY, _KEY)


# ── env wiring ──────────────────────────────────────────────────────────────────


def _set_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    from test_provisioning_env import _set_required

    _set_required(monkeypatch)
    for k, v in _STORAGE_ENV.items():
        monkeypatch.setenv(k, v)


def test_config_reads_the_storage_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_storage(monkeypatch)
    cfg = provisioning_env.platform_config_from_env()
    assert cfg is not None
    store = provisioning_env.build_storage(cfg)
    assert isinstance(store, SupabaseStorageProvider)
    assert store.base_url == _URL and store.anon_key == _ANON


def test_no_storage_when_none_is_set(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _set_storage(monkeypatch)
    for k in _STORAGE_ENV:
        monkeypatch.delenv(k)
    cfg = provisioning_env.platform_config_from_env()
    assert cfg is not None  # storage is optional: provisioning still works
    assert provisioning_env.build_storage(cfg) is None
    assert "local disk only" in caplog.text


def test_a_bad_storage_config_disables_refill_not_the_app(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Checkout, claims and billing webhooks must stay up; only refill stops (503).
    _set_storage(monkeypatch)
    monkeypatch.setenv("STORAGE_SUPABASE_ANON_KEY", _KEY)  # the service key, by mistake
    runner = provisioning_env.refill_runner_from_env(lambda: None, secret_store=None)  # type: ignore[arg-type]
    assert runner is None
    assert "refill disabled" in caplog.text


@pytest.mark.parametrize("missing", sorted(_STORAGE_ENV))
def test_partial_storage_config_refuses(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    _set_storage(monkeypatch)
    monkeypatch.delenv(missing)
    cfg = provisioning_env.platform_config_from_env()
    assert cfg is not None
    with pytest.raises(ValueError, match="set together"):
        provisioning_env.build_storage(cfg)


def test_refill_runner_passes_storage_to_the_refill(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_storage(monkeypatch)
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
