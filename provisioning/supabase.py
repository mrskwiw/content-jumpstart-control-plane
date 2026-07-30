"""Supabase implementation of :class:`~provisioning.interfaces.DatabaseProvider`.

Lifts the create / wait / apply-schema / connection-string / delete logic proven
in the interactive ``provision_customer.py``, behind the ``DatabaseProvider``
interface. Every Supabase specific — the Management-API host, the
``ACTIVE_HEALTHY`` ready status, the Transaction-Pooler DSN format — lives HERE
and nowhere else, so switching to Neon (Q4) means writing one sibling class and
changing nothing in the orchestrator.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

import requests

from provisioning._http import request_or_raise
from provisioning.errors import ProvisioningError, ProvisioningStep, ProvisioningTimeout
from provisioning.types import DbProject

_API = "https://api.supabase.com/v1"
_READY_STATUS = "ACTIVE_HEALTHY"
_POLL_INTERVAL = 10.0
_SCHEMA_TIMEOUT = 60.0

logger = logging.getLogger(__name__)


class SupabaseProvider:
    """Creates, prepares, and destroys per-tenant Supabase PostgreSQL projects."""

    def __init__(
        self,
        access_token: str,
        *,
        default_org_shard: str | None = None,
        pooler_host: str = "aws-1-us-west-1.pooler.supabase.com",
        pooler_port: int = 6543,
        http_timeout: float = 30.0,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Construct a Supabase provider.

        Args:
            access_token: Supabase Management API token (secret — never logged).
            default_org_shard: org id used when ``create_project`` gets no shard.
            pooler_host: Transaction-Pooler host for the DSN. **Gotcha:** the
                verified prod host is the ``aws-1-…`` pooler; an earlier
                ``aws-0-…`` mismatch was masked by a silent SQLite fallback and
                broke prod. Always pass your project's confirmed host.
            session/sleep/clock: injectable for tests.
        """
        self._token = access_token
        self._default_shard = default_org_shard
        self._pooler_host = pooler_host
        self._pooler_port = pooler_port
        self._http_timeout = http_timeout
        self._sleep = sleep
        self._clock = clock
        self._session = session or requests.Session()
        self._session.headers.update(
            {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
        )

    def create_project(
        self, name: str, region: str, db_password: str, shard: str | None = None
    ) -> DbProject:
        org = shard or self._default_shard
        if not org:
            raise ProvisioningError(
                ProvisioningStep.CREATE_DB, "no Supabase organization shard provided"
            )
        resp = request_or_raise(
            self._session,
            "POST",
            f"{_API}/projects",
            ProvisioningStep.CREATE_DB,
            f"create project {name}",
            timeout=self._http_timeout,
            json={
                "name": name,
                "organization_id": org,
                "region": region,
                "db_pass": db_password,
            },
        )
        data = resp.json()
        ref = str(data["id"])
        status = str(data.get("status", "unknown"))
        logger.info("supabase project created ref=%s status=%s", ref, status)
        return DbProject(ref=ref, region=region, status=status, shard=org)

    def _status(self, ref: str) -> str:
        resp = request_or_raise(
            self._session,
            "GET",
            f"{_API}/projects/{ref}",
            ProvisioningStep.WAIT_DB,
            f"poll project {ref}",
            timeout=self._http_timeout,
        )
        return str(resp.json().get("status", "unknown"))

    def wait_ready(self, ref: str, timeout: float) -> None:
        deadline = self._clock() + timeout
        while True:
            status = self._status(ref)
            if status == _READY_STATUS:
                logger.info("supabase project ready ref=%s", ref)
                return
            if self._clock() >= deadline:
                raise ProvisioningTimeout(
                    ProvisioningStep.WAIT_DB,
                    f"project {ref} not ready after {timeout:.0f}s (last status {status})",
                )
            self._sleep(_POLL_INTERVAL)

    def apply_schema(self, ref: str, sql: str) -> None:
        request_or_raise(
            self._session,
            "POST",
            f"{_API}/projects/{ref}/database/query",
            ProvisioningStep.APPLY_SCHEMA,
            f"apply schema to {ref}",
            timeout=max(self._http_timeout, _SCHEMA_TIMEOUT),
            json={"query": sql},
        )
        logger.info("supabase schema applied ref=%s", ref)

    def connection_string(self, ref: str, db_password: str) -> str:
        # Supabase Transaction Pooler DSN (port 6543). The password is a secret
        # and this string must never be logged.
        return (
            f"postgresql://postgres.{ref}:{db_password}"
            f"@{self._pooler_host}:{self._pooler_port}/postgres"
        )

    def delete_project(self, ref: str) -> None:
        request_or_raise(
            self._session,
            "DELETE",
            f"{_API}/projects/{ref}",
            ProvisioningStep.DELETE_DB,
            f"delete project {ref}",
            timeout=self._http_timeout,
        )
        logger.info("supabase project deleted ref=%s", ref)
