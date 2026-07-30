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

from typing import Protocol, runtime_checkable

from controlplane.instance_writer import InstanceWriter


class SecretNotFoundError(KeyError):
    """No secret stored for the given ref."""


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


def instance_writer_for(store: SecretStore, secret_ref: str) -> InstanceWriter:
    """Resolve a slot's ``secret_ref`` → its DSN → an :class:`InstanceWriter`."""
    dsn = store.get(secret_ref)
    return InstanceWriter(dsn)
