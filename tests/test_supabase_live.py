"""LIVE Supabase integration test — actually creates and destroys a real project.

Opt-in only. Skipped unless BOTH are set:

    RUN_LIVE_SUPABASE=1
    SUPABASE_ACCESS_TOKEN=<a Supabase Management-API PAT>

Unlike ``test_supabase_provider.py`` (all HTTP mocked), this drives the real
``SupabaseProvider`` against ``https://api.supabase.com`` through the full
warm-pool DB lifecycle the orchestrator relies on:

    create_project -> wait_ready -> apply_schema (real SQL) -> connection_string -> delete

The created project is ALWAYS deleted in teardown (even on assertion failure), so
a passing or failing run leaves no orphaned Supabase resource. It targets the
provider's default region (``us-west-1``) so the default transaction-pooler host
in the DSN is the verified one.

This is the test that answers "does provisioning create a real instance?" — run
it manually; it is never part of the fast unit suite.
"""

from __future__ import annotations

import os
import secrets

import pytest
import requests

from provisioning.errors import ProvisioningError
from provisioning.supabase import SupabaseProvider

_LIVE = os.getenv("RUN_LIVE_SUPABASE", "").strip().lower() in ("1", "true", "yes")
_TOKEN = os.getenv("SUPABASE_ACCESS_TOKEN", "")

pytestmark = pytest.mark.skipif(
    not (_LIVE and _TOKEN),
    reason="live Supabase test — set RUN_LIVE_SUPABASE=1 and SUPABASE_ACCESS_TOKEN",
)

_API = "https://api.supabase.com/v1"
_REGION = os.getenv("SUPABASE_LIVE_REGION", "us-west-1")
# Real Supabase provisioning takes minutes; give it headroom (orchestrator uses 300s).
_READY_TIMEOUT = float(os.getenv("SUPABASE_LIVE_READY_TIMEOUT", "420"))


def _discover_org() -> str:
    """Pick the org shard: env override, else the account's single organization."""
    override = os.getenv("SUPABASE_LIVE_ORG")
    if override:
        return override
    resp = requests.get(
        f"{_API}/organizations",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        timeout=30,
    )
    resp.raise_for_status()
    orgs = resp.json()
    assert orgs, "no Supabase organizations visible to this token"
    return str(orgs[0]["id"])


@pytest.mark.live
def test_supabase_creates_and_destroys_a_real_project() -> None:
    org = _discover_org()
    provider = SupabaseProvider(_TOKEN, default_org_shard=org)

    # A distinctive, obviously-ephemeral name so a stray project is easy to spot.
    name = f"cp-livetest-{secrets.token_hex(4)}"
    db_password = secrets.token_urlsafe(24)

    project = provider.create_project(name, _REGION, db_password)
    ref = project.ref
    try:
        assert ref, "create_project returned no project ref"
        assert project.region == _REGION
        assert project.shard == org

        # Block until the real DB is ACTIVE_HEALTHY (the gate the orchestrator uses).
        provider.wait_ready(ref, _READY_TIMEOUT)

        # Prove the DB is genuinely usable: run real DDL/DML through the Management API.
        # (round-trips to the live Postgres; a stub/paused project would error here.)
        provider.apply_schema(
            ref,
            "create table if not exists _cp_livetest (id int primary key);"
            "insert into _cp_livetest (id) values (1);"
            "drop table _cp_livetest;",
        )

        # DSN shape: transaction-pooler, port 6543, postgres.<ref> user, secret pw.
        dsn = provider.connection_string(ref, db_password)
        assert dsn.startswith(f"postgresql://postgres.{ref}:")
        assert ":6543/postgres" in dsn
        assert db_password in dsn
    finally:
        # ALWAYS reclaim the project, even if an assertion above failed.
        try:
            provider.delete_project(ref)
        except ProvisioningError as exc:  # pragma: no cover - teardown best-effort
            pytest.fail(
                f"LEAKED Supabase project {ref} ({name}) — delete failed: {exc}. "
                "Delete it manually in the Supabase dashboard."
            )
