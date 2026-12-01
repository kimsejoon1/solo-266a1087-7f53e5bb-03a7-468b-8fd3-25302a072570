"""Solver tests, including a brute-force cross-check on small instances."""

from __future__ import annotations

import itertools
import random

import pytest

from app.solver import PlanError, PlanItem, solve, validate_plan_against_items


def make_items(spec):
    """spec: list of (name, volume, position_on_volume, size) in delivery order."""
    order_by_volume: dict[str, list[int]] = {}
    for index, (_, volume, _, _) in enumerate(spec):
        order_by_volume.setdefault(volume, []).append(index)
    positions: dict[int, int] = {}
    for volume, indices in order_by_volume.items():
        indices.sort(key=lambda i: spec[i][2])
        for position, index in enumerate(indices):
            positions[index] = position
    items = []
    for index, (name, volume, _, size) in enumerate(spec):
        items.append(
            PlanItem(
                index=index,
                file_id=f"{volume}:{name}",
                name=name,
                volume_id=volume,
                volume_label=volume.upper(),
                offset=1000 + positions[index] * 100,
                size=size,
                sha256="0" * 64,
                position=positions[index],
            )
        )
    return items


def brute_force_min_mounts(spec, staging_limit):
    """Exhaustively enumerate read orders for tiny instances.

    A read order is a permutation of files compatible with the tape order; it
    determines which mount each file is read under (a new mount is required
    when the file's volume differs from the previous one, or when its position
    on the same volume moved backwards).  Staging evolves by replaying the
    read order and delivering in the requested order as soon as possible.
    """
    items = make_items(spec)
    count = len(items)
    offsets = [item.offset for item in items]
    volumes = [item.volume_id for item in items]
    sizes = [item.size for item in items]

    if max(sizes) > staging_limit:
        return None

    best = None
    for perm in itertools.permutations(range(count)):
        mounts = 0
        current_volume = None
        cursor = -1
        staged = set()
        staged_bytes = 0
        delivered = 0
        possible = True
        for index in perm:
            if volumes[index] != current_volume:
                mounts += 1
                current_volume = volumes[index]
                cursor = -1
            elif offsets[index] < cursor:
                mounts += 1
                cursor = -1
            if offsets[index] < cursor:
                possible = False
                break
            cursor = offsets[index] + sizes[index]
            staged.add(index)
            staged_bytes += sizes[index]
            if staged_bytes > staging_limit:
                possible = False
                break
            while delivered in staged:
                staged.remove(delivered)
                staged_bytes -= sizes[delivered]
                delivered += 1
        if not possible or delivered != count:
            continue
        if best is None or mounts < best:
            best = mounts
    return best


def test_trivial_single_file():
    items = make_items([("a", "v1", 0, 100)])
    result = solve(items, staging_limit=100)
    assert result["feasible"]
    assert result["min_mounts"] == 1
    assert result["peak_staging"] == 100
    validate_plan_against_items(result["plan"], items, 100)


def test_staging_too_small_reports_minimum():
    items = make_items([("a", "v1", 0, 100), ("b", "v1", 1, 250)])
    result = solve(items, staging_limit=200)
    assert not result["feasible"]
    assert result["reason"] == "staging_too_small"
    assert result["min_staging"] == 250


def test_forward_order_single_mount():
    items = make_items(
        [("a", "v1", 0, 100), ("b", "v1", 1, 100), ("c", "v1", 2, 100)]
    )
    result = solve(items, staging_limit=100)
    assert result["feasible"]
    assert result["min_mounts"] == 1
    assert result["peak_staging"] == 100
    validate_plan_against_items(result["plan"], items, 100)


def test_backward_tape_order_needs_remount_or_staging():
    """Deliver the later tape member before the earlier one."""
    spec = [("late", "v1", 1, 100), ("early", "v1", 0, 100)]
    items = make_items(spec)
    # With only one file of staging room a remount is unavoidable.
    tight = solve(items, staging_limit=100)
    assert tight["feasible"]
    assert tight["min_mounts"] == 2
    validate_plan_against_items(tight["plan"], items, 100)

    # Enough staging lets both be read in tape order and delivered in the
    # requested order with a single mount.
    roomy = solve(items, staging_limit=200)
    assert roomy["feasible"]
    assert roomy["min_mounts"] == 1
    assert roomy["peak_staging"] == 200
    validate_plan_against_items(roomy["plan"], items, 200)


