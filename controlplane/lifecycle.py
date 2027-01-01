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
from provisioning.storage import bucket_for_slot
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
        # The registry stores no bucket or login; both are named after the slot.
        # They are this slot's own only if provisioning completed, which is what
        # render_service_id records (record_provisioned sets it, past the storage
        # steps). A FAILED row, e.g. one refused because the slot's bucket already
        # existed, must never reap that bucket. Deleting a missing one is a no-op,
        # so a slot provisioned without storage is fine.
        storage_bucket=bucket_for_slot(inst.id) if inst.render_service_id else None,
        storage_login_created=bool(inst.render_service_id),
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
        registry.record_event(
            "deprovision_failed", instance_id=instance_id, detail={"error": str(exc)}
        )
        registry.mark_failed(instance_id, f"deprovision failed: {exc}")
        raise
    registry.mark_deprovisioned(instance_id)
    registry.record_event("deprovisioned", instance_id=instance_id)
