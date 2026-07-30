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
from provisioning.config import PlatformConfig, SlotSpec
from provisioning.errors import ProvisioningError
from provisioning.interfaces import DatabaseProvider, DnsProvider, HostProvider
from provisioning.orchestrator import provision_or_reap

logger = logging.getLogger(__name__)

# Slots that count toward the pool target (ready or becoming ready).
_POOL_STATES = (InstanceState.AVAILABLE, InstanceState.PROVISIONING)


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
    make_slot_id: Callable[[], str] = _new_slot_id,
    max_attempts: int | None = None,
) -> int:
    """Provision blank slots until the pool reaches ``target``; return the count added.

    Bounded by ``max_attempts`` (default ``target * 3``) so repeated provisioning
    failures surface as a stalled pool + logs rather than an infinite loop.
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
            db_provider="supabase",
            db_org_shard=shard,
            subdomain_fqdn=subdomain,
            slot_id=slot_id,
        )
        registry.record_event("provision_start", instance_id=inst.id, detail={"shard": shard})
        slot = SlotSpec(slot_id=slot_id, subdomain_fqdn=subdomain, db_shard=shard)
        try:
            record = provision_or_reap(cfg, slot, db, host, dns)
        except ProvisioningError as exc:
            registry.mark_failed(inst.id, str(exc))
            registry.record_event(
                "provision_failed", instance_id=inst.id, detail={"step": exc.step.value}
            )
            logger.warning("pool provision failed slot=%s step=%s", slot_id, exc.step.value)
            continue

        registry.record_provisioned(inst.id, record, secret_ref=f"secret://{slot_id}/dsn")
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
