"""S-01.1c — CloudflareDnsProvider behavior (all HTTP mocked, no network)."""

from __future__ import annotations

import pytest
from conftest import FakeResponse, FakeSession

from provisioning import DnsProvider, DnsRecord, ProvisioningError
from provisioning.cloudflare import CloudflareDnsProvider
from provisioning.errors import ProvisioningStep


def _provider(session: FakeSession) -> CloudflareDnsProvider:
    return CloudflareDnsProvider("tok", "zone1", session=session)  # type: ignore[arg-type]


def test_satisfies_protocol() -> None:
    assert isinstance(_provider(FakeSession([FakeResponse()])), DnsProvider)


def test_create_cname_success() -> None:
    session = FakeSession(
        [FakeResponse(200, {"success": True, "errors": [], "result": {"id": "rec_1"}})]
    )
    rec = _provider(session).create_cname("slot-a.app.x.com", "slot-a.onrender.com")
    assert isinstance(rec, DnsRecord)
    assert rec.record_id == "rec_1"
    assert rec.fqdn == "slot-a.app.x.com"
    payload = session.calls[0][2]["json"]
    assert payload["type"] == "CNAME"
    assert payload["content"] == "slot-a.onrender.com"
    # DNS-only so Render can run ACME validation and own the cert.
    assert payload["proxied"] is False


def test_create_cname_api_error_envelope() -> None:
    # HTTP 200 but success:false must still fail.
    session = FakeSession(
        [FakeResponse(200, {"success": False, "errors": [{"code": 81057, "message": "exists"}]})]
    )
    with pytest.raises(ProvisioningError) as ei:
        _provider(session).create_cname("slot-a.app.x.com", "slot-a.onrender.com")
    assert ei.value.step is ProvisioningStep.CREATE_DNS
    assert "cloudflare error" in str(ei.value)


def test_create_cname_http_error() -> None:
    session = FakeSession([FakeResponse(403, text="forbidden")])
    with pytest.raises(ProvisioningError) as ei:
        _provider(session).create_cname("slot-a.app.x.com", "slot-a.onrender.com")
    assert ei.value.step is ProvisioningStep.CREATE_DNS


def test_delete_record_success() -> None:
    session = FakeSession([FakeResponse(200, {"success": True, "result": {"id": "rec_1"}})])
    _provider(session).delete_record("rec_1")
    method, url, _ = session.calls[0]
    assert method == "DELETE" and url.endswith("/dns_records/rec_1")


def test_delete_record_api_error() -> None:
    session = FakeSession([FakeResponse(200, {"success": False, "errors": ["nope"]})])
    with pytest.raises(ProvisioningError) as ei:
        _provider(session).delete_record("rec_1")
    assert ei.value.step is ProvisioningStep.DELETE_DNS


def test_proxied_configurable() -> None:
    session = FakeSession([FakeResponse(200, {"success": True, "result": {"id": "rec_1"}})])
    prov = CloudflareDnsProvider("tok", "zone1", proxied=True, session=session)  # type: ignore[arg-type]
    prov.create_cname("slot-a.app.x.com", "slot-a.onrender.com")
    assert session.calls[0][2]["json"]["proxied"] is True
