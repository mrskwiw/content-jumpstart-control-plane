"""Shared Supabase Storage: one private bucket and one scoped login per instance.

Tenant databases are Neon, so an instance has no Supabase project of its own to
keep deliverable files in (instance BUGS #344). Instead every instance gets a
private bucket in one platform-owned Supabase project, named after its slot.

**Instances never receive the project's service key.** Each one gets its own
Supabase Auth user, created here with the service role, whose ``app_metadata``
names its bucket. Only the service role can write ``app_metadata``, and the
project's storage policies (``shared_storage_setup.sql``) let a user touch
objects in that one bucket only. A leaked instance credential therefore exposes
one tenant's files, not all of them, and is revoked by deleting that user.

The bucket per instance matters for a second reason too: an instance's workspace
wipe deletes every ``deliverables/`` object in its bucket.

The service key is a platform secret with access to every bucket; it is never
logged, and error text carries only the API's own response body.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import secrets
import time
import uuid
from collections.abc import Callable

import requests

from provisioning.errors import ProvisioningError, ProvisioningStep, ResourceNotCreated

logger = logging.getLogger(__name__)

_MAX_BODY = 300
# A bucket can still refuse deletion for a moment after its last object goes
# (an upload that raced the teardown). Retry briefly on "not empty".
_DELETE_DELAYS_S = (1.0, 2.0, 4.0, 8.0)
_LIST_PAGE = 1000
_DELETE_BATCH = 100
# Instance logins are never mailed: confirmed at creation, sign-ups are off.
# ``.invalid`` is reserved (RFC 2606), so the address can never reach anyone.
_EMAIL_DOMAIN = "storage.invalid"
# Fixed namespace so an instance's Auth user id is derivable from its slot id:
# teardown needs no stored id, and a retried provision finds the same user.
_USER_NAMESPACE = uuid.UUID("5d0c2a5e-8b1f-4f57-9a57-3c3f1b0e7a11")

STORAGE_ENV_KEYS = frozenset(
    {
        "SUPABASE_URL",
        "SUPABASE_ANON_KEY",
        "SUPABASE_STORAGE_EMAIL",
        "SUPABASE_STORAGE_PASSWORD",
        "DELIVERABLE_STORAGE_BUCKET",
        "MEDIA_STORAGE_BUCKET",
        # Never set for a shared-storage instance; reserved so extra_env can't add it.
        "SUPABASE_SERVICE_KEY",
    }
)


def check_public_key(anon_key: str, service_key: str) -> None:
    """Refuse an instance-facing key that is not the project's public key.

    ``anon_key`` goes to every instance, so a privileged key pasted there by
    mistake would hand every tenant the key to all buckets. Accept only a
    publishable key (``sb_publishable_…``) or a legacy JWT whose role is ``anon``.

    Raises:
        ValueError: the key is the service key, a secret key, or not recognisably
            public.
    """
    if anon_key == service_key:
        raise ValueError("STORAGE_SUPABASE_ANON_KEY is the service key")
    if anon_key.startswith("sb_publishable_"):
        return
    if anon_key.startswith("sb_secret_"):
        raise ValueError("STORAGE_SUPABASE_ANON_KEY is a secret key, not the publishable one")
    parts = anon_key.split(".")
    role = None
    if len(parts) == 3:
        try:
            claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            role = claims.get("role") if isinstance(claims, dict) else None
        except (binascii.Error, ValueError):
            role = None
    if role != "anon":
        raise ValueError(
            "STORAGE_SUPABASE_ANON_KEY must be the project's publishable key or its legacy "
            f"anon key (got a key with role {role!r})"
        )


def bucket_for_slot(slot_id: str) -> str:
    """The instance's bucket name: its slot id (``slot-<hex>``, valid as a bucket id)."""
    return slot_id


def storage_user_id(slot_id: str) -> str:
    """The instance's Auth user id, derived from its slot id."""
    return str(uuid.uuid5(_USER_NAMESPACE, slot_id))


def storage_user_email(slot_id: str) -> str:
    """The instance's Auth login."""
    return f"{slot_id}@{_EMAIL_DOMAIN}"


