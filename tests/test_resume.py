"""Resume-after-fault tests: retained state, direct vs remount, limits, isolation."""

from __future__ import annotations

import hashlib

import pytest

from app.executor import (
    ExecutionError,
    ResumeBlocked,
    TapeDrive,
    execute_plan,
    preview_resume,
    resume_plan,
)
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


def make_plan(catalog, ids, staging_limit):
    result = solve(plan_items(catalog, ids), staging_limit)
    assert result["feasible"], result
    return result["plan"]


def start(catalog, ids, *, staging_limit, max_mounts, drive, run_id="run-1", **kwargs):
    return execute_plan(
        catalog=catalog,
        plan=make_plan(catalog, ids, staging_limit),
        selected=[catalog.files_by_id[fid] for fid in ids],
        staging_limit=staging_limit,
        max_mounts=max_mounts,
        drive=drive,
        run_id=run_id,
        **kwargs,
    )


def resume(catalog, ids, record, *, drive):
    return resume_plan(
        record=record,
        catalog=catalog,
        selected=[catalog.files_by_id[fid] for fid in ids],
        drive=drive,
    )


TWO_TAPES = [
    "tape-a:atlas/design.md",
    "tape-a:atlas/drawing.dxf",
    "tape-b:atlas/model.step",
]


def test_fault_retains_delivered_staged_and_partial(catalog):
    # Delivery order wants the later member first: design.md is read and held
    # in staging while drawing.dxf is being read when the fault hits.
    ids = ["tape-a:atlas/drawing.dxf", "tape-a:atlas/design.md"]
    drive = TapeDrive()
    record = start(
        catalog,
        ids,
        staging_limit=200_000,
        max_mounts=4,
        drive=drive,
        fault_file_id="tape-a:atlas/drawing.dxf",
    )
    assert record.status == "failed"
    assert record.resumable is True
    # Complete staged file preserved and counted.
    assert list(record.staged) == [1]
    assert record.staged[1].size == 3_600
    # Partial bytes preserved and counted.
    assert record.partial["bytes_read"] == 90_000
    assert record.staging_held() == 93_600
    assert record.staging_held() <= record.staging_limit
    public = record.to_public()
    assert public["resume"]["retained"]["held_bytes"] == 93_600
    assert public["resume"]["retained"]["partial"]["bytes_read"] == 90_000
    # Nothing beyond the delivered file is downloadable.
    assert [item["name"] for item in public["delivered"]] == []


def test_direct_resume_reuses_head_and_finishes_plan(catalog):
    ids = ["tape-a:atlas/design.md", "tape-a:atlas/drawing.dxf", "tape-a:shared/glossary.txt"]
    drive = TapeDrive()
    record = start(
        catalog,
        ids,
        staging_limit=400_000,
        max_mounts=4,
        drive=drive,
        fault_file_id="tape-a:atlas/drawing.dxf",
        fault_after_bytes=90_000,
    )
    assert record.mounts_used == 1
    assert preview_resume(record, drive)["mode"] == "direct"
    before_mounts = record.mounts_used
    resume(catalog, ids, record, drive=drive)
    assert record.status == "delivered"
    assert record.mounts_used == before_mounts  # head reused, no extra mount
    assert [item.name for item in sorted(record.delivered.values(), key=lambda i: i.index)] == [
        "atlas/design.md",
        "atlas/drawing.dxf",
        "shared/glossary.txt",
    ]
    for item in record.delivered.values():
        expected = catalog.files_by_id[item.file_id]
        assert hashlib.sha256(item.data).hexdigest() == expected.sha256

    resume_steps = [s for s in record.steps if s["type"] == "resume"]
    assert resume_steps and resume_steps[-1]["mode"] == "direct"
    continued = next(
        s for s in record.steps if s["type"] == "read_start" and s.get("resume")
    )
    assert continued["skipped_bytes"] == 90_000
    # Actual read offset = tape offset + bytes already read.
    expected = catalog.files_by_id["tape-a:atlas/drawing.dxf"].offset + 90_000
    assert continued["from"] == expected
    assert record.staging_now == 0


def test_other_round_uses_drive_so_resume_remounts_and_counts(catalog):
    # The same selection is deliberately used for the interfering round, so the
    # plan (offsets, delivery order) is unchanged.
    ids = ["tape-a:atlas/design.md", "tape-a:atlas/drawing.dxf", "tape-b:atlas/model.step"]
    drive = TapeDrive()
    record = start(
        catalog,
        ids,
        staging_limit=300_000,
        max_mounts=6,
        drive=drive,
        fault_file_id="tape-a:atlas/drawing.dxf",
        fault_after_bytes=90_000,
    )
    assert record.mounts_used == 1
    # An unrelated round acquires the exclusive drive and leaves it empty.
    other = start(
        catalog,
        ids,
        staging_limit=300_000,
        max_mounts=6,
        drive=drive,
        run_id="run-2",
    )
    assert other.status == "delivered"
    assert drive.snapshot()["mounted_volume_id"] is None
    preview = preview_resume(record, drive)
    assert preview["mode"] == "remount"
    assert preview["needed_mounts"] == 1 + _remaining_mounts(record)

    mounts_before = record.mounts_used
    resume(catalog, ids, record, drive=drive)
    assert record.status == "delivered"
    # Remount of the interrupted volume counts towards this round; then every
    # remaining planned mount still runs.
    assert record.mounts_used == mounts_before + 1 + _remaining_mounts_before(
        record, mounts_before
    )
    remount = next(
        s
        for s in record.steps
        if s["type"] == "mount" and s.get("reason") == "resume_remount"
    )
    assert remount["volume_id"] == "tape-a"
    seek = next(s for s in record.steps if s["type"] == "resume_seek")
    assert seek["from"] == 0
    assert seek["to"] == catalog.files_by_id["tape-a:atlas/drawing.dxf"].offset + 90_000
    assert seek["seek_bytes"] == seek["to"]


