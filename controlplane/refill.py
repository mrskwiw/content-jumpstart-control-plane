"""Warm-pool refill worker (CP-c).

Keeps ``target`` blank, claimable slots ready so a paid signup is served
instantly (spec-control-plane.md §6.1). One pass provisions slots until the pool
(AVAILABLE + in-flight PROVISIONING) reaches ``target`` — bounded by a hard
attempt cap so a persistent provisioning failure can't spin forever silently.

Provisioning uses :func:`provision_or_reap` so a failed attempt never strands
half-created cloud resources. Each slot is placed on a DB org shard chosen by the
injected ``shard_picker`` (Q4 sharding) and gets a deterministic id →
``slot-<uuid>`` used for both the registry row and the cloud resource names.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable

from controlplane.models import InstanceState
from controlplane.registry import RegistryService
from controlplane.secrets import SecretStore
from provisioning.config import PlatformConfig, SlotSpec
from provisioning.errors import ProvisioningError
from provisioning.interfaces import DatabaseProvider, DnsProvider, HostProvider, StorageProvider
from provisioning.orchestrator import deprovision_instance, provider_slug, provision_or_reap
from provisioning.types import InstanceRecord

logger = logging.getLogger(__name__)

# Slots that count toward the pool target (ready or becoming ready).
_POOL_STATES = (InstanceState.AVAILABLE, InstanceState.PROVISIONING)


def _checkpointer(registry: RegistryService, instance_id: str) -> Callable[[InstanceRecord], None]:
    """Persist a slot's storage claims as provisioning makes them (crash-safe)."""

    def checkpoint(rec: InstanceRecord) -> None:
        registry.record_storage_ownership(instance_id, rec)

    return checkpoint


def _new_slot_id() -> str:
    return f"slot-{uuid.uuid4().hex}"


def refill_pool(
    *,
    target: int,
    registry: RegistryService,
    cfg: PlatformConfig,
    db: DatabaseProvider,
    host: HostProvider,
    dns: DnsProvider,
    shard_picker: Callable[[], str | None],
    secret_store: SecretStore | None = None,
    make_slot_id: Callable[[], str] = _new_slot_id,
    max_attempts: int | None = None,
    storage: StorageProvider | None = None,
) -> int:
    """Provision blank slots until the pool reaches ``target``; return the count added.

    Bounded by ``max_attempts`` (default ``target * 3``) so repeated provisioning
    failures surface as a stalled pool + logs rather than an infinite loop.

    ``secret_store`` receives each slot's provisioned DSN under its ``secret_ref``
    *before* the slot is recorded AVAILABLE — the claim flow later resolves that ref
    back to an :class:`InstanceWriter`, so a slot with no stored DSN is unclaimable.
    If the store write fails, the just-provisioned cloud resources are reaped and the
    slot is marked FAILED rather than left AVAILABLE-but-unusable. It is optional only
    so existing tests can omit it; production always injects one.
    """
    added = 0
    attempts = 0
    cap = max_attempts if max_attempts is not None else max(target * 3, 1)

    while registry.count_slots(_POOL_STATES) < target and attempts < cap:
        attempts += 1
        shard = shard_picker()
        slot_id = make_slot_id()
        subdomain = f"{slot_id}.{cfg.subdomain_zone}"

        inst = registry.create_pool_instance(
            # Derived from the injected provider, never hardcoded: this used to say
            # "supabase" literally, which silently mislabelled every slot after the
            # Neon swap (the row is written BEFORE provisioning, so it can't come
            # from the result record yet).
            db_provider=provider_slug(db),
            db_org_shard=shard,
            subdomain_fqdn=subdomain,
            slot_id=slot_id,
        )
        registry.record_event("provision_start", instance_id=inst.id, detail={"shard": shard})
        slot = SlotSpec(slot_id=slot_id, subdomain_fqdn=subdomain, db_shard=shard)
        try:
            record = provision_or_reap(
                cfg,
                slot,
                db,
                host,
                dns,
                storage=storage,
                checkpoint=_checkpointer(registry, inst.id),
            )
        except ProvisioningError as exc:
            # A failed checkpoint write (wrapped into this error) leaves the session
            # needing a rollback; committed claims are unaffected.
            registry.session.rollback()
            # Whatever the immediate reap could not delete stays on the row, in the
            # same commit as FAILED. (A registry outage outlasting this handler still
            # leaves the row PROVISIONING: abandoned-row reconciliation is TODO.)
            registry.mark_failed(inst.id, str(exc), storage_record=exc.partial)
            registry.record_event(
                "provision_failed", instance_id=inst.id, detail={"step": exc.step.value}
            )
            logger.warning("pool provision failed slot=%s step=%s", slot_id, exc.step.value)
            continue

        secret_ref = f"secret://{slot_id}/dsn"
        if secret_store is not None:
            dsn = record.db_connection_string or ""
            try:
                secret_store.put(secret_ref, dsn)
            except Exception as exc:  # noqa: BLE001 — any store failure ⇒ reap, don't strand
                registry.mark_failed(inst.id, f"secret store write failed: {exc}")
                registry.record_event(
                    "provision_failed", instance_id=inst.id, detail={"step": "store_secret"}
                )
                try:
                    deprovision_instance(record, db, host, dns, storage=storage)
                except ProvisioningError:
                    logger.error("reap after secret-store failure INCOMPLETE slot=%s", slot_id)
                # Success or not, the row must match what is left (the checkpoints
                # recorded both claims before the store write).
                registry.record_storage_ownership(inst.id, record)
                logger.error("secret-store write failed slot=%s — slot reaped", slot_id)
                continue

        registry.record_provisioned(inst.id, record, secret_ref=secret_ref)
        registry.record_event("pool_available", instance_id=inst.id)
        added += 1

    if registry.count_slots(_POOL_STATES) < target:
        logger.error(
            "pool below target after refill: %d/%d (attempts=%d)",
            registry.count_slots(_POOL_STATES),
            target,
            attempts,
        )
    return added
