"""BILLING-01 — checkout endpoints with per-instance bearer-token auth."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.db import create_all
from controlplane.main import app, configure
from controlplane.models import OrgStatus, Plan
from controlplane.plans import seed_plans
from controlplane.registry import RegistryService


class FakeGateway:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def subscription_session(self, **kw: Any) -> str:
        self.calls.append("sub")
        return "https://checkout/sub"

    def payment_session(self, **kw: Any) -> str:
        self.calls.append("pay")
        return "https://checkout/pay"

    def update_subscription(self, **kw: Any) -> None:
        self.calls.append("update")


_GATEWAY = FakeGateway()


@pytest.fixture
def token_and_client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)
    with factory() as s:
        seed_plans(s)
        s.get(Plan, "starter").stripe_price_id_month = "price_m"
        s.commit()
        reg = RegistryService(s)
        org = reg.create_organization(
            name="Acme", billing_email="a@acme.com", stripe_customer_id="cus_1"
        )
        # Give the org a live subscription so change-plan works.
        reg.set_organization_billing(
            org.id, stripe_subscription_id="sub_1", status=OrgStatus.ACTIVE
        )
        token = reg.issue_control_plane_token(org.id)
    configure(
        app,
        session_factory=factory,
        writer_for=lambda _inst: None,  # type: ignore[arg-type,return-value]
        checkout_gateway=_GATEWAY,
        checkout_success_url="https://ok",
        checkout_cancel_url="https://no",
    )
    return token, TestClient(app)


def _hdr(token):
    return {"Authorization": f"Bearer {token}"}


def test_subscription_checkout_authed(token_and_client):
    token, client = token_and_client
    r = client.post("/checkout/subscription", json={"plan_id": "starter"}, headers=_hdr(token))
    assert r.status_code == 200, r.text
    assert r.json()["checkout_url"] == "https://checkout/sub"


def test_topup_checkout_authed(token_and_client):
    token, client = token_and_client
    r = client.post("/checkout/topup", json={"credits": 500}, headers=_hdr(token))
    assert r.status_code == 200
    assert r.json()["checkout_url"] == "https://checkout/pay"


def test_change_plan_authed(token_and_client):
    token, client = token_and_client
    r = client.post("/checkout/change-plan", json={"plan_id": "starter"}, headers=_hdr(token))
    assert r.status_code == 200
    assert r.json()["status"] == "plan_changed"


def test_missing_token_is_401(token_and_client):
    _, client = token_and_client
    r = client.post("/checkout/subscription", json={"plan_id": "starter"})
    assert r.status_code == 401


def test_bad_token_is_401(token_and_client):
    _, client = token_and_client
    r = client.post("/checkout/subscription", json={"plan_id": "starter"}, headers=_hdr("wrong"))
    assert r.status_code == 401


def test_unknown_plan_is_400(token_and_client):
    token, client = token_and_client
    r = client.post("/checkout/subscription", json={"plan_id": "nope"}, headers=_hdr(token))
    assert r.status_code == 400


def test_checkout_unconfigured_is_503(token_and_client):
    token, _ = token_and_client
    # Reconfigure with no checkout gateway.
    from controlplane.main import app as app2

    sf = app2.state.session_factory
    configure(app2, session_factory=sf, writer_for=lambda _i: None)  # type: ignore[arg-type,return-value]
    client = TestClient(app2)
    r = client.post("/checkout/topup", json={"credits": 10}, headers=_hdr(token))
    assert r.status_code == 503


# ── monthly only: the annual plan was dropped (owner, 2027-01-01) ────────────────


@pytest.mark.parametrize("path", ["/checkout/subscription", "/checkout/change-plan"])
def test_an_annual_request_is_refused_not_billed_monthly(token_and_client, path):
    # A client still sending annual=true must get a clear 422, never a monthly
    # charge it did not ask for (pydantic would otherwise drop the unknown field).
    token, client = token_and_client
    before = list(_GATEWAY.calls)
    r = client.post(path, json={"plan_id": "starter", "annual": True}, headers=_hdr(token))
    assert r.status_code == 422, r.text
    assert "annual" in r.text
    assert _GATEWAY.calls == before  # Stripe was never called
