"""S-01.1b — SupabaseProvider behavior (all HTTP mocked, no network)."""

from __future__ import annotations

import pytest
import requests
from conftest import FakeResponse, FakeSession

from provisioning import DatabaseProvider, DbProject, ProvisioningError, ProvisioningTimeout
from provisioning.errors import ProvisioningStep
from provisioning.supabase import SupabaseProvider


def _provider(session: FakeSession, **kw: object) -> SupabaseProvider:
    return SupabaseProvider(
        "tok",
        default_org_shard="org1",
        session=session,  # type: ignore[arg-type]
        sleep=lambda _s: None,
        **kw,  # type: ignore[arg-type]
    )


def test_satisfies_protocol() -> None:
    assert isinstance(_provider(FakeSession([FakeResponse()])), DatabaseProvider)


def test_create_project_success() -> None:
    session = FakeSession([FakeResponse(200, {"id": "ref123", "status": "COMING_UP"})])
    proj = _provider(session).create_project("slot-a", "us-west-1", "pw")
    assert isinstance(proj, DbProject)
    assert proj.ref == "ref123"
    assert proj.shard == "org1"
    method, url, kwargs = session.calls[0]
    assert method == "POST" and url.endswith("/projects")
    assert kwargs["json"]["organization_id"] == "org1"
    assert kwargs["json"]["db_pass"] == "pw"


def test_create_project_uses_explicit_shard() -> None:
    session = FakeSession([FakeResponse(200, {"id": "r", "status": "X"})])
    _provider(session).create_project("s", "us-west-1", "pw", shard="org7")
    assert session.calls[0][2]["json"]["organization_id"] == "org7"


def test_create_project_without_shard_raises() -> None:
    prov = SupabaseProvider("tok", session=FakeSession([]))  # type: ignore[arg-type]
    with pytest.raises(ProvisioningError) as ei:
        prov.create_project("s", "us-west-1", "pw")
    assert ei.value.step is ProvisioningStep.CREATE_DB


def test_create_project_http_error_raises() -> None:
    session = FakeSession([FakeResponse(500, text="boom")])
    with pytest.raises(ProvisioningError) as ei:
        _provider(session).create_project("s", "us-west-1", "pw")
    assert ei.value.step is ProvisioningStep.CREATE_DB
    assert "500" in str(ei.value)


def test_transport_error_wrapped() -> None:
    session = FakeSession([requests.ConnectionError("dns")])
    with pytest.raises(ProvisioningError) as ei:
        _provider(session).create_project("s", "us-west-1", "pw")
    assert isinstance(ei.value.cause, requests.ConnectionError)


def test_wait_ready_returns_when_healthy() -> None:
    session = FakeSession([FakeResponse(200, {"status": "ACTIVE_HEALTHY"})])
    _provider(session).wait_ready("ref123", timeout=100)  # no raise


def test_wait_ready_polls_until_healthy() -> None:
    session = FakeSession(
        [
            FakeResponse(200, {"status": "COMING_UP"}),
            FakeResponse(200, {"status": "ACTIVE_HEALTHY"}),
        ]
    )
    _provider(session).wait_ready("ref123", timeout=100)
    assert len(session.calls) == 2


def test_wait_ready_times_out() -> None:
    # clock jumps past the deadline on the second read; status never healthy.
    ticks = iter([0.0, 0.0, 999.0])
    session = FakeSession([FakeResponse(200, {"status": "COMING_UP"})])
    prov = _provider(session, clock=lambda: next(ticks))
    with pytest.raises(ProvisioningTimeout) as ei:
        prov.wait_ready("ref123", timeout=1)
    assert ei.value.step is ProvisioningStep.WAIT_DB


def test_apply_schema_success() -> None:
    session = FakeSession([FakeResponse(201, {})])
    _provider(session).apply_schema("ref123", "CREATE TABLE t();")
    method, url, kwargs = session.calls[0]
    assert method == "POST" and url.endswith("/database/query")
    assert kwargs["json"]["query"].startswith("CREATE TABLE")


def test_connection_string_format() -> None:
    prov = _provider(FakeSession([]), pooler_host="aws-1-us-west-1.pooler.supabase.com")
    dsn = prov.connection_string("ref123", "secretpw")
    assert dsn == (
        "postgresql://postgres.ref123:secretpw@aws-1-us-west-1.pooler.supabase.com:6543/postgres"
    )


def test_delete_project() -> None:
    session = FakeSession([FakeResponse(200, {})])
    _provider(session).delete_project("ref123")
    method, url, _ = session.calls[0]
    assert method == "DELETE" and url.endswith("/projects/ref123")
