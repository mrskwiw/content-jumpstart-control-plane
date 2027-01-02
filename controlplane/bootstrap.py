"""Production composition root — wire the control-plane app from the environment.

The one place that reads deploy config (DATABASE_URL, the Fernet master key, the
Stripe keys, the Checkout URLs) and injects the concrete implementations into the app
via :func:`~controlplane.main.configure`. Everything downstream stays on the injected
boundaries, so the whole system is testable without any of this.

Called from the app's startup hook when ``DATABASE_URL`` is set (prod); tests configure
the app themselves and this no-ops.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from controlplane.billing import grant_credits_for
from controlplane.db import create_all
from controlplane.main import configure
from controlplane.models import Instance
from controlplane.plans import seed_plans
from controlplane.provisioning_env import refill_runner_from_env
from controlplane.secrets import (
    EncryptedDbSecretStore,
    SecretStoreError,
    instance_writer_for,
)
from controlplane.stripe_gateways import (
    StubCheckoutGateway,
    StubWebhookGateway,
    billing_stub_enabled,
    checkout_gateway_from_env,
    webhook_gateway_from_env,
)


def _normalize_db_url(url: str) -> str:
    """Render (and some hosts) hand out ``postgres://`` — SQLAlchemy 2.0 needs
    ``postgresql://``. Normalize so the engine builds."""
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://") :]
    return url


def _secrets_engine(url: str, registry_engine: Engine) -> Engine:
    """A small pool of its own for secret reads (Codex on #372).

    Callers already hold a registry connection, often with an org locked, when they
    resolve a workspace's DSN. Sharing one pool would let a burst of them fill it and
    each wait on the others. In-memory SQLite (tests) lives in a single connection, so
    it has to share.
    """
    parsed = registry_engine.url
    if parsed.get_backend_name() == "sqlite" and parsed.database in (None, "", ":memory:"):
        return registry_engine
    return create_engine(url, future=True, pool_size=2, max_overflow=3)


@dataclass(frozen=True)
class Composition:
    """The env-built pieces every entrypoint needs (the app, and operator scripts).

    Extracted so a CLI can drive real provisioning/claiming through exactly the same
    wiring the served app uses — a script that rebuilt this by hand would be a second
    composition root, free to drift from the one that actually runs in production.
    """

    session_factory: Any
    store: Any
    writer_for: Callable[[Instance], Any]
    refill_runner: Callable[[int], int] | None


def compose(database_url: str) -> Composition:
    """Build the session factory, secret store, writer resolver, and refill runner.

    Requires the Fernet master key (``CONTROL_PLANE_SECRET_KEY``) via the secret store.
    ``refill_runner`` is None when the cloud provisioning credentials are absent.
    """
    engine = create_engine(_normalize_db_url(database_url), future=True)
    create_all(engine)  # tables (Alembic owns migrations in prod; this is a safety net)
    session_factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)

    # Seed the canonical plans (idempotent) so the fleet always has Starter/Freelancer/
    # Agency — a claim/checkout for a plan_id needs the row to exist.
    with session_factory() as session:
        seed_plans(session)

    secrets_engine = _secrets_engine(_normalize_db_url(database_url), engine)
    store = EncryptedDbSecretStore.from_env(
        sessionmaker(bind=secrets_engine, class_=Session, expire_on_commit=False, future=True)
    )

    def writer_for(instance: Instance):  # type: ignore[no-untyped-def]
        ref = instance.secret_ref
        if ref is None:
            raise SecretStoreError(f"instance {instance.id} has no secret_ref")
        return instance_writer_for(store, ref)

    # The refill runner provisions the warm pool; it needs the live cloud creds and
    # persists each slot's DSN into the same encrypted store claim reads from.
    return Composition(
        session_factory=session_factory,
        store=store,
        writer_for=writer_for,
        refill_runner=refill_runner_from_env(session_factory, store),
    )


def bootstrap(app: FastAPI, *, database_url: str) -> None:
    """Compose the app: DB session factory, secret-store-backed writer_for, gateways.

    Idempotent per app (safe to call once at startup). The Stripe capabilities degrade
    to 503 if their keys are unset (see :func:`configure`).
    """
    composed = compose(database_url)
    session_factory = composed.session_factory
    writer_for = composed.writer_for

    # BILLING_STUB swaps in no-Stripe gateways so the billing flow can be exercised
    # live without a Stripe account (webhook body IS the event; checkout returns stub
    # URLs). Otherwise the real SDK gateways are built from the Stripe env keys.
    if billing_stub_enabled():
        webhook_gw: Any = StubWebhookGateway()
        checkout_gw: Any = StubCheckoutGateway()
    else:
        webhook_gw = webhook_gateway_from_env()
        checkout_gw = checkout_gateway_from_env()

    # None (creds absent) ⇒ /admin/refill 503s. The admin token gates that endpoint.
    refill_runner = composed.refill_runner

    configure(
        app,
        session_factory=session_factory,
        writer_for=writer_for,
        stripe_gateway=webhook_gw,
        grant_credits=grant_credits_for(writer_for),
        checkout_gateway=checkout_gw,
        checkout_success_url=os.getenv("STRIPE_CHECKOUT_SUCCESS_URL", ""),
        checkout_cancel_url=os.getenv("STRIPE_CHECKOUT_CANCEL_URL", ""),
        refill_runner=refill_runner,
        admin_token=os.getenv("CONTROL_PLANE_ADMIN_TOKEN", ""),
    )


def bootstrap_from_env(app: FastAPI) -> bool:
    """Bootstrap from ``DATABASE_URL`` if set; return whether it ran.

    Returns False (no-op) when ``DATABASE_URL`` is unset — the signal that the app is
    being configured some other way (e.g. tests injecting their own fakes).
    """
    url = os.getenv("DATABASE_URL")
    if not url:
        return False
    bootstrap(app, database_url=url)
    return True
