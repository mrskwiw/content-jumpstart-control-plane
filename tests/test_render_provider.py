"""S-01.1b — RenderHostProvider behavior (all HTTP mocked, no network)."""

from __future__ import annotations

import pytest
from conftest import FakeResponse, FakeSession

from provisioning import (
    CertStatus,
    HostProvider,
    HostService,
    ProvisioningError,
    ProvisioningTimeout,
    ServiceSpec,
)
from provisioning.errors import ProvisioningStep
from provisioning.render import RenderHostProvider


def _spec() -> ServiceSpec:
    return ServiceSpec(
        name="slot-a",
        repo="https://github.com/acme/app",
        branch="main",
        plan="starter",
        region="oregon",
        dockerfile_path="./Dockerfile",
        health_check_path="/health",
        env_vars={"DEBUG_MODE": "false", "DATABASE_URL": "postgresql://x"},
    )


def _provider(session: FakeSession) -> RenderHostProvider:
    return RenderHostProvider(
        "key",
        "ws_1",
        session=session,  # type: ignore[arg-type]
        sleep=lambda _s: None,
    )


def test_satisfies_protocol() -> None:
    assert isinstance(_provider(FakeSession([FakeResponse()])), HostProvider)


def test_create_service_success() -> None:
    session = FakeSession(
        [
            FakeResponse(
                201,
                {
                    "service": {
                        "id": "srv_1",
                        "dashboardUrl": "https://dashboard/srv_1",
                        "serviceDetails": {"url": "https://slot-a.onrender.com"},
                    },
                    "deployId": "dep_1",
                },
            )
        ]
    )
    svc = _provider(session).create_service(_spec())
    assert isinstance(svc, HostService)
    assert svc.service_id == "srv_1"
    assert svc.url == "https://slot-a.onrender.com"
    assert svc.dashboard_url == "https://dashboard/srv_1"
    payload = session.calls[0][2]["json"]
    assert payload["ownerId"] == "ws_1"
    assert payload["serviceDetails"]["env"] == "docker"
    keys = {e["key"] for e in payload["envVars"]}
    assert {"DEBUG_MODE", "DATABASE_URL"} <= keys


def test_create_service_http_error() -> None:
    session = FakeSession([FakeResponse(422, text="bad repo")])
    with pytest.raises(ProvisioningError) as ei:
        _provider(session).create_service(_spec())
    assert ei.value.step is ProvisioningStep.CREATE_SERVICE


def test_set_env_var() -> None:
    session = FakeSession([FakeResponse(200, {})])
    _provider(session).set_env_var("srv_1", "PLAN_ID", "starter")
    method, url, kwargs = session.calls[0]
    assert method == "PUT" and url.endswith("/services/srv_1/env-vars/PLAN_ID")
    assert kwargs["json"] == {"value": "starter"}


def test_trigger_deploy() -> None:
    session = FakeSession([FakeResponse(201, {})])
    _provider(session).trigger_deploy("srv_1")
    assert session.calls[0][0] == "POST"
    assert session.calls[0][1].endswith("/services/srv_1/deploys")


def test_wait_healthy_returns_on_live() -> None:
    session = FakeSession([FakeResponse(200, [{"deploy": {"status": "live"}}])])
    _provider(session).wait_healthy("srv_1", "/health", timeout=100)


def test_wait_healthy_polls_then_live() -> None:
    session = FakeSession(
        [
            FakeResponse(200, [{"deploy": {"status": "build_in_progress"}}]),
            FakeResponse(200, [{"deploy": {"status": "live"}}]),
        ]
    )
    _provider(session).wait_healthy("srv_1", "/health", timeout=100)
    assert len(session.calls) == 2


def test_wait_healthy_terminal_failure_raises() -> None:
    session = FakeSession([FakeResponse(200, [{"deploy": {"status": "build_failed"}}])])
    with pytest.raises(ProvisioningError) as ei:
        _provider(session).wait_healthy("srv_1", "/health", timeout=100)
    assert ei.value.step is ProvisioningStep.WAIT_HEALTHY
    assert "build_failed" in str(ei.value)


def test_wait_healthy_times_out() -> None:
    ticks = iter([0.0, 0.0, 999.0])
    session = FakeSession([FakeResponse(200, [{"deploy": {"status": "build_in_progress"}}])])
    prov = RenderHostProvider(
        "key", "ws_1", session=session, sleep=lambda _s: None, clock=lambda: next(ticks)  # type: ignore[arg-type]
    )
    with pytest.raises(ProvisioningTimeout):
        prov.wait_healthy("srv_1", "/health", timeout=1)


def test_delete_service() -> None:
    session = FakeSession([FakeResponse(200, {})])
    _provider(session).delete_service("srv_1")
    assert session.calls[0][0] == "DELETE"


def test_add_custom_domain_returns_status() -> None:
    session = FakeSession(
        [
            FakeResponse(
                201, {"id": "cd_1", "name": "slot-a.app.x.com", "verificationStatus": "unverified"}
            )
        ]
    )
    status = _provider(session).add_custom_domain("srv_1", "slot-a.app.x.com")
    assert status.fqdn == "slot-a.app.x.com"
    assert status.cert_status is CertStatus.VERIFYING
    assert session.calls[0][2]["json"] == {"name": "slot-a.app.x.com"}


def test_add_custom_domain_wrapped_envelope() -> None:
    session = FakeSession(
        [FakeResponse(201, {"customDomain": {"id": "cd_1", "name": "slot-a.app.x.com"}})]
    )
    status = _provider(session).add_custom_domain("srv_1", "slot-a.app.x.com")
    assert status.cert_status is CertStatus.PENDING  # no verificationStatus yet


def test_wait_cert_returns_when_verified() -> None:
    session = FakeSession(
        [
            FakeResponse(
                200,
                [{"customDomain": {"name": "slot-a.app.x.com", "verificationStatus": "verified"}}],
            )
        ]
    )
    _provider(session).wait_cert("srv_1", "slot-a.app.x.com", timeout=100)


def test_wait_cert_polls_then_verified() -> None:
    session = FakeSession(
        [
            FakeResponse(
                200,
                [
                    {
                        "customDomain": {
                            "name": "slot-a.app.x.com",
                            "verificationStatus": "unverified",
                        }
                    }
                ],
            ),
            FakeResponse(
                200,
                [{"customDomain": {"name": "slot-a.app.x.com", "verificationStatus": "verified"}}],
            ),
        ]
    )
    _provider(session).wait_cert("srv_1", "slot-a.app.x.com", timeout=100)
    assert len(session.calls) == 2


def test_wait_cert_times_out() -> None:
    ticks = iter([0.0, 0.0, 999.0])
    session = FakeSession(
        [
            FakeResponse(
                200,
                [
                    {
                        "customDomain": {
                            "name": "slot-a.app.x.com",
                            "verificationStatus": "unverified",
                        }
                    }
                ],
            )
        ]
    )
    prov = RenderHostProvider(
        "key", "ws_1", session=session, sleep=lambda _s: None, clock=lambda: next(ticks)  # type: ignore[arg-type]
    )
    with pytest.raises(ProvisioningTimeout) as ei:
        prov.wait_cert("srv_1", "slot-a.app.x.com", timeout=1)
    assert ei.value.step is ProvisioningStep.WAIT_CERT
