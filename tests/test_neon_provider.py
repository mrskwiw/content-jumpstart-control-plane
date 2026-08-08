"""NeonProvider behavior (all HTTP mocked, no network, no real psycopg2)."""

from __future__ import annotations

from typing import Any

import pytest
import requests
from conftest import FakeResponse, FakeSession

from provisioning import DatabaseProvider, DbProject, ProvisioningError, ProvisioningTimeout
from provisioning.errors import ProvisioningStep
from provisioning.neon import NeonProvider

_URI = "postgresql://neondb_owner:pw@ep-x.us-west-2.aws.neon.tech/neondb"


class FakeCursor:
    def __init__(self, sink: list[str]) -> None:
        self._sink = sink

    def execute(self, sql: str) -> None:
        self._sink.append(sql)


class FakeConn:
    """Records what the schema step did, so tests assert on execute/commit/close."""

    def __init__(self, dsn: str, sink: dict[str, Any], fail_on_execute: bool = False) -> None:
        self.dsn = dsn
        self._sink = sink
        self._fail = fail_on_execute
        sink.setdefault("sql", [])
        sink["committed"] = False
        sink["closed"] = False

    def cursor(self) -> FakeCursor:
        if self._fail:
            raise RuntimeError("connection refused")
        return FakeCursor(self._sink["sql"])

    def commit(self) -> None:
        self._sink["committed"] = True

    def close(self) -> None:
        self._sink["closed"] = True


def _provider(session: FakeSession, **kw: Any) -> NeonProvider:
    return NeonProvider(
        "key",
        default_org_shard="org1",
        session=session,  # type: ignore[arg-type]
        sleep=lambda _s: None,
        **kw,
    )


def test_satisfies_protocol() -> None:
    assert isinstance(_provider(FakeSession([FakeResponse()])), DatabaseProvider)


# ── create_project ───────────────────────────────────────────────────────────


def test_create_project_success() -> None:
    session = FakeSession(
        [FakeResponse(201, {"project": {"id": "proj-1"}, "operations": [{"status": "running"}]})]
    )
    result = _provider(session).create_project("slot-a", "aws-us-west-2", "unused")

    assert result == DbProject(
        ref="proj-1", region="aws-us-west-2", status="creating", shard="org1"
    )
    method, url, kwargs = session.calls[0]
    assert (method, url) == ("POST", "https://console.neon.tech/api/v2/projects")
    # Neon nests the project under a "project" key and wants region_id/org_id.
    assert kwargs["json"] == {
        "project": {"name": "slot-a", "region_id": "aws-us-west-2", "org_id": "org1"}
    }


def test_create_project_uses_explicit_shard() -> None:
    session = FakeSession([FakeResponse(201, {"project": {"id": "p"}, "operations": []})])
    result = _provider(session).create_project("s", "aws-us-east-1", "unused", shard="org9")

    assert result.shard == "org9"
    assert session.calls[0][2]["json"]["project"]["org_id"] == "org9"


def test_create_project_without_shard_raises() -> None:
    provider = NeonProvider("key", session=FakeSession([FakeResponse()]))  # type: ignore[arg-type]
    with pytest.raises(ProvisioningError) as exc:
        provider.create_project("s", "aws-us-west-2", "unused")
    assert exc.value.step is ProvisioningStep.CREATE_DB


def test_create_project_without_id_raises() -> None:
    # A 2xx that somehow carries no project id must fail loudly, not return a blank ref
    # that every later step would then use.
    session = FakeSession([FakeResponse(201, {"project": {}})])
    with pytest.raises(ProvisioningError) as exc:
        _provider(session).create_project("s", "aws-us-west-2", "unused")
    assert exc.value.step is ProvisioningStep.CREATE_DB


def test_create_project_http_error_raises() -> None:
    session = FakeSession([FakeResponse(422, {"message": "bad region"}, text="bad region")])
    with pytest.raises(ProvisioningError):
        _provider(session).create_project("s", "nowhere", "unused")


def test_transport_error_wrapped() -> None:
    session = FakeSession([requests.ConnectionError("boom")])
    with pytest.raises(ProvisioningError):
        _provider(session).create_project("s", "aws-us-west-2", "unused")


def test_db_password_is_not_sent_to_neon() -> None:
    # Neon owns the credential; leaking a caller-generated password into the create
    # payload would imply it governs access when it does not.
    session = FakeSession([FakeResponse(201, {"project": {"id": "p"}, "operations": []})])
    _provider(session).create_project("s", "aws-us-west-2", "super-secret-pw")
    assert "super-secret-pw" not in str(session.calls[0][2])


# ── wait_ready ───────────────────────────────────────────────────────────────


def test_wait_ready_returns_when_no_pending_operations() -> None:
    session = FakeSession([FakeResponse(200, {"operations": [{"status": "finished"}]})])
    _provider(session).wait_ready("p", timeout=5)


