"""Engine / session helpers for the control-plane registry DB."""

from __future__ import annotations

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from controlplane.models import Base


def make_engine(url: str) -> Engine:
    return create_engine(url, future=True)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)


def create_all(engine: Engine) -> None:
    """Create the registry schema (dev/test convenience; prod uses Alembic)."""
    Base.metadata.create_all(engine)
