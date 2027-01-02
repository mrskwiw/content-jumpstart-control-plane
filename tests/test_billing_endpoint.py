"""BILLING-01 — POST /webhooks/stripe endpoint (composes BillingService over the app)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.billing import StripeSignatureError
from controlplane.db import create_all
from controlplane.main import app, configure
from controlplane.models import Plan
from controlplane.plans import seed_plans
from controlplane.registry import RegistryService
from provisioning.types import CertStatus, InstanceRecord

_EVENT = {"id": "evt_1", "type": "invoice.paid", "data": {"object": {"customer": "cus_123"}}}


class FakeGateway:
    def __init__(self, event: dict[str, Any] | None, *, raise_sig: bool = False) -> None:
        self.event = event
        self.raise_sig = raise_sig

    def construct_event(self, payload: bytes, sig_header: str) -> dict[str, Any]:
        if self.raise_sig:
            raise StripeSignatureError("bad signature")
        assert self.event is not None
        return self.event

    def list_subscriptions(self, customer_id: str) -> list[dict[str, Any]] | None:
        return None


class RecordingGrant:
    def __init__(self) -> None:
        self.calls: list[int] = []

    def __call__(self, instance, amount, source, expires_at, *, key="") -> str:  # type: ignore[no-untyped-def]
        self.calls.append(amount)
        return "lot"


def _seed_org_instance(factory) -> None:  # type: ignore[no-untyped-def]
    with factory() as s:
        seed_plans(s)
        s.get(Plan, "starter").stripe_price_id_month = "price_starter"
        s.commit()
        reg = RegistryService(s)
        org = reg.create_organization(
            name="Acme", billing_email="a@acme.com", plan_id="starter", stripe_customer_id="cus_123"
        )
        reg.create_pool_instance(
            db_provider="supabase", db_org_shard="o1", subdomain_fqdn="a.app", slot_id="slot-a"
        )
        reg.record_provisioned(
            "slot-a",
            InstanceRecord(
                slot_id="slot-a",
                db_provider="supabase",
                db_ref="r",
                db_region="us-west-1",
                db_connection_string="postgresql://x",
                render_service_id="srv",
                render_service_url="https://slot-a.onrender.com",
                subdomain_fqdn="a.app",
                cert_status=CertStatus.ISSUED,
            ),
            secret_ref="secret://slot-a",
        )
        reg.claim("slot-a", org.id)


@pytest.fixture
def factory():  # type: ignore[no-untyped-def]
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    create_all(engine)
    f = sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)
    _seed_org_instance(f)
    return f


def _client(factory, gateway, grant):  # type: ignore[no-untyped-def]
    configure(
        app,
        session_factory=factory,
        writer_for=lambda _inst: None,  # type: ignore[arg-type,return-value]
        stripe_gateway=gateway,
        grant_credits=grant,
    )
    return TestClient(app)


def test_webhook_applies_event(factory):
    grant = RecordingGrant()
    client = _client(factory, FakeGateway(_EVENT), grant)

    resp = client.post("/webhooks/stripe", content=b"{}", headers={"Stripe-Signature": "sig"})

    assert resp.status_code == 200
    assert resp.json()["status"] == "granted"
    assert grant.calls == [1000]  # Starter allowance granted once


def test_webhook_bad_signature_is_400(factory):
    client = _client(factory, FakeGateway(None, raise_sig=True), RecordingGrant())
    resp = client.post("/webhooks/stripe", content=b"{}", headers={"Stripe-Signature": "bad"})
    assert resp.status_code == 400


def test_webhook_503_when_billing_unconfigured(factory):
    # gateway/grant left None -> billing not configured.
    configure(app, session_factory=factory, writer_for=lambda _inst: None)  # type: ignore[arg-type,return-value]
    client = TestClient(app)
    resp = client.post("/webhooks/stripe", content=b"{}", headers={"Stripe-Signature": "s"})
    assert resp.status_code == 503


def test_a_subscription_reaches_the_workspace_through_the_webhook(factory):
    # BUGS #372: the live route must wire the instance sync, not just the registry.
    applied: list[dict[str, str]] = []

    class Writer:
        def apply_billing_state(self, values):  # type: ignore[no-untyped-def]
            applied.append(values)

    event = {
        "id": "evt_sub",
        "type": "customer.subscription.created",
        "created": 1_767_225_600,
        "data": {
            "object": {
                "id": "sub_1",
                "customer": "cus_123",
                "status": "active",
                "items": {"data": [{"price": {"id": "price_starter"}}]},
            }
        },
    }
    configure(
        app,
        session_factory=factory,
        writer_for=lambda _inst: Writer(),  # type: ignore[arg-type,return-value]
        stripe_gateway=FakeGateway(event),
        grant_credits=RecordingGrant(),
    )
    resp = TestClient(app).post(
        "/webhooks/stripe", content=b"{}", headers={"Stripe-Signature": "s"}
    )
    assert resp.status_code == 200
    assert applied and applied[0]["account_state"] == "active"


def test_a_slow_webhook_does_not_hold_up_other_requests(factory):
    # Stripe and workspace calls block, so they must not run on the event loop.
    on_loop: list[bool] = []

    class Probe(FakeGateway):
        def construct_event(self, payload: bytes, sig_header: str) -> dict[str, Any]:
            try:
                asyncio.get_running_loop()
                on_loop.append(True)
            except RuntimeError:
                on_loop.append(False)
            return super().construct_event(payload, sig_header)

    client = _client(factory, Probe(_EVENT), RecordingGrant())
    resp = client.post("/webhooks/stripe", content=b"{}", headers={"Stripe-Signature": "sig"})
    assert resp.status_code == 200
    assert on_loop == [False]
