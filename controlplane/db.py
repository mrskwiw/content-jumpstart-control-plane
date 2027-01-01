"""Engine / session helpers for the control-plane registry DB."""

from __future__ import annotations

from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from controlplane.models import Base


def make_engine(url: str) -> Engine:
    return create_engine(url, future=True)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)


# Columns added to existing tables after first deploy. ``create_all`` creates
# missing tables but never alters existing ones, so each is added here if absent.
_ADDED_COLUMNS = {
    "instances": {
        "storage_bucket": "VARCHAR(128)",
        "storage_login_created": "BOOLEAN NOT NULL DEFAULT FALSE",
    },
}


def _add_missing_columns(engine: Engine) -> None:
    """Add any column in ``_ADDED_COLUMNS`` that an existing table lacks (idempotent)."""
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table, columns in _ADDED_COLUMNS.items():
            if not inspector.has_table(table):
                continue
            present = {c["name"] for c in inspector.get_columns(table)}
            for name, ddl in columns.items():
                if name in present:
                    continue
                # PostgreSQL: IF NOT EXISTS keeps two processes starting at once
                # from failing on the column the other just added.
                guard = "IF NOT EXISTS " if engine.dialect.name == "postgresql" else ""
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {guard}{name} {ddl}"))


def create_all(engine: Engine) -> None:
    """Create the registry schema, and add columns newer than an existing table."""
    Base.metadata.create_all(engine)
    _add_missing_columns(engine)
