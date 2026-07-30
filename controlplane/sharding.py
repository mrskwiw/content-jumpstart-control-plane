"""DB org-shard selection for the warm-pool refill worker (Q4 multi-org sharding).

Each tenant database goes on a Supabase organization, and each org has a
project-count ceiling. To keep the pool filling as orgs fill up, the refill
worker (CP-c) spreads new slots across several configured orgs and skips any org
already at capacity. This is that selection strategy — round-robin with a
per-org headroom check.

The current per-org slot count is injected (``count_for``) so this composes
without a live registry query in tests; prod wires it to a registry
count-by-shard. Returns ``None`` when EVERY org is at capacity — the worker then
alerts (no headroom, provision a new org / raise the ceiling) rather than
silently failing.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence


class ShardPicker:
    """Round-robin org selection, skipping orgs at/over capacity."""

    def __init__(
        self,
        orgs: Sequence[str],
        *,
        capacity: int,
        count_for: Callable[[str], int],
    ) -> None:
        if not orgs:
            raise ValueError("at least one org shard is required")
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self._orgs = list(orgs)
        self._capacity = capacity
        self._count_for = count_for
        self._cursor = 0

    def pick(self) -> str | None:
        """Return the next org with headroom, or None if all are full."""
        n = len(self._orgs)
        for _ in range(n):
            org = self._orgs[self._cursor % n]
            self._cursor += 1
            if self._count_for(org) < self._capacity:
                return org
        return None

    def has_headroom(self) -> bool:
        return any(self._count_for(org) < self._capacity for org in self._orgs)
