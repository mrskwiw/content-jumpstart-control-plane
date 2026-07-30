"""CP-h core — secret store + the InstanceWriter resolver."""

from __future__ import annotations

import pytest

from controlplane.instance_writer import InstanceWriter
from controlplane.secrets import (
    InMemorySecretStore,
    SecretNotFoundError,
    SecretStore,
    instance_writer_for,
)


def test_inmemory_satisfies_protocol():
    assert isinstance(InMemorySecretStore(), SecretStore)


def test_put_get_delete():
    store = InMemorySecretStore()
    store.put("secret://slot-a", "postgresql://slot-a-dsn")
    assert store.get("secret://slot-a") == "postgresql://slot-a-dsn"
    store.delete("secret://slot-a")
    with pytest.raises(SecretNotFoundError):
        store.get("secret://slot-a")


def test_get_missing_raises():
    with pytest.raises(SecretNotFoundError):
        InMemorySecretStore().get("nope")


def test_delete_missing_is_noop():
    InMemorySecretStore().delete("nope")  # no raise


def test_instance_writer_for_resolves_dsn():
    store = InMemorySecretStore()
    store.put("secret://slot-a", "sqlite://")  # a valid DSN the engine accepts
    writer = instance_writer_for(store, "secret://slot-a")
    assert isinstance(writer, InstanceWriter)


def test_instance_writer_for_missing_secret_raises():
    with pytest.raises(SecretNotFoundError):
        instance_writer_for(InMemorySecretStore(), "secret://absent")