class SupabaseStorageProvider:
    """Manages per-instance buckets and scoped logins in a shared Supabase project."""

    def __init__(
        self,
        base_url: str,
        service_key: str,
        anon_key: str,
        *,
        http_timeout: float = 30.0,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Construct the provider.

        Args:
            base_url: the shared project's URL, e.g. ``https://<ref>.supabase.co``.
            service_key: its service-role key (secret; stays in the control plane).
            anon_key: its public anon or publishable key, handed to instances.
            http_timeout: per-request timeout in seconds.
            session: injectable for tests.
            sleep: injectable for tests (bucket-delete retries).

        Raises:
            ValueError: ``anon_key`` is not a public key (see :func:`check_public_key`).
        """
        check_public_key(anon_key, service_key)
        self.base_url = base_url.rstrip("/")
        self.anon_key = anon_key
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

    def env_keys(self) -> frozenset[str]:
        """Every env key this provider owns on an instance."""
        return STORAGE_ENV_KEYS

    def _call(
        self,
        method: str,
        path: str,
        step: ProvisioningStep,
        action: str,
        json: object | None = None,
    ) -> requests.Response:
        try:
            return self._session.request(
                method, f"{self.base_url}/{path}", timeout=self._timeout, json=json
            )
        except requests.RequestException as exc:
            raise ProvisioningError(step, f"{action}: {type(exc).__name__}", cause=exc) from exc

    @staticmethod
    def _fail(step: ProvisioningStep, action: str, resp: requests.Response) -> ProvisioningError:
        body = (resp.text or "")[:_MAX_BODY]
        return ProvisioningError(step, f"{action}: HTTP {resp.status_code} {body}".rstrip())

    @staticmethod
    def _create_failed(
        step: ProvisioningStep, action: str, resp: requests.Response
    ) -> ProvisioningError:
        """A failed create: definite (4xx, nothing made) or ambiguous (5xx)."""
        body = (resp.text or "")[:_MAX_BODY]
        message = f"{action}: HTTP {resp.status_code} {body}".rstrip()
        if 400 <= resp.status_code < 500:
            return ResourceNotCreated(step, message)
        return ProvisioningError(step, message)

    # ── buckets ──────────────────────────────────────────────────────────────

    def create_bucket(self, name: str) -> None:
        """Create a private bucket. One that already exists is an error, not adopted.

        A refusal (4xx) raises :class:`ResourceNotCreated`; a lost answer (timeout,
        5xx) raises plain :class:`ProvisioningError`, since the bucket may exist.

        Every provision attempt has a fresh slot id, so an existing bucket belongs
        to someone else (or an earlier attempt's leftovers). Adopting it would put
        it in this attempt's record, and a later failure would then reap it, files
        and all. The partial record names no bucket, so the reaper leaves it alone.
        """
        action = f"create bucket {name}"
        resp = self._call(
            "POST",
            "storage/v1/bucket",
            ProvisioningStep.CREATE_BUCKET,
            action,
            json={"id": name, "name": name, "public": False},
        )
        if resp.ok:
            logger.info("storage bucket created name=%s", name)
            return
        raise self._create_failed(ProvisioningStep.CREATE_BUCKET, action, resp)

    def _object_keys(self, bucket: str, action: str) -> list[str]:
        """Every object key in the bucket (the list API returns one folder level)."""
        keys: list[str] = []
        folders = [""]
        while folders:
            folder = folders.pop()
            offset = 0
            while True:
                resp = self._call(
                    "POST",
                    f"storage/v1/object/list/{bucket}",
                    ProvisioningStep.DELETE_BUCKET,
                    action,
                    json={"prefix": folder, "limit": _LIST_PAGE, "offset": offset},
                )
                if _is_missing(resp):
                    return []
                if not resp.ok:
                    raise self._fail(ProvisioningStep.DELETE_BUCKET, action, resp)
                entries = resp.json() or []
                for entry in entries:
                    path = f"{folder}/{entry['name']}" if folder else entry["name"]
                    (keys if entry.get("id") else folders).append(path)
                if len(entries) < _LIST_PAGE:
                    break
                offset += len(entries)
        return keys

    def delete_bucket(self, name: str) -> None:
        """Delete every object, then the bucket; a missing bucket is fine.

        Objects are deleted here rather than with the "empty bucket" call, which
        Supabase only queues ("may take up to an hour"), so the delete right
        after it would fail on any bucket holding real deliverables.
        """
        action = f"delete bucket {name}"
        keys = self._object_keys(name, action)
        for start in range(0, len(keys), _DELETE_BATCH):
            resp = self._call(
                "DELETE",
                f"storage/v1/object/{name}",
                ProvisioningStep.DELETE_BUCKET,
                action,
                json={"prefixes": keys[start : start + _DELETE_BATCH]},
            )
            if not resp.ok and not _is_missing(resp):
                raise self._fail(ProvisioningStep.DELETE_BUCKET, action, resp)
        for delay in (*_DELETE_DELAYS_S, None):
            resp = self._call(
                "DELETE", f"storage/v1/bucket/{name}", ProvisioningStep.DELETE_BUCKET, action
            )
            if resp.ok or _is_missing(resp):
                logger.info("storage bucket deleted name=%s objects=%d", name, len(keys))
                return
            if delay is None or not _still_holds_objects(resp):
                break
            self._sleep(delay)
        # The caller records the reap as failed, which keeps the slot visible and
        # retryable; a retry lists and deletes whatever arrived since.
        raise self._fail(ProvisioningStep.DELETE_BUCKET, action, resp)

    # ── the instance's scoped login ──────────────────────────────────────────

    def create_instance_credentials(self, slot_id: str, bucket: str) -> dict[str, str]:
        """Create the instance's Auth user and return its env vars.

        An existing user for the slot is an error, not reset: like the bucket, it
        can only come from something other than this attempt. Failures are
        reported as in :meth:`create_bucket`. The returned env is the only copy
        of the password.
        """
        action = f"create storage user for {slot_id}"
        user_id = storage_user_id(slot_id)
        password = secrets.token_urlsafe(32)
        attrs = {
            "email": storage_user_email(slot_id),
            "password": password,
            "email_confirm": True,
            # Read by the storage policies; only the service role can change it.
            "app_metadata": {"storage_bucket": bucket},
        }
        resp = self._call(
            "POST",
            "auth/v1/admin/users",
            ProvisioningStep.CREATE_STORAGE_USER,
            action,
            json={"id": user_id, **attrs},
        )
        if not resp.ok:
            raise self._create_failed(ProvisioningStep.CREATE_STORAGE_USER, action, resp)
        logger.info("storage user created slot=%s", slot_id)
        return {
            "SUPABASE_URL": self.base_url,
            "SUPABASE_ANON_KEY": self.anon_key,
            "SUPABASE_STORAGE_EMAIL": storage_user_email(slot_id),
            "SUPABASE_STORAGE_PASSWORD": password,
            # Deliverables (BUGS #344) and generated media share the instance's bucket.
            "DELIVERABLE_STORAGE_BUCKET": bucket,
            "MEDIA_STORAGE_BUCKET": bucket,
        }

    def delete_instance_credentials(self, slot_id: str) -> None:
        """Delete the instance's Auth user (revoking its access); missing is fine."""
        action = f"delete storage user for {slot_id}"
        resp = self._call(
            "DELETE",
            f"auth/v1/admin/users/{storage_user_id(slot_id)}",
            ProvisioningStep.DELETE_STORAGE_USER,
            action,
        )
        if resp.ok or resp.status_code == 404:
            logger.info("storage user deleted slot=%s", slot_id)
            return
        raise self._fail(ProvisioningStep.DELETE_STORAGE_USER, action, resp)


def _still_holds_objects(resp: requests.Response) -> bool:
    """Supabase refuses to delete a bucket that still holds objects (409 / "not empty")."""
    return resp.status_code in (400, 409) and "not empty" in (resp.text or "").lower()


def _is_missing(resp: requests.Response) -> bool:
    """Supabase reports a missing bucket as 404, or 400 with "not found" in the body."""
    return resp.status_code == 404 or (
        resp.status_code == 400 and "not found" in (resp.text or "").lower()
    )
