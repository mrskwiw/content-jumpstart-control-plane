"""Neon implementation of :class:`~provisioning.interfaces.DatabaseProvider`.

The Q4 swap the seam was built for. Neon replaces Supabase as the per-tenant
database backend because **free Supabase projects pause after ~7 days idle** — a
customer instance that goes quiet for a week comes back reporting
``FATAL: (ENOTFOUND) tenant/user … not found``, which reads like a rotated
credential rather than a paused project. Neon scales to zero and wakes in
~500 ms with no restore step, so an idle tenant is invisible instead of broken.

Two shape differences from Supabase, both handled here so nothing leaks upward:

1. **Neon owns the role password.** Supabase takes a ``db_pass`` at create time;
   Neon generates the credential and exposes it through its connection-URI
   endpoint. ``create_project``'s ``db_password`` argument is therefore accepted
   for interface compatibility and deliberately unused — see that method's
   docstring. ``connection_string`` asks Neon for the authoritative URI rather
   than assembling one, which also keeps it correct across a password reset.
2. **No SQL-over-HTTP.** Supabase has ``/database/query``; Neon does not, so
   ``apply_schema`` opens a real psycopg2 connection to the new database. The
   control plane already depends on psycopg2 and connects to tenant databases
   elsewhere (``instance_writer``), so this introduces no new dependency.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, Protocol

import requests

from provisioning._http import request_or_raise
from provisioning.errors import ProvisioningError, ProvisioningStep, ProvisioningTimeout
from provisioning.types import DbProject

_API = "https://console.neon.tech/api/v2"
_POLL_INTERVAL = 2.0  # Neon projects come up in seconds, not minutes.
_TERMINAL_OK = "finished"
_TERMINAL_BAD = frozenset({"failed", "error", "cancelled", "cancelling"})

logger = logging.getLogger(__name__)


class _Connection(Protocol):
    """The slice of a DB-API connection this module uses (keeps psycopg2 injectable)."""

    def cursor(self) -> Any: ...
    def commit(self) -> None: ...
    def close(self) -> None: ...


def _default_connect(dsn: str) -> _Connection:
    """Open a real psycopg2 connection (imported lazily so tests never need the driver)."""
    import psycopg2  # type: ignore[import-untyped]  # no stubs published

    return psycopg2.connect(dsn)  # type: ignore[no-any-return]


class NeonProvider:
    """Creates, prepares, and destroys per-tenant Neon PostgreSQL projects."""

    def __init__(
        self,
        api_key: str,
        *,
        default_org_shard: str | None = None,
        database_name: str = "neondb",
        role_name: str = "neondb_owner",
        pooled: bool = False,
        http_timeout: float = 30.0,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        connect: Callable[[str], _Connection] = _default_connect,
    ) -> None:
        """Construct a Neon provider.

        Args:
            api_key: Neon API key (secret — never logged).
            default_org_shard: Neon org id used when ``create_project`` gets no
                shard. Sharding still matters: orgs have project-count ceilings.
            database_name/role_name: the database and role Neon creates by
                default. Override only if project creation is customised.
            pooled: ask Neon for the pgBouncer host. Left **off** by default —
                the instance app holds a long-lived SQLAlchemy pool, and stacking
                that on transaction pooling breaks prepared statements.
            session/sleep/clock/connect: injectable for tests.
        """
        self._default_shard = default_org_shard
        self._database_name = database_name
        self._role_name = role_name
        self._pooled = pooled
        self._http_timeout = http_timeout
        self._sleep = sleep
        self._clock = clock
        self._connect = connect
        self._session = session or requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        )

    def create_project(
        self, name: str, region: str, db_password: str, shard: str | None = None
    ) -> DbProject:
        """Create a Neon project.

        ``db_password`` is **ignored**: Neon generates the role credential itself
        and there is no API to set a chosen one. The password is not lost — it is
        never needed, because ``connection_string`` returns the authoritative DSN
        (credential included) straight from Neon. The parameter stays in the
        signature so ``NeonProvider`` satisfies ``DatabaseProvider`` unchanged.

        Args:
            name: project name (the slot id).
            region: a **Neon** region id, e.g. ``aws-us-west-2`` — not a Supabase
                region code. Mapping lives with the caller's config.
            shard: Neon org id; falls back to ``default_org_shard``.
        """
        org = shard or self._default_shard
        if not org:
            raise ProvisioningError(
                ProvisioningStep.CREATE_DB, "no Neon organization shard provided"
            )
        project: dict[str, Any] = {"name": name, "region_id": region, "org_id": org}
        resp = request_or_raise(
            self._session,
            "POST",
            f"{_API}/projects",
            ProvisioningStep.CREATE_DB,
            f"create project {name}",
            timeout=self._http_timeout,
            json={"project": project},
        )
        data = resp.json()
        created = data.get("project") or {}
        ref = str(created.get("id", ""))
        if not ref:
            raise ProvisioningError(
                ProvisioningStep.CREATE_DB, f"Neon returned no project id for {name}"
            )
        # Neon reports progress as operations, not a project status field; a fresh
        # project is "creating" until wait_ready sees them finish.
        status = "creating" if data.get("operations") else "ready"
        logger.info("neon project created ref=%s status=%s", ref, status)
        return DbProject(ref=ref, region=region, status=status, shard=org)

    def _pending_operations(self, ref: str) -> list[dict[str, Any]]:
        resp = request_or_raise(
            self._session,
            "GET",
            f"{_API}/projects/{ref}/operations",
            ProvisioningStep.WAIT_DB,
            f"poll project {ref}",
            timeout=self._http_timeout,
        )
        ops = resp.json().get("operations") or []
        return [op for op in ops if str(op.get("status")) != _TERMINAL_OK]

    def wait_ready(self, ref: str, timeout: float) -> None:
        """Block until every provisioning operation on the project has finished.

        A failed operation raises immediately rather than burning the whole
        timeout — Neon marks the failure terminal, so waiting cannot help.
        """
        deadline = self._clock() + timeout
        while True:
            pending = self._pending_operations(ref)
            failed = [op for op in pending if str(op.get("status")) in _TERMINAL_BAD]
            if failed:
                actions = ", ".join(str(op.get("action", "?")) for op in failed)
                raise ProvisioningError(
                    ProvisioningStep.WAIT_DB,
                    f"project {ref} operation(s) failed: {actions}",
                )
            if not pending:
                logger.info("neon project ready ref=%s", ref)
                return
            if self._clock() >= deadline:
                waiting = ", ".join(str(op.get("action", "?")) for op in pending)
                raise ProvisioningTimeout(
                    ProvisioningStep.WAIT_DB,
                    f"project {ref} not ready after {timeout:.0f}s (pending: {waiting})",
                )
            self._sleep(_POLL_INTERVAL)

    def apply_schema(self, ref: str, sql: str) -> None:
        """Apply the baseline schema over a real connection (Neon has no SQL-over-HTTP)."""
        dsn = self.connection_string(ref, "")
        conn: _Connection | None = None
        try:
            conn = self._connect(dsn)
            cur = conn.cursor()
            cur.execute(sql)
            conn.commit()
        except ProvisioningError:
            raise
        except Exception as exc:
            # The DSN carries a live credential — surface the driver's message only.
            raise ProvisioningError(
                ProvisioningStep.APPLY_SCHEMA,
                f"apply schema to {ref} failed: {type(exc).__name__}: {exc}",
            ) from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # pragma: no cover - close failures are not actionable
                    logger.warning("neon schema connection close failed ref=%s", ref)
        logger.info("neon schema applied ref=%s", ref)

    def connection_string(self, ref: str, db_password: str) -> str:
        """Return the app ``DATABASE_URL``, asked of Neon rather than assembled.

        ``db_password`` is ignored (Neon owns the credential — see
        ``create_project``). Fetching keeps this correct after a password reset
        and avoids hardcoding Neon's per-project endpoint host format.
        """
        resp = request_or_raise(
            self._session,
            "GET",
            f"{_API}/projects/{ref}/connection_uri",
            ProvisioningStep.CONNECTION_STRING,
            f"connection uri for {ref}",
            timeout=self._http_timeout,
            params={
                "database_name": self._database_name,
                "role_name": self._role_name,
                "pooled": str(self._pooled).lower(),
            },
        )
        uri = str(resp.json().get("uri", ""))
        if not uri:
            raise ProvisioningError(
                ProvisioningStep.CONNECTION_STRING, f"Neon returned no connection uri for {ref}"
            )
        # Neon requires TLS; be explicit so the DSN is correct regardless of what
        # the client library defaults to.
        if "sslmode=" not in uri:
            uri = f"{uri}{'&' if '?' in uri else '?'}sslmode=require"
        return uri

    def delete_project(self, ref: str) -> None:
        request_or_raise(
            self._session,
            "DELETE",
            f"{_API}/projects/{ref}",
            ProvisioningStep.DELETE_DB,
            f"delete project {ref}",
            timeout=self._http_timeout,
        )
        logger.info("neon project deleted ref=%s", ref)
