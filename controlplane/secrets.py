"""Secret store (CP-h core): per-slot DSN storage + resolvers.

The control plane holds each slot's ``postgres``-role DSN — the fleet's most
sensitive credential — keyed by the registry's ``secret_ref``, NEVER as a
plaintext registry column (spec-control-plane.md §9). This is the abstraction;
production backs it with a real secrets manager (cloud KMS / envelope-encrypted
store), tests use the in-memory implementation.

The resolvers turn a stored ``secret_ref`` into the concrete
:class:`~controlplane.instance_writer.InstanceWriter` (or a raw DSN) that the
claim / deprovision flows need — so those flows depend on a ``secret_ref`` + a
store, never a plaintext DSN.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from cryptography.fernet import Fernet, InvalidToken

from controlplane.instance_writer import InstanceWriter
from controlplane.models import Secret

_MASTER_KEY_ENV = "CONTROL_PLANE_SECRET_KEY"


class SecretNotFoundError(KeyError):
    """No secret stored for the given ref."""


class SecretStoreError(RuntimeError):
    """A secret could not be decrypted — usually a wrong/rotated master key."""


@runtime_checkable
class SecretStore(Protocol):
    def put(self, ref: str, secret: str) -> None: ...
    def get(self, ref: str) -> str: ...
    def delete(self, ref: str) -> None: ...


class InMemorySecretStore:
    """Non-persistent store for tests / local dev. NOT for production."""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def put(self, ref: str, secret: str) -> None:
        self._data[ref] = secret

    def get(self, ref: str) -> str:
        try:
            return self._data[ref]
        except KeyError as exc:
            raise SecretNotFoundError(ref) from exc

    def delete(self, ref: str) -> None:
        self._data.pop(ref, None)


class EncryptedDbSecretStore:
    """Production store: secrets encrypted-at-rest in the control-plane DB (Fernet).

    The master key lives OUTSIDE the DB (env / KMS), so a DB dump alone never exposes
    a DSN. ``session_factory`` should have its own pool (see
    ``bootstrap._secrets_engine``); each op is its own short transaction.
    A decrypt failure (wrong/rotated key) raises :class:`SecretStoreError`
    — loud, never silently treated as "not found".
    """

    def __init__(self, *, session_factory: Callable[[], Any], fernet_key: str | bytes) -> None:
        self._sf = session_factory
        key = fernet_key.encode() if isinstance(fernet_key, str) else fernet_key
        self._fernet = Fernet(key)

    @classmethod
    def from_env(cls, session_factory: Callable[[], Any]) -> EncryptedDbSecretStore:
        key = os.getenv(_MASTER_KEY_ENV)
        if not key:
            raise SecretStoreError(f"{_MASTER_KEY_ENV} is not set")
        return cls(session_factory=session_factory, fernet_key=key)

    def put(self, ref: str, secret: str) -> None:
        token = self._fernet.encrypt(secret.encode("utf-8")).decode("ascii")
        with self._sf() as session:
            row = session.get(Secret, ref)
            if row is None:
                session.add(Secret(ref=ref, ciphertext=token))
            else:
                row.ciphertext = token
            session.commit()

    def get(self, ref: str) -> str:
        with self._sf() as session:
            row = session.get(Secret, ref)
            if row is None:
                raise SecretNotFoundError(ref)
            ciphertext = row.ciphertext
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise SecretStoreError(f"cannot decrypt secret {ref!r} — wrong master key?") from exc

    def delete(self, ref: str) -> None:
        with self._sf() as session:
            row = session.get(Secret, ref)
            if row is not None:
                session.delete(row)
                session.commit()


def instance_writer_for(store: SecretStore, secret_ref: str) -> InstanceWriter:
    """Resolve a slot's ``secret_ref`` → its DSN → an :class:`InstanceWriter`."""
    dsn = store.get(secret_ref)
    return InstanceWriter(dsn)
