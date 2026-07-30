"""Fleet migration orchestrator (FLEET-MIGRATE / FM-4).

Self-serve makes "psql each customer DB by hand" untenable, so the control plane
applies schema migrations across the whole fleet. This iterates the registry's
live instances and applies migrations to each — with **partial-failure
isolation**: one instance failing (bad DB, connectivity) never stops the rest;
it's recorded and reported for retry, and its resulting schema version is tracked
so drift is visible.

``migrate_one`` (instance → resulting schema version) is injected — prod resolves
the instance's ``secret_ref`` → DSN and runs ``alembic upgrade head`` (FM-1..3);
tests pass a fake. Keeping it injected lets this fleet-loop be unit-tested without
Alembic or live DBs.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from controlplane.models import Instance, InstanceState
from controlplane.registry import RegistryService

# Slots worth migrating: live customer instances + ready pool slots.
_MIGRATABLE_STATES = (InstanceState.AVAILABLE, InstanceState.ASSIGNED)


@dataclass
class FleetMigrateReport:
    migrated: list[str] = field(default_factory=list)  # instance ids upgraded
    failed: dict[str, str] = field(default_factory=dict)  # instance_id -> error
    total: int = 0

    @property
    def ok(self) -> bool:
        return not self.failed


def migrate_fleet(
    registry: RegistryService,
    *,
    migrate_one: Callable[[Instance], str],
    states: Sequence[InstanceState] = _MIGRATABLE_STATES,
) -> FleetMigrateReport:
    """Apply migrations across the fleet; return a per-instance outcome report.

    A failure on one instance is isolated: it's recorded (``migration_failed``
    event + report) and the loop continues. Never raises for a single instance's
    failure — the report carries the failures for retry/alerting.
    """
    report = FleetMigrateReport()
    for inst in registry.list_instances(states):
        report.total += 1
        try:
            version = migrate_one(inst)
        except Exception as exc:  # noqa: BLE001 — isolate per-instance failure
            report.failed[inst.id] = str(exc)
            registry.record_event(
                "migration_failed", instance_id=inst.id, detail={"error": str(exc)}
            )
            continue
        registry.set_schema_version(inst.id, version)
        registry.record_event("migrated", instance_id=inst.id, detail={"version": version})
        report.migrated.append(inst.id)
    return report
