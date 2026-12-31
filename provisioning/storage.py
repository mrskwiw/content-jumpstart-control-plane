"""Shared Supabase Storage: one private bucket per tenant instance.

Tenant databases are Neon, so an instance has no Supabase project of its own to
keep deliverable files in (instance BUGS #344). Instead every instance gets a
private bucket in one platform-owned Supabase project, named after its slot.

The bucket per instance is a hard requirement, not tidiness: an instance's
workspace wipe deletes every ``deliverables/`` object in its bucket, so two
instances sharing one bucket would erase each other's files.

The service key is a platform secret with access to every bucket; it is never
logged, and error text carries only the storage API's own response body.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

import requests

from provisioning.errors import ProvisioningError, ProvisioningStep

logger = logging.getLogger(__name__)

_MAX_BODY = 300
# Emptying a bucket is queued server-side, so the delete right after it can still
# find objects. Retry it on that answer for up to about two minutes.
_DELETE_DELAYS_S = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0, 60.0)


def bucket_for_slot(slot_id: str) -> str:
    """The instance's bucket name: its slot id (``slot-<hex>``, valid as a bucket id)."""
    return slot_id


class SupabaseStorageProvider:
    """Creates and removes per-instance private buckets in a shared Supabase project."""

    def __init__(
        self,
        base_url: str,
        service_key: str,
        *,
        http_timeout: float = 30.0,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Construct the provider.

        Args:
            base_url: the shared project's URL, e.g. ``https://<ref>.supabase.co``.
            service_key: its service-role key (secret — never logged).
            http_timeout: per-request timeout in seconds.
            session: injectable for tests.
            sleep: injectable for tests (delete retries while emptying finishes).
        """
        self.base_url = base_url.rstrip("/")
        self.service_key = service_key
        self._timeout = http_timeout
        self._sleep = sleep
        self._session = session or requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {service_key}",
                "apikey": service_key,
                "Content-Type": "application/json",
            }
        )

    def _call(
        self,
        method: str,
        path: str,
        step: ProvisioningStep,
        action: str,
        json: dict[str, object] | None = None,
    ) -> requests.Response:
        try:
            return self._session.request(
                method, f"{self.base_url}/storage/v1/{path}", timeout=self._timeout, json=json
            )
        except requests.RequestException as exc:
            raise ProvisioningError(step, f"{action}: {type(exc).__name__}", cause=exc) from exc

    @staticmethod
    def _fail(step: ProvisioningStep, action: str, resp: requests.Response) -> ProvisioningError:
        body = (resp.text or "")[:_MAX_BODY]
        return ProvisioningError(step, f"{action}: HTTP {resp.status_code} {body}".rstrip())

    def create_bucket(self, name: str) -> None:
        """Create a private bucket; one that already exists is fine (retried provision)."""
        action = f"create bucket {name}"
        resp = self._call(
            "POST",
            "bucket",
            ProvisioningStep.CREATE_BUCKET,
            action,
            json={"id": name, "name": name, "public": False},
        )
        if resp.ok or (resp.status_code in (400, 409) and "already exists" in resp.text.lower()):
            logger.info("storage bucket ready name=%s", name)
            return
        raise self._fail(ProvisioningStep.CREATE_BUCKET, action, resp)

    def delete_bucket(self, name: str) -> None:
        """Empty and delete a bucket; a missing bucket is fine (never created, or reaped)."""
        action = f"delete bucket {name}"
        emptied = self._call("POST", f"bucket/{name}/empty", ProvisioningStep.DELETE_BUCKET, action)
        if not emptied.ok and not _is_missing(emptied):
            raise self._fail(ProvisioningStep.DELETE_BUCKET, action, emptied)
        for delay in (*_DELETE_DELAYS_S, None):
            resp = self._call("DELETE", f"bucket/{name}", ProvisioningStep.DELETE_BUCKET, action)
            if resp.ok or _is_missing(resp):
                logger.info("storage bucket deleted name=%s", name)
                return
            if delay is None or not _still_emptying(resp):
                break
            self._sleep(delay)
        # Still non-empty after the wait (or another failure): the caller records the
        # reap as failed, which keeps the slot visible and retryable.
        raise self._fail(ProvisioningStep.DELETE_BUCKET, action, resp)

    def instance_env(self, slot_id: str) -> dict[str, str]:
        """The env vars that point an instance at its own bucket."""
        bucket = bucket_for_slot(slot_id)
        return {
            "SUPABASE_URL": self.base_url,
            "SUPABASE_SERVICE_KEY": self.service_key,
            # Deliverables (BUGS #344) and generated media share the instance's bucket.
            "DELIVERABLE_STORAGE_BUCKET": bucket,
            "MEDIA_STORAGE_BUCKET": bucket,
        }


def _still_emptying(resp: requests.Response) -> bool:
    """Supabase refuses to delete a bucket that still holds objects (409 / "not empty")."""
    return resp.status_code in (400, 409) and "not empty" in (resp.text or "").lower()


def _is_missing(resp: requests.Response) -> bool:
    """Supabase reports a missing bucket as 404, or 400 with "not found" in the body."""
    return resp.status_code == 404 or (
        resp.status_code == 400 and "not found" in (resp.text or "").lower()
    )
