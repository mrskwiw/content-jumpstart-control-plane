"""Prod bootstrap — composes the app from env (secret store + gateways + writer_for)."""

from __future__ import annotations

from cryptography.fernet import Fernet
from fastapi import FastAPI

from controlplane.bootstrap import bootstrap, bootstrap_from_env


def _env(monkeypatch):
    monkeypatch.setenv("CONTROL_PLANE_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec")
    monkeypatch.setenv("STRIPE_CHECKOUT_SUCCESS_URL", "https://ok")
    monkeypatch.setenv("STRIPE_CHECKOUT_CANCEL_URL", "https://no")


def test_bootstrap_wires_all_capabilities(monkeypatch):
    _env(monkeypatch)
    app = FastAPI()
    bootstrap(app, database_url="sqlite://")

    st = app.state
    assert st.session_factory is not None
    assert callable(st.writer_for)
    assert st.stripe_gateway is not None  # keys set
    assert st.checkout_gateway is not None
    assert st.grant_credits is not None
    assert st.checkout_success_url == "https://ok"


def test_bootstrap_writer_for_uses_the_secret_store(monkeypatch):
    # writer_for resolves an instance's secret_ref through the encrypted store -> DSN.
    _env(monkeypatch)
    app = FastAPI()
    bootstrap(app, database_url="sqlite://")

    from types import SimpleNamespace

    from controlplane.secrets import EncryptedDbSecretStore

    # Seed a DSN into the same store the bootstrap built (same key + a fresh factory
    # over the same in-memory DB isn't shareable, so assert via a co-built store).
    store = EncryptedDbSecretStore.from_env(app.state.session_factory)
    store.put("secret://slot-x", "sqlite://")  # a resolvable DSN
    writer = app.state.writer_for(SimpleNamespace(id="i1", secret_ref="secret://slot-x"))
    assert writer is not None  # composed an InstanceWriter from the stored secret


def test_bootstrap_no_stripe_keys_degrades_to_none(monkeypatch):
    monkeypatch.setenv("CONTROL_PLANE_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    app = FastAPI()
    bootstrap(app, database_url="sqlite://")
    # No keys -> gateways None -> the billing endpoints 503 (still boots fine).
    assert app.state.stripe_gateway is None
    assert app.state.checkout_gateway is None


def test_bootstrap_from_env_noops_without_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    app = FastAPI()
    assert bootstrap_from_env(app) is False


def test_bootstrap_from_env_runs_with_database_url(monkeypatch):
    _env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    app = FastAPI()
    assert bootstrap_from_env(app) is True
    assert app.state.session_factory is not None


def test_bootstrap_stub_mode_uses_stub_gateways(monkeypatch):
    from controlplane.stripe_gateways import StubCheckoutGateway, StubWebhookGateway

    monkeypatch.setenv("CONTROL_PLANE_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("BILLING_STUB", "true")
    # No Stripe keys at all — stub mode still wires working gateways.
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    app = FastAPI()
    bootstrap(app, database_url="sqlite://")

    assert isinstance(app.state.stripe_gateway, StubWebhookGateway)
    assert isinstance(app.state.checkout_gateway, StubCheckoutGateway)


def test_bootstrap_seeds_plans(monkeypatch):
    # Live test caught this: tables were created but plans weren't seeded, so a claim
    # for "starter" 400'd with Unknown plan. Bootstrap must seed the canonical plans.
    _env(monkeypatch)
    app = FastAPI()
    bootstrap(app, database_url="sqlite://")

    from controlplane.models import Plan

    with app.state.session_factory() as s:
        assert s.get(Plan, "starter") is not None
        assert s.get(Plan, "agency") is not None


def test_bootstrap_wires_refill_and_admin_token(monkeypatch):
    # Provisioning creds set + fake providers ⇒ refill_runner wired; admin token passes through.
    _env(monkeypatch)
    for k, v in {
        "RENDER_API_KEY": "rk",
        "RENDER_WORKSPACE_ID": "tea",
        "RENDER_REPO": "https://github.com/acme/app",
        "NEON_API_KEY": "neon",
        "NEON_DB_ORG_SHARDS": "org1",
        "CLOUDFLARE_DNS_API_TOKEN": "cf",
        "CLOUDFLARE_ZONE_ID": "z",
        # Required too: a provisioned instance without an email transport refuses
        # to boot, so provisioning is not "configured" without one.
        "RESEND_API_KEY": "re_x",
        "EMAIL_FROM": "noreply@example.com",
        "CONTROL_PLANE_ADMIN_TOKEN": "admin-tok",
    }.items():
        monkeypatch.setenv(k, v)

    app = FastAPI()
    bootstrap(app, database_url="sqlite://")
    assert app.state.refill_runner is not None
    assert app.state.admin_token == "admin-tok"


def test_bootstrap_refill_none_without_provisioning_creds(monkeypatch):
    _env(monkeypatch)
    for k in ("RENDER_API_KEY", "RENDER_WORKSPACE_ID", "RENDER_REPO", "NEON_DB_ORG_SHARDS"):
        monkeypatch.delenv(k, raising=False)
    app = FastAPI()
    bootstrap(app, database_url="sqlite://")
    assert app.state.refill_runner is None  # /admin/refill will 503


def test_normalize_db_url():
    from controlplane.bootstrap import _normalize_db_url

    assert _normalize_db_url("postgres://u:p@h/db") == "postgresql://u:p@h/db"
    assert _normalize_db_url("postgresql://u:p@h/db") == "postgresql://u:p@h/db"
    assert _normalize_db_url("sqlite://") == "sqlite://"
