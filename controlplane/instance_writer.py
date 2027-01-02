"""Instance-write layer (CP-d): seed a claimed slot's database directly.

At claim, the control plane connects to the slot's instance database (it holds
the ``postgres``-role DSN) and directly (spec-control-plane.md §7):
  1. **seeds the admin user** — a bcrypt hash the instance's ``verify_password``
     accepts (the D-CP-4 contract, pinned by the instance-side test), with
     ``must_change_password=True`` so the operator sets their own password on
     first login (S-01.4f);
  2. **writes instance-global config** (plan tier, account state, canonical
     domain) into the ``instance_config`` singleton (S-01.4a);
  3. **grants the trial credit lot** into ``credit_lots`` (S-01.4b).

No instance API, no redeploy. Uses SQLAlchemy Core ``text()`` so the exact same
statements run on the SQLite test DB and the Postgres instance DB. Bound params
carry Python types (``bool``/``datetime``) so the dialect adapts them.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import bcrypt
from sqlalchemy import Engine, create_engine, text

# instance_config key holding the creation time of the last billing event applied.
_BILLING_WATERMARK = "billing_synced_at"

# Namespace for keyed credit lots (uuid5 of the fulfilment key).
_LOT_KEY_NAMESPACE = uuid.UUID("6f1c2f5e-3b0e-4c61-9a57-0c8d1e1f7a01")


class InstanceWriteError(Exception):
    """A direct instance-database write could not complete (e.g. no owner account)."""


def _bcrypt_hash(password: str) -> str:
    """Standard $2b$ bcrypt hash the instance's raw-bcrypt verify accepts (D-CP-4)."""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


class InstanceWriter:
    """Direct writer for a single claimed instance's database."""

    def __init__(self, dsn: str, *, engine: Engine | None = None) -> None:
        # `engine` is injectable for tests; prod passes a DSN.
        self._engine = engine if engine is not None else create_engine(dsn, future=True)

    def seed_admin(
        self,
        *,
        email: str,
        password: str,
        user_id: str | None = None,
        must_change_password: bool = True,
    ) -> str:
        """Insert the owner admin user; returns its id. credit_balance starts at 0
        (the trial allowance is a separate lot, not free welcome credits)."""
        uid = user_id or uuid.uuid4().hex
        now = datetime.now(UTC)
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (id, email, hashed_password, is_active, is_superuser, "
                    "must_change_password, credit_balance, total_credits_purchased, "
                    "total_credits_used, created_at) "
                    "VALUES (:id, :email, :pw, :active, :superuser, :mcp, 0, 0, 0, :now)"
                ),
                {
                    "id": uid,
                    "email": email,
                    "pw": _bcrypt_hash(password),
                    "active": True,
                    "superuser": True,
                    "mcp": must_change_password,
                    "now": now,
                },
            )
        return uid

    def owner_user_id(self) -> str:
        """The instance's owner account (earliest superuser).

        Single-tenant instance ⇒ one paying account, so the subscription allowance is
        granted here. Raises if the instance has no superuser (should never happen
        post-seed).
        """
        with self._engine.begin() as conn:
            row = conn.execute(
                text("SELECT id FROM users WHERE is_superuser = :t ORDER BY created_at LIMIT 1"),
                {"t": True},
            ).first()
        if row is None:
            raise InstanceWriteError("instance has no owner (superuser) account")
        return str(row[0])

    def set_instance_config(self, key: str, value: str) -> None:
        """Upsert an instance-global config value (``ON CONFLICT`` — SQLite + PG)."""
        now = datetime.now(UTC)
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO instance_config "
                    "(key, value, is_encrypted, created_at, updated_at) "
                    "VALUES (:key, :value, :enc, :now, :now) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = :now"
                ),
                {"key": key, "value": value, "enc": False, "now": now},
            )

    def apply_billing_state(self, values: dict[str, str], *, as_of: datetime, event_id: str) -> str:
        """Write billing config keys together, unless a newer billing event already did.

        Stripe doesn't deliver events in order, so each write carries its event's
        creation time and id, kept in ``billing_synced_at`` as ``<iso>|<event id>``.
        One transaction. The watermark row is created first (``ON CONFLICT DO
        NOTHING``) and then locked, so two first deliveries on Postgres serialize
        instead of both seeing "no watermark" (BUGS #372).

        Returns:
            ``applied``; ``replayed`` if this very event already took (a retry, so the
            caller may finish its own work); ``stale`` if a strictly newer event did.
            A different event in the same second is applied: it is a real change.
        """
        now = datetime.now(UTC)
        upsert = text(
            "INSERT INTO instance_config (key, value, is_encrypted, created_at, updated_at) "
            "VALUES (:key, :value, :enc, :now, :now) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = :now"
        )
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO instance_config "
                    "(key, value, is_encrypted, created_at, updated_at) "
                    "VALUES (:key, '', :enc, :now, :now) ON CONFLICT (key) DO NOTHING"
                ),
                {"key": _BILLING_WATERMARK, "enc": False, "now": now},
            )
            lock = " FOR UPDATE" if conn.dialect.name == "postgresql" else ""
            row = conn.execute(
                text(f"SELECT value FROM instance_config WHERE key = :key{lock}"),
                {"key": _BILLING_WATERMARK},
            ).first()
            stored = str(row[0]) if row is not None and row[0] else ""
            if stored:
                when_raw, _, last_event = stored.partition("|")
                if last_event and last_event == event_id:
                    return "replayed"
                synced = datetime.fromisoformat(when_raw)
                if (synced if synced.tzinfo else synced.replace(tzinfo=UTC)) > as_of:
                    return "stale"
            mark = f"{as_of.isoformat()}|{event_id}"
            for key, value in {**values, _BILLING_WATERMARK: mark}.items():
                conn.execute(upsert, {"key": key, "value": value, "enc": False, "now": now})
        return "applied"

    def grant_credits(
        self,
        *,
        user_id: str,
        amount: int,
        source: str,
        expires_at: datetime | None = None,
        key: str | None = None,
    ) -> str:
        """Insert a credit lot (e.g. the trial allowance); returns the lot id.

        With ``key`` (e.g. ``topup:<checkout session id>``) the lot id is derived from
        it and a repeat insert is a no-op, so a webhook retried after a crash between
        this write and the event record cannot mint a second lot (Codex on #371).
        """
        lot_id = uuid.uuid5(_LOT_KEY_NAMESPACE, key).hex if key else uuid.uuid4().hex
        now = datetime.now(UTC)
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO credit_lots (id, user_id, source, amount, remaining, "
                    "expires_at, created_at) "
                    "VALUES (:id, :uid, :src, :amt, :amt, :exp, :now) "
                    "ON CONFLICT (id) DO NOTHING"
                ),
                {
                    "id": lot_id,
                    "uid": user_id,
                    "src": source,
                    "amt": amount,
                    "exp": expires_at,
                    "now": now,
                },
            )
        return lot_id
