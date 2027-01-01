"""Deprovision lifecycle (CP-g core): tear down a slot and reclaim its resources.

Used for cancellation (after a grace/export window) and for reaping a slot the
control plane no longer wants. Composes the registry state machine (CP-a) with
the provisioning **reaper** (``deprovision_instance``, S-01.1) which best-effort
deletes the DB + host service + DNS record.

The reaper is injected as ``reap`` so this composes without the secrets manager /
live providers (CP-h): tests pass a fake; prod resolves ``instance.secret_ref`` →
providers and calls ``deprovision_instance`` on the reconstructed record.
"""

from __future__ import annotations

from collections.abc import Callable

from controlplane.models import Instance
from controlplane.registry import RegistryService
from provisioning.types import CertStatus, InstanceRecord


def _record_from_instance(inst: Instance) -> InstanceRecord:
    """Reconstruct the reapable identifiers the provisioning reaper needs."""
    return InstanceRecord(
        slot_id=inst.id,
        db_provider=inst.db_provider,
        db_ref=inst.db_project_ref,
        db_region=inst.db_region,
        db_shard=inst.db_org_shard,
        render_service_id=inst.render_service_id,
        render_service_url=inst.render_service_url,
        subdomain_fqdn=inst.subdomain_fqdn,
        dns_record_id=inst.dns_record_id,
        # Only the storage the registry says this slot owns.
        storage_bucket=inst.storage_bucket,
        storage_login_created=bool(inst.storage_login_created),
        cert_status=CertStatus.ISSUED,
    )


def deprovision_claimed(
    registry: RegistryService,
    instance_id: str,
    *,
    reap: Callable[[InstanceRecord], None],
) -> None:
    """Deprovision a slot: DEPROVISIONING → reap resources → DEPROVISIONED.

    On a reap failure the slot is marked FAILED (retryable) with the error
    recorded, rather than DEPROVISIONED — so leaked cloud resources are visible
    and reclaimable, never silently lost.
    """
    inst = registry.get_instance(instance_id)
    registry.begin_deprovision(instance_id)
    record = _record_from_instance(inst)
    try:
        reap(record)
    except Exception as exc:  # noqa: BLE001 — surface + mark FAILED for retry
        # The reaper cleared what it deleted; keep the rest for the retry.
        registry.record_storage_ownership(instance_id, record)
        registry.record_event(
            "deprovision_failed", instance_id=instance_id, detail={"error": str(exc)}
        )
        registry.mark_failed(instance_id, f"deprovision failed: {exc}")
        raise
    registry.mark_deprovisioned(instance_id)
    registry.record_event("deprovisioned", instance_id=instance_id)