def test_mount_tradeoff_never_reads_backwards():
    spec = [("d2", "v1", 2, 50), ("d1", "v1", 1, 50), ("d0", "v1", 0, 50)]
    items = make_items(spec)
    result = solve(items, staging_limit=150)
    assert result["feasible"]
    assert result["min_mounts"] == 1  # read all three in tape order, then deliver
    validate_plan_against_items(result["plan"], items, 150)
    positions = [s["offset"] for s in result["plan"]["steps"] if s["type"] == "read"]
    assert positions == sorted(positions)


def test_multi_volume_minimum_mounts():
    spec = [("a", "v1", 0, 10), ("b", "v2", 0, 10), ("c", "v3", 0, 10)]
    items = make_items(spec)
    result = solve(items, staging_limit=10)
    assert result["feasible"]
    assert result["min_mounts"] == 3
    validate_plan_against_items(result["plan"], items, 10)


def test_reuse_volume_after_remount_is_extra_mount():
    spec = [("a", "v1", 0, 10), ("b", "v2", 0, 10), ("c", "v1", 1, 10)]
    items = make_items(spec)
    result = solve(items, staging_limit=10)
    assert result["feasible"]
    assert result["min_mounts"] == 3


def test_duplicate_and_too_many_selection_rejected():
    items = make_items([("a", "v1", 0, 10)])
    with pytest.raises(PlanError):
        solve([], 100)
    with pytest.raises(PlanError):
        solve(items * 9, 10)


@pytest.mark.parametrize("seed", range(25))
def test_solver_matches_brute_force(seed):
    rng = random.Random(seed)
    file_count = rng.randint(1, 5)
    spec = []
    for index in range(file_count):
        volume = rng.choice(["v1", "v2"])
        position = rng.randint(0, 2)
        size = rng.choice([10, 20, 30, 40])
        spec.append((f"f{index}", volume, position, size))
    # De-duplicate (volume, position) pairs by giving each file a unique slot.
    used = set()
    cleaned = []
    for name, volume, position, size in spec:
        while (volume, position) in used:
            position += 1
        used.add((volume, position))
        cleaned.append((name, volume, position, size))
    items = make_items(cleaned)
    staging_limit = rng.choice([10, 20, 40, 60, 100, 200])

    expected = brute_force_min_mounts(cleaned, staging_limit)
    result = solve(items, staging_limit)
    if expected is None:
        assert not result["feasible"]
    else:
        assert result["feasible"], (cleaned, staging_limit)
        assert result["min_mounts"] == expected, (cleaned, staging_limit)
        validate_plan_against_items(result["plan"], items, staging_limit)


def make_raw_items(rows):
    """rows: (name, volume, offset, size) in delivery order; offsets may be
    non-monotonic or overlapping within a volume."""
    return [
        PlanItem(
            index=index,
            file_id=f"{volume}:{name}",
            name=name,
            volume_id=volume,
            volume_label=volume.upper(),
            offset=offset,
            size=size,
            sha256="0" * 64,
        )
        for index, (name, volume, offset, size) in enumerate(rows)
    ]


def test_offsets_are_the_forward_cursor_not_member_order():
    """Regression: forward movement must use byte offsets, not member ordinals.

    ``f2`` is the third member in tape order but sits at a lower offset than
    ``f1``; a solver keyed on ordinals would wrongly treat it as reachable
    forward and emit an impossible plan.
    """
    rows = [
        ("f0", "v1", 512, 100),
        ("f1", "v1", 1_012, 100),
        ("f2", "v1", 400, 100),
    ]
    items = make_raw_items(rows)
    roomy = solve(items, staging_limit=300)
    assert roomy["feasible"]
    validate_plan_against_items(roomy["plan"], items, 300)
    # All three fit in staging, so tape order (f2, f0, f1) is read then all
    # three are delivered: one mount.
    assert roomy["min_mounts"] == 1
    read_offsets = [s["offset"] for s in roomy["plan"]["steps"] if s["type"] == "read"]
    assert read_offsets == [400, 512, 1_012]
    assert [
        s["delivery_index"]
        for s in roomy["plan"]["steps"]
        if s["type"] == "deliver"
    ] == [1, 2, 3]

    # With room for only one file, delivering f0, f1, then f2 requires a second
    # mount to return to f2, which sits behind the head after f1.
    tight = solve(make_raw_items(rows), staging_limit=100)
    assert tight["feasible"]
    validate_plan_against_items(tight["plan"], make_raw_items(rows), 100)
    assert tight["min_mounts"] == 2


def test_plan_is_deterministic():
    spec = [("a", "v1", 0, 10), ("b", "v2", 0, 10), ("c", "v1", 1, 10)]
    items = make_items(spec)
    first = solve(items, 20)["plan"]
    second = solve(items, 20)["plan"]
    assert first == second
