"""CP-d — InstanceWriter: seed admin / write config / grant credits into an instance DB.

Runs against an in-memory SQLite mirror of the instance's users / instance_config
/ credit_lots tables. The key assertion is the D-CP-4 contract: the bcrypt hash
the control plane writes verifies via ``bcrypt.checkpw`` (what the instance's
``verify_password`` does), so a freshly-claimed operator can log in.
"""

from __future__ import annotations

import bcrypt
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from controlplane.instance_writer import InstanceWriter

# Minimal mirror of the instance schema columns the writer touches.
_INSTANCE_SCHEMA = [
    """CREATE TABLE users (
        id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, hashed_password TEXT NOT NULL,
        is_active BOOLEAN, is_superuser BOOLEAN, must_change_password BOOLEAN DEFAULT 0,
        credit_balance INTEGER DEFAULT 1000, total_credits_purchased INTEGER DEFAULT 0,
        total_credits_used INTEGER DEFAULT 0, created_at TIMESTAMP)""",
    """CREATE TABLE instance_config (
        key TEXT PRIMARY KEY, value TEXT, is_encrypted BOOLEAN,
        created_at TIMESTAMP, updated_at TIMESTAMP)""",
    """CREATE TABLE credit_lots (
        id TEXT PRIMARY KEY, user_id TEXT, source TEXT, amount INTEGER,
        remaining INTEGER, expires_at TIMESTAMP, created_at TIMESTAMP)""",
]


@pytest.fixture
def engine():
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    with eng.begin() as conn:
        for ddl in _INSTANCE_SCHEMA:
            conn.execute(text(ddl))
    return eng


@pytest.fixture
def writer(engine):
    return InstanceWriter("sqlite://", engine=engine)


def test_seed_admin_creates_verifiable_superuser(engine, writer):
    uid = writer.seed_admin(email="op@acme.com", password="freshly-chosen-value")
    with engine.begin() as conn:
        row = (
            conn.execute(text("SELECT * FROM users WHERE id = :id"), {"id": uid}).mappings().first()
        )
    assert row["email"] == "op@acme.com"
    assert bool(row["is_superuser"]) is True
    assert bool(row["is_active"]) is True
    assert bool(row["must_change_password"]) is True  # forced reset on first login
    assert row["credit_balance"] == 0  # NOT the 1000 free-credits default
    # D-CP-4: the hash the control plane wrote verifies exactly as the instance would.
    assert bcrypt.checkpw(b"freshly-chosen-value", row["hashed_password"].encode()) is True
    assert bcrypt.checkpw(b"wrong", row["hashed_password"].encode()) is False


def test_seed_admin_can_disable_force_reset(engine, writer):
    uid = writer.seed_admin(email="a@x.com", password="v", must_change_password=False)
    with engine.begin() as conn:
        row = (
            conn.execute(text("SELECT must_change_password FROM users WHERE id = :id"), {"id": uid})
            .mappings()
            .first()
        )
    assert bool(row["must_change_password"]) is False


def test_seed_admin_uses_given_id(engine, writer):
    uid = writer.seed_admin(email="a@x.com", password="v", user_id="fixed-id-1")
    assert uid == "fixed-id-1"


def test_set_instance_config_inserts_and_updates(engine, writer):
    writer.set_instance_config("plan_id", "starter")
    writer.set_instance_config("plan_id", "agency")  # upsert (update)
    writer.set_instance_config("account_state", "trial")  # insert
    with engine.begin() as conn:
        rows = {
            r["key"]: r["value"]
            for r in conn.execute(text("SELECT key, value FROM instance_config")).mappings()
        }
    assert rows == {"plan_id": "agency", "account_state": "trial"}


def test_grant_credits_creates_lot(engine, writer):
    uid = writer.seed_admin(email="a@x.com", password="v")
    lot_id = writer.grant_credits(user_id=uid, amount=3000, source="trial", expires_at=None)
    with engine.begin() as conn:
        row = (
            conn.execute(text("SELECT * FROM credit_lots WHERE id = :id"), {"id": lot_id})
            .mappings()
            .first()
        )
    assert row["amount"] == 3000 and row["remaining"] == 3000
    assert row["source"] == "trial" and row["expires_at"] is None


def test_owner_user_id_returns_the_superuser(engine, writer):
    uid = writer.seed_admin(email="op@acme.com", password="a-fresh-value")
    assert writer.owner_user_id() == uid


def test_owner_user_id_ignores_non_superusers(engine, writer):
    from datetime import UTC, datetime

    # A non-superuser member exists alongside the admin; the owner is the superuser.
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, email, hashed_password, is_active, is_superuser, "
                "created_at) VALUES ('member-1', 'member@acme.com', 'x', 1, 0, :now)"
            ),
            {"now": datetime.now(UTC)},
        )
    admin_uid = writer.seed_admin(email="op@acme.com", password="a-fresh-value")
    assert writer.owner_user_id() == admin_uid


def test_owner_user_id_raises_when_no_superuser(engine, writer):
    from controlplane.instance_writer import InstanceWriteError

    with pytest.raises(InstanceWriteError):
        writer.owner_user_id()  # empty users table


def test_a_keyed_grant_is_written_once(engine, writer):
    # A webhook retry after a crash between the lot write and the event record must
    # not mint a second lot (Codex #371): same key, same lot id, one row.
    uid = writer.seed_admin(email="k@x.com", password="v")
    first = writer.grant_credits(user_id=uid, amount=500, source="topup", key="cs_1:slot-a")
    again = writer.grant_credits(user_id=uid, amount=500, source="topup", key="cs_1:slot-a")
    other = writer.grant_credits(user_id=uid, amount=500, source="topup", key="cs_2:slot-a")
    assert first == again != other
    with engine.begin() as conn:
        n = conn.execute(
            text("SELECT COUNT(*) FROM credit_lots WHERE user_id = :u"), {"u": uid}
        ).scalar()
    assert n == 2
