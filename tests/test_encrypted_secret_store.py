"""EncryptedDbSecretStore — Fernet-encrypted secrets in the control-plane DB."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from controlplane.db import create_all
from controlplane.models import Secret
from controlplane.secrets import (
    EncryptedDbSecretStore,
    SecretNotFoundError,
    SecretStore,
    SecretStoreError,
)

_KEY = Fernet.generate_key().decode()


@pytest.fixture
def factory() -> Iterator[sessionmaker]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    create_all(engine)
    yield sessionmaker(bind=engine, class_=Session, expire_on_commit=False, future=True)


def _store(factory, key=_KEY):
    return EncryptedDbSecretStore(session_factory=factory, fernet_key=key)


def test_satisfies_secret_store_protocol(factory):
    assert isinstance(_store(factory), SecretStore)


def test_put_get_roundtrip(factory):
    store = _store(factory)
    dsn = "postgresql://u:p@host:6543/db"
    store.put("secret://slot-a", dsn)
    assert store.get("secret://slot-a") == dsn


def test_ciphertext_is_not_plaintext(factory):
    store = _store(factory)
    store.put("ref1", "postgresql://secret-dsn")
    with factory() as s:
        row = s.get(Secret, "ref1")
        assert "secret-dsn" not in row.ciphertext  # encrypted at rest


def test_get_missing_raises_not_found(factory):
    with pytest.raises(SecretNotFoundError):
        _store(factory).get("nope")


def test_put_overwrites(factory):
    store = _store(factory)
    store.put("r", "first")
    store.put("r", "second")
    assert store.get("r") == "second"


def test_delete(factory):
    store = _store(factory)
    store.put("r", "v")
    store.delete("r")
    with pytest.raises(SecretNotFoundError):
        store.get("r")
    store.delete("r")  # deleting a missing ref is a no-op


def test_wrong_master_key_raises_store_error(factory):
    _store(factory, _KEY).put("r", "postgresql://x")
    other = _store(factory, Fernet.generate_key().decode())
    with pytest.raises(SecretStoreError):
        other.get("r")  # exists but can't decrypt — loud, not "not found"


def test_from_env_requires_key(factory, monkeypatch):
    monkeypatch.delenv("CONTROL_PLANE_SECRET_KEY", raising=False)
    with pytest.raises(SecretStoreError):
        EncryptedDbSecretStore.from_env(factory)
    monkeypatch.setenv("CONTROL_PLANE_SECRET_KEY", _KEY)
    assert isinstance(EncryptedDbSecretStore.from_env(factory), EncryptedDbSecretStore)


def test_stored_row_has_ref(factory):
    _store(factory).put("secret://x", "v")
    with factory() as s:
        assert s.execute(text("SELECT ref FROM secrets")).scalar() == "secret://x"
