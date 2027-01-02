"""Secret reads must not wait for a registry connection (Codex on #372).

A webhook holds a registry connection, and its org's lock, while it resolves the
workspace's DSN from the secret store. If that read needed a second connection from the
same pool, a burst of webhooks could fill the pool and every one would wait on the rest.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text

from controlplane.bootstrap import compose


def test_a_secret_can_be_read_while_every_registry_connection_is_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONTROL_PLANE_SECRET_KEY", Fernet.generate_key().decode())
    composed = compose(f"sqlite:///{(tmp_path / 'cp.db').as_posix()}")
    composed.store.put("secret://a", "dsn-a")
    with composed.session_factory() as probe:
        pool = probe.get_bind().pool
    monkeypatch.setattr(pool, "_timeout", 0.2)  # fail fast instead of after 30 s
    busy = []
    try:
        for _ in range(pool.size() + pool._max_overflow):
            session = composed.session_factory()
            session.execute(text("SELECT 1"))
            busy.append(session)
        assert composed.store.get("secret://a") == "dsn-a"
    finally:
        for session in busy:
            session.close()


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:"])
def test_an_in_memory_database_is_shared(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONTROL_PLANE_SECRET_KEY", Fernet.generate_key().decode())
    store = compose(url).store
    store.put("secret://a", "dsn-a")
    assert store.get("secret://a") == "dsn-a"
