"""Executor tests: forward-only reads, staging release, fault injection."""

from __future__ import annotations

import hashlib

import pytest

from app.executor import ExecutionError, execute_plan
from app.solver import PlanItem, solve


def plan_items(catalog, ids):
    return [
        PlanItem(
            index=index,
            file_id=catalog.files_by_id[fid].file_id,
            name=catalog.files_by_id[fid].name,
            volume_id=catalog.files_by_id[fid].volume_id,
            volume_label=catalog.files_by_id[fid].volume_label,
            offset=catalog.files_by_id[fid].offset,
            size=catalog.files_by_id[fid].size,
            sha256=catalog.files_by_id[fid].sha256,
        )
        for index, fid in enumerate(ids)
    ]


def run(catalog, ids, staging_limit, max_mounts=8, **kwargs):
    items = plan_items(catalog, ids)
    result = solve(items, staging_limit)
    assert result["feasible"], result
    plan = result["plan"]
    return execute_plan(
        catalog=catalog,
        plan=plan,
        selected=[catalog.files_by_id[fid] for fid in ids],
        staging_limit=staging_limit,
        max_mounts=max_mounts,
        **kwargs,
    )


def test_happy_path_delivers_bytes_in_order(catalog):
    ids = catalog.ordered_file_ids()
    record = run(catalog, ids, staging_limit=262_144)
    assert record.status == "delivered"
    assert [item.index for item in record.delivered.values()] == list(range(len(ids)))
    for index, fid in enumerate(ids):
        executed = next(item for item in record.delivered.values() if item.index == index)
        expected = catalog.files_by_id[fid]
        assert len(executed.data) == expected.size
        assert hashlib.sha256(executed.data).hexdigest() == expected.sha256
    assert record.peak_staging <= 262_144


def test_reads_never_move_backwards_on_a_volume(catalog):
    ids = catalog.ordered_file_ids()
    record = run(catalog, ids, staging_limit=262_144)
    position = 0
    mounted = None
    for step in record.steps:
        if step["type"] == "mount":
            mounted = step["volume_id"]
            position = 0
        elif step["type"] == "unmount":
            mounted = None
        elif step["type"] == "read_start":
            assert step["volume_id"] == mounted
            assert step["from"] >= position
            position = step["from"] + step["size"]
    assert mounted is None


def test_staging_never_exceeds_limit(catalog):
    ids = ["tape-a:atlas/design.md", "tape-a:atlas/drawing.dxf"]
    limit = 180_000
    record = run(catalog, ids, staging_limit=limit)
    assert record.peak_staging <= limit
    for step in record.steps:
        assert step["staging_bytes"] <= limit


def test_fault_stops_round_and_keeps_earlier_deliveries(catalog):
    ids = [
        "tape-a:atlas/design.md",
        "tape-a:atlas/drawing.dxf",
        "tape-b:atlas/model.step",
    ]
    record = run(
        catalog,
        ids,
        staging_limit=262_144,
        fault_file_id="tape-a:atlas/drawing.dxf",
    )
    assert record.status == "failed"
    assert record.failure["reason"] == "tape_read_error"
    assert record.failure["bytes_read"] == 90_000
    assert [item.name for item in record.delivered.values()] == ["atlas/design.md"]
    assert record.failure["staged_discarded"] == 0
    # The round stops: nothing after the abort was read.
    assert record.steps[-1]["type"] == "abort"
    assert not any(
        step["type"] == "read_start" and step["name"] == "atlas/model.step"
        for step in record.steps
    )


def test_fault_before_any_delivery_leaves_nothing(catalog):
    ids = ["tape-a:atlas/design.md", "tape-b:atlas/model.step"]
    record = run(
        catalog,
        ids,
        staging_limit=262_144,
        fault_file_id="tape-a:atlas/design.md",
    )
    assert record.status == "failed"
    assert record.delivered == {}


def test_fault_retains_staged_but_undelivered_bytes(catalog):
    # Delivery order asks for the later tape member first, so the early file
    # is staged and waiting when the second read faults.  The complete staged
    # file is preserved for a later resume and counts against the limit.
    ids = ["tape-a:atlas/drawing.dxf", "tape-a:atlas/design.md"]
    record = run(
        catalog,
        ids,
        staging_limit=200_000,
        fault_file_id="tape-a:atlas/drawing.dxf",
    )
    assert record.status == "failed"
    assert record.delivered == {}
    assert record.failure["staged_discarded"] == 0
    assert record.failure["staged_retained"] == 3_600
    assert record.resumable is True


def test_fault_at_default_halfway_point(catalog):
    ids = ["tape-a:atlas/drawing.dxf"]
    record = run(
        catalog,
        ids,
        staging_limit=200_000,
        fault_file_id=ids[0],
    )
    assert record.status == "failed"
    assert record.failure["bytes_read"] == catalog.files_by_id[ids[0]].size // 2
    assert record.delivered == {}


def test_execution_respects_mount_cap_by_construction(catalog):
    ids = ["tape-a:atlas/drawing.dxf", "tape-a:atlas/design.md"]
    items = plan_items(catalog, ids)
    plan = solve(items, staging_limit=180_000)["plan"]
    assert plan["mounts"] == 2
    with pytest.raises(ExecutionError):
        execute_plan(
            catalog=catalog,
            plan=plan,
            selected=[catalog.files_by_id[fid] for fid in ids],
            staging_limit=180_000,
            max_mounts=1,
        )


def test_fault_position_outside_file_rejected(catalog):
    ids = ["tape-a:atlas/design.md"]
    with pytest.raises(ExecutionError):
        run(
            catalog,
            ids,
            staging_limit=10_000,
            fault_file_id=ids[0],
            fault_after_bytes=99_999,
        )