def _remaining_mounts(record):
    state = record.resume_state
    return sum(
        1
        for step in record.plan["steps"][state["plan_step_cursor"] + 1 :]
        if step["type"] == "mount"
    )


def _remaining_mounts_before(record, mounts_before):
    """Planned mounts not yet executed when the record faulted."""
    return sum(
        1
        for step in record.plan["steps"]
        if step["type"] == "mount"
    ) - mounts_before


def test_resume_blocked_before_mounting_when_budget_short(catalog):
    ids = ["tape-a:atlas/design.md", "tape-a:atlas/drawing.dxf", "tape-b:atlas/model.step"]
    drive = TapeDrive()
    record = start(
        catalog,
        ids,
        staging_limit=300_000,
        max_mounts=2,
        drive=drive,
        fault_file_id="tape-a:atlas/drawing.dxf",
        fault_after_bytes=90_000,
    )
    assert record.mounts_used == 1
    # Drive is taken by another round -> remount needed, but only 1 mount left.
    start(
        catalog,
        ids,
        staging_limit=300_000,
        max_mounts=6,
        drive=drive,
        run_id="run-2",
    )
    steps_before = list(record.steps)
    delivered_before = {
        k: v.data for k, v in record.delivered.items()
    }
    with pytest.raises(ResumeBlocked) as excinfo:
        resume(catalog, ids, record, drive=drive)
    assert excinfo.value.reason == "mount_limit"
    assert excinfo.value.details["needed_mounts"] == 2
    assert excinfo.value.details["remaining_mounts"] == 1
    # No mount and no read happened; the original record is untouched.
    assert record.steps == steps_before
    assert record.status == "failed"
    assert record.resumable is True
    assert {k: v.data for k, v in record.delivered.items()} == delivered_before
    assert drive.snapshot()["busy_run_id"] is None


def test_preview_reports_block_without_touching_drive(catalog):
    ids = ["tape-a:atlas/design.md", "tape-a:atlas/drawing.dxf", "tape-b:atlas/model.step"]
    drive = TapeDrive()
    record = start(
        catalog,
        ids,
        staging_limit=300_000,
        max_mounts=2,
        drive=drive,
        fault_file_id="tape-a:atlas/drawing.dxf",
        fault_after_bytes=90_000,
    )
    start(catalog, ids, staging_limit=300_000, max_mounts=6, drive=drive, run_id="run-2")
    snapshot = drive.snapshot()
    preview = preview_resume(record, drive)
    assert preview["blocked"]["reason"] == "mount_limit"
    assert drive.snapshot() == snapshot
    assert record.steps[-1]["type"] == "abort"


def test_resume_is_single_shot_and_second_call_rejected(catalog):
    ids = ["tape-a:atlas/design.md", "tape-a:atlas/drawing.dxf"]
    drive = TapeDrive()
    record = start(
        catalog,
        ids,
        staging_limit=400_000,
        max_mounts=4,
        drive=drive,
        fault_file_id="tape-a:atlas/drawing.dxf",
        fault_after_bytes=90_000,
    )
    resume(catalog, ids, record, drive=drive)
    assert record.status == "delivered"
    steps = list(record.steps)
    with pytest.raises(ExecutionError):
        resume(catalog, ids, record, drive=drive)
    assert record.steps == steps
    assert len(record.resumes) == 1


def test_staged_plus_partial_count_against_staging_limit(catalog):
    """A resumed read must not push complete staged + partial over the limit."""
    ids = ["tape-a:atlas/drawing.dxf", "tape-a:atlas/design.md"]
    drive = TapeDrive()
    # design.md (3,600 B) is staged while drawing.dxf (180,000 B) faults.
    record = start(
        catalog,
        ids,
        staging_limit=190_000,
        max_mounts=4,
        drive=drive,
        fault_file_id="tape-a:atlas/drawing.dxf",
        fault_after_bytes=90_000,
    )
    assert record.staging_held() == 93_600
    resume(catalog, ids, record, drive=drive)
    assert record.status == "delivered"
    # Peak includes the completed faulted file plus the still-staged one.
    assert record.peak_staging == 183_600
    assert record.peak_staging <= record.staging_limit