def test_wait_ready_polls_until_finished() -> None:
    session = FakeSession(
        [
            FakeResponse(200, {"operations": [{"status": "running", "action": "create_branch"}]}),
            FakeResponse(200, {"operations": [{"status": "finished"}]}),
        ]
    )
    _provider(session).wait_ready("p", timeout=30)
    assert len(session.calls) == 2


def test_wait_ready_raises_immediately_on_failed_operation() -> None:
    # Terminal failure: waiting out the timeout cannot help, so fail fast.
    session = FakeSession(
        [FakeResponse(200, {"operations": [{"status": "failed", "action": "create_project"}]})]
    )
    with pytest.raises(ProvisioningError) as exc:
        _provider(session).wait_ready("p", timeout=300)
    assert exc.value.step is ProvisioningStep.WAIT_DB
    assert "create_project" in str(exc.value)


def test_wait_ready_times_out() -> None:
    clock = iter([0.0, 0.0, 99.0, 99.0])
    session = FakeSession([FakeResponse(200, {"operations": [{"status": "running"}]})])
    provider = _provider(session, clock=lambda: next(clock))
    with pytest.raises(ProvisioningTimeout):
        provider.wait_ready("p", timeout=10)


# ── apply_schema ─────────────────────────────────────────────────────────────


def test_apply_schema_executes_over_a_real_connection() -> None:
    # Neon has no SQL-over-HTTP endpoint, so the schema goes over psycopg2.
    sink: dict[str, Any] = {}
    session = FakeSession([FakeResponse(200, {"uri": _URI})])
    provider = _provider(session, connect=lambda dsn: FakeConn(dsn, sink))

    provider.apply_schema("p", "CREATE TABLE t (id int);")

    assert sink["sql"] == ["CREATE TABLE t (id int);"]
    assert sink["committed"] is True
    assert sink["closed"] is True


def test_apply_schema_wraps_driver_failure_and_closes() -> None:
    sink: dict[str, Any] = {}
    session = FakeSession([FakeResponse(200, {"uri": _URI})])
    provider = _provider(session, connect=lambda dsn: FakeConn(dsn, sink, fail_on_execute=True))

    with pytest.raises(ProvisioningError) as exc:
        provider.apply_schema("p", "SELECT 1;")

    assert exc.value.step is ProvisioningStep.APPLY_SCHEMA
    assert sink["closed"] is True  # connection released even on failure


def test_apply_schema_error_does_not_leak_the_dsn() -> None:
    # The DSN carries a live credential; it must never reach an error string.
    sink: dict[str, Any] = {}
    session = FakeSession([FakeResponse(200, {"uri": _URI})])
    provider = _provider(session, connect=lambda dsn: FakeConn(dsn, sink, fail_on_execute=True))

    with pytest.raises(ProvisioningError) as exc:
        provider.apply_schema("p", "SELECT 1;")

    assert "neondb_owner:pw" not in str(exc.value)


# ── connection_string ────────────────────────────────────────────────────────


def test_connection_string_is_fetched_from_neon() -> None:
    session = FakeSession([FakeResponse(200, {"uri": _URI})])
    dsn = _provider(session).connection_string("proj-1", "ignored")

    assert dsn == f"{_URI}?sslmode=require"
    method, url, kwargs = session.calls[0]
    assert (method, url) == (
        "GET",
        "https://console.neon.tech/api/v2/projects/proj-1/connection_uri",
    )
    assert kwargs["params"] == {
        "database_name": "neondb",
        "role_name": "neondb_owner",
        "pooled": "false",
    }


def test_connection_string_preserves_existing_sslmode() -> None:
    session = FakeSession([FakeResponse(200, {"uri": f"{_URI}?sslmode=verify-full"})])
    assert _provider(session).connection_string("p", "") == f"{_URI}?sslmode=verify-full"


def test_connection_string_appends_with_ampersand_when_query_present() -> None:
    session = FakeSession([FakeResponse(200, {"uri": f"{_URI}?options=x"})])
    assert _provider(session).connection_string("p", "").endswith("?options=x&sslmode=require")


def test_connection_string_pooled_opt_in() -> None:
    session = FakeSession([FakeResponse(200, {"uri": _URI})])
    _provider(session, pooled=True).connection_string("p", "")
    assert session.calls[0][2]["params"]["pooled"] == "true"


def test_connection_string_missing_uri_raises() -> None:
    session = FakeSession([FakeResponse(200, {})])
    with pytest.raises(ProvisioningError) as exc:
        _provider(session).connection_string("p", "")
    assert exc.value.step is ProvisioningStep.CONNECTION_STRING


# ── delete_project ───────────────────────────────────────────────────────────


def test_delete_project() -> None:
    session = FakeSession([FakeResponse(200, {})])
    _provider(session).delete_project("proj-1")
    method, url, _ = session.calls[0]
    assert (method, url) == ("DELETE", "https://console.neon.tech/api/v2/projects/proj-1")
