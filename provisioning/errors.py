"""Typed errors raised by the provisioning library.

The library **never** calls ``sys.exit`` (that was the interactive script's
habit and is fatal for an importable library). Instead every failure raises a
:class:`ProvisioningError` that names the step that failed and — crucially —
carries the **partial** :class:`~provisioning.types.InstanceRecord` so the
caller can reap whatever was already created (spec §3.3, §3.4).
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # avoid a runtime import cycle; only needed for type hints
    from provisioning.types import InstanceRecord


class ProvisioningStep(str, Enum):
    """The discrete steps of a provision/deprovision, for error attribution."""

    CREATE_DB = "create_db"
    WAIT_DB = "wait_db"
    APPLY_SCHEMA = "apply_schema"
    CONNECTION_STRING = "connection_string"
    CREATE_SERVICE = "create_service"
    CREATE_DNS = "create_dns"
    ADD_DOMAIN = "add_domain"
    WAIT_CERT = "wait_cert"
    WAIT_HEALTHY = "wait_healthy"
    DELETE_DB = "delete_db"
    DELETE_SERVICE = "delete_service"
    DELETE_DNS = "delete_dns"
    CREATE_BUCKET = "create_bucket"
    DELETE_BUCKET = "delete_bucket"
    CREATE_STORAGE_USER = "create_storage_user"
    DELETE_STORAGE_USER = "delete_storage_user"


class ProvisioningError(Exception):
    """A provisioning/deprovisioning step failed.

    Args:
        step: which :class:`ProvisioningStep` failed.
        message: human-readable detail (must not contain secrets).
        cause: the underlying exception, if any (chained via ``__cause__`` too).
        partial: the partially-filled record for reaping already-created
            resources — ``None`` when nothing was created yet.
    """

    def __init__(
        self,
        step: ProvisioningStep,
        message: str,
        *,
        cause: BaseException | None = None,
        partial: InstanceRecord | None = None,
    ) -> None:
        super().__init__(f"[{step.value}] {message}")
        self.step: ProvisioningStep = step
        self.cause: BaseException | None = cause
        self.partial: InstanceRecord | None = partial
        if cause is not None:
            self.__cause__ = cause


class ProvisioningTimeout(ProvisioningError):
    """A step exceeded its timeout (DB not ready, cert not issued, unhealthy)."""


class ResourceNotCreated(ProvisioningError):
    """A create call was definitely refused (a 4xx answer): nothing was made.

    Distinct from a plain :class:`ProvisioningError` on a create, which may be a
    lost response (timeout, 5xx) after the resource was in fact created. Only
    this one lets the caller drop its provisional claim to the resource.
    """
