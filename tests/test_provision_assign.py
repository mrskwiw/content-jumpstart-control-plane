"""provision-one-and-assign CLI: double-spend guards, failure paths, idle warning.

Everything is driven through a real in-memory registry with a FAKE refill runner, so
the ordering guarantees (claim before provision, never provision twice) are asserted
against actual DB state — no cloud, no network, no spend.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.db import create_all
from controlplane.models import InstanceState
from controlplane.plans import seed_plans
from controlplane.provision_assign import (
    AssignResult,
    ProvisionAssignError,
    default_idempotency_key,
    preview,
    provision_and_assign,
)
from controlplane.registry import RegistryService
from provisioning.types import CertStatus, InstanceRecord


@pytest.fixture
def session_factory() -> Iterator[Any]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)
    with factory() as s:
        seed_plans(s)
    yield factory


class FakeWriter:
    """Minimal InstanceWriter stand-in — claim only needs these to succeed."""

    def __init__(self) -> None:
        self.config: dict[str, str] = {}
        self.grants: list[dict[str, Any]] = []

    def seed_admin(self, **kw: Any) -> str:
        return "user-1"

    def set_instance_config(self, key: str, value: str) -> None:
        self.config[key] = value

    def grant_credits(self, **kw: Any) -> str:
        self.grants.append(kw)
        return "lot-1"


def _writer_for(_inst: Any) -> FakeWriter:
    return FakeWriter()


def _add_available_slot(factory: Any, slot_id: str = "slot-a") -> None:
    """Put one genuinely claimable slot in the registry."""
    with factory() as s:
        reg = RegistryService(s)
        inst = reg.create_pool_instance(
            db_provider="neon",
            db_org_shard="org1",
            subdomain_fqdn=f"{slot_id}.app.cj.com",
            slot_id=slot_id,
        )
        reg.record_provisioned(
            inst.id,
            InstanceRecord(
                slot_id=slot_id,
                db_provider="neon",
                db_ref="ref-1",
                render_service_url=f"https://{slot_id}.app.cj.com",
                subdomain_fqdn=f"{slot_id}.app.cj.com",
                cert_status=CertStatus.ISSUED,
            ),
            secret_ref=f"secret://{slot_id}/dsn",
        )


def _assign(factory: Any, runner: Any, **kw: Any) -> AssignResult:
    base = dict(
        session_factory=factory,
        writer_for=_writer_for,
        refill_runner=runner,
        org_name="Acme",
        admin_email="admin@acme.com",
        plan_id="starter",
        idempotency_key="key-1",
    )
    base.update(kw)
    return provision_and_assign(**base)  # type: ignore[arg-type]


# ── the double-spend guards ──────────────────────────────────────────────────


def test_existing_available_slot_is_claimed_without_provisioning(session_factory):
    # The core cost guard: never create a billable service when one is already free.
    _add_available_slot(session_factory)
    calls: list[int] = []

    result = _assign(session_factory, lambda n: calls.append(n) or 1)

    assert calls == [], "refill must not be called when a slot is already available"
    assert result.slots_provisioned == 0
    assert result.reused_existing is True


def test_replayed_key_provisions_nothing_the_second_time(session_factory):
    # Re-running for a customer who already has an instance must be free. Provisioning
    # first would burn a second ~$7/mo service before discovering the replay.
    _add_available_slot(session_factory)
    first = _assign(session_factory, lambda n: 1)

    calls: list[int] = []
    second = _assign(session_factory, lambda n: calls.append(n) or 1)

    assert calls == []
    assert second.slots_provisioned == 0
    assert second.workspace_url == first.workspace_url
    # The temp password is issued exactly once; a replay must not reissue it.
    assert first.temp_password is not None
    assert second.temp_password is None


def test_provisions_exactly_one_when_pool_is_empty(session_factory):
    calls: list[int] = []

    def runner(n: int) -> int:
        calls.append(n)
        _add_available_slot(session_factory)  # simulate the slot appearing
        return 1

    result = _assign(session_factory, runner)

    assert calls == [1], "must request exactly one slot, never a larger pool"
    assert result.slots_provisioned == 1
    assert result.reused_existing is False


def test_pool_is_left_at_zero(session_factory):
    def runner(n: int) -> int:
        _add_available_slot(session_factory)
        return 1

    result = _assign(session_factory, runner)

    assert result.idle_slots_remaining == 0
    with session_factory() as s:
        assert RegistryService(s).count_slots((InstanceState.AVAILABLE,)) == 0


def test_leftover_available_slot_is_reported_as_idle_spend(session_factory):
    # Two slots exist but only one is claimed — the remainder is billing, so it must
    # surface rather than quietly accumulate.
    _add_available_slot(session_factory, "slot-a")
    _add_available_slot(session_factory, "slot-b")

    result = _assign(session_factory, lambda n: 1)

    assert result.idle_slots_remaining == 1


# ── failure paths ────────────────────────────────────────────────────────────


def test_unconfigured_provisioning_raises_with_the_missing_vars(session_factory):
    with pytest.raises(ProvisionAssignError) as exc:
        _assign(session_factory, None)
    assert "NEON_API_KEY" in str(exc.value)


def test_refill_adding_nothing_raises(session_factory):
    with pytest.raises(ProvisionAssignError) as exc:
        _assign(session_factory, lambda n: 0)
    assert "no slot" in str(exc.value).lower()


def test_provisioned_but_unclaimable_does_not_provision_again(session_factory):
    # A slot stuck in PROVISIONING counts toward the pool but cannot be claimed. The
    # script must stop, not spin up another billable service.
    calls: list[int] = []

    def runner(n: int) -> int:
        calls.append(n)
        return 1  # claims it added one, but nothing became AVAILABLE

    with pytest.raises(ProvisionAssignError) as exc:
        _assign(session_factory, runner)

    assert calls == [1], "must not retry provisioning after an unclaimable result"
    assert "billing" in str(exc.value).lower()


# ── trial + key derivation ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "trial,expected_state", [(True, "trial"), (False, "active")], ids=["trial", "paid"]
)
def test_trial_flag_reaches_the_instance_config(session_factory, trial, expected_state):
    _add_available_slot(session_factory)
    writer = FakeWriter()

    _assign(session_factory, lambda n: 1, writer_for=lambda _i: writer, trial=trial)

    assert writer.config["account_state"] == expected_state
    if trial:
        # The trial grant is what makes the account usable before any payment.
        assert writer.grants and writer.grants[0]["source"] == "trial"


def test_default_idempotency_key_is_stable_and_case_insensitive():
    assert default_idempotency_key("A@B.com", "starter") == default_idempotency_key(
        "a@b.com", "starter"
    )
    assert default_idempotency_key("a@b.com", "starter") != default_idempotency_key(
        "a@b.com", "agency"
    )


# ── dry run ──────────────────────────────────────────────────────────────────


def test_preview_spends_nothing_and_reports_state(session_factory):
    _add_available_slot(session_factory)
    calls: list[int] = []

    text = preview(session_factory=session_factory, refill_runner=lambda n: calls.append(n) or 1)

    assert calls == []
    assert "Slots AVAILABLE now: 1" in text
    assert "provision nothing" in text


def test_preview_flags_unconfigured_provisioning(session_factory):
    text = preview(session_factory=session_factory, refill_runner=None)
    assert "NOT CONFIGURED" in text
