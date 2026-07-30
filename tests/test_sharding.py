"""CP-c/Q4 — ShardPicker: round-robin org selection with per-org headroom."""

from __future__ import annotations

import pytest

from controlplane.sharding import ShardPicker


def test_round_robin_across_orgs():
    picker = ShardPicker(["o1", "o2", "o3"], capacity=100, count_for=lambda _o: 0)
    assert [picker.pick() for _ in range(4)] == ["o1", "o2", "o3", "o1"]


def test_skips_full_org():
    counts = {"o1": 100, "o2": 5, "o3": 100}  # only o2 has room
    picker = ShardPicker(["o1", "o2", "o3"], capacity=100, count_for=lambda o: counts[o])
    assert [picker.pick() for _ in range(3)] == ["o2", "o2", "o2"]


def test_all_full_returns_none():
    picker = ShardPicker(["o1", "o2"], capacity=10, count_for=lambda _o: 10)
    assert picker.pick() is None
    assert picker.has_headroom() is False


def test_has_headroom_true_when_any_room():
    counts = {"o1": 10, "o2": 3}
    picker = ShardPicker(["o1", "o2"], capacity=10, count_for=lambda o: counts[o])
    assert picker.has_headroom() is True


def test_capacity_boundary_is_exclusive():
    # exactly at capacity is FULL; one below has room
    picker_full = ShardPicker(["o1"], capacity=5, count_for=lambda _o: 5)
    assert picker_full.pick() is None
    picker_room = ShardPicker(["o1"], capacity=5, count_for=lambda _o: 4)
    assert picker_room.pick() == "o1"


def test_rejects_empty_orgs_or_bad_capacity():
    with pytest.raises(ValueError):
        ShardPicker([], capacity=10, count_for=lambda _o: 0)
    with pytest.raises(ValueError):
        ShardPicker(["o1"], capacity=0, count_for=lambda _o: 0)
