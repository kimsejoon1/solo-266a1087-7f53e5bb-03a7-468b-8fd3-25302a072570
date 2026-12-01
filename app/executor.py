"""Replay a recovery plan against the local TAR tapes, and resume after faults.

Execution follows the plan's mount / read / deliver steps literally:

* only one volume is mounted at a time; each mount starts at byte 0,
* within a volume the read offset never moves backwards,
* a file is read in chunks into staging and only counted as staged once the
  whole file (and its SHA-256) has been read,
* staged files are delivered strictly in delivery order, releasing bytes.

An optional fault injection can abort a read half-way.  The round stops, but
everything it already earned is kept for a later resume:

* files that were already delivered (they stay downloadable),
* files that were fully read into staging but not yet delivered,
* the bytes read so far from the file that failed.

The complete staged files and the partial bytes both count against the
original ``staging_limit``.  A resume continues the *same* plan from the exact
byte where the read stopped.  If the shared drive still holds the interrupted
volume with its head at that byte (no other round touched the drive since) the
head is reused directly; otherwise the interrupted volume has to be mounted
again (one extra mount counted towards this round) and the head moved from the
start of the volume to the breakpoint.
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .catalog import Catalog, CatalogFile, CatalogVolume


class ExecutionError(RuntimeError):
    """The plan could not be executed safely."""


class DriveBusy(ExecutionError):
    """Another round currently holds the exclusive tape drive."""


class ResumeBlocked(RuntimeError):
    """A resume cannot start because a limit would be exceeded.

    Nothing has been mounted or read when this is raised, so the original
    round (including its download links) stays exactly as it was.
    """

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        status: int = 422,
    ):
        super().__init__(message)
        self.reason = reason
        self.details = dict(details or {})
        self.status = status


@dataclass
class ExecutedFile:
    index: int
    file_id: str
    name: str
    volume_id: str
    size: int
    sha256: str
    data: bytes
    delivered_at_step: int


@dataclass
class StagedFile:
    """A complete file held in staging, not yet delivered."""

    index: int
    file_id: str
    name: str
    volume_id: str
    size: int
    sha256: str
    data: bytes


@dataclass
class RunRecord:
    run_id: str
    status: str  # delivered | failed
    failure: dict[str, Any] | None
    steps: list[dict[str, Any]]
    delivered: dict[str, ExecutedFile]
    plan: dict[str, Any]
    mounts_used: int
    peak_staging: int
    staging_limit: int
    max_mounts: int
    staging_now: int = 0
    resumable: bool = False
    resume_state: dict[str, Any] | None = None
    staged: dict[int, StagedFile] = field(default_factory=dict)
    partial: dict[str, Any] | None = None
    resumes: list[dict[str, Any]] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)

    def staging_held(self) -> int:
        """Bytes held by this round: complete staged files + partial bytes."""
        held = sum(item.size for item in self.staged.values())
        if self.partial is not None:
            held += int(self.partial.get("bytes_read", 0))
        return held

    def _retained_public(self) -> dict[str, Any]:
        staged_files = [
            {
                "index": index,
                "id": item.file_id,
                "name": item.name,
                "volume_id": item.volume_id,
                "size": item.size,
            }
            for index, item in sorted(self.staged.items())
        ]
        partial = None
        if self.partial is not None:
            partial = {
                "index": self.partial["index"],
                "id": self.partial["file_id"],
                "name": self.partial["name"],
                "volume_id": self.partial["volume_id"],
                "bytes_read": self.partial["bytes_read"],
                "size": self.partial["size"],
                "remaining_bytes": self.partial["size"] - self.partial["bytes_read"],
            }
        staged_bytes = sum(item["size"] for item in staged_files)
        partial_bytes = self.partial["bytes_read"] if self.partial else 0
        return {
            "staged_files": staged_files,
            "staged_bytes": staged_bytes,
            "partial": partial,
            "partial_bytes": partial_bytes,
            "held_bytes": staged_bytes + partial_bytes,
            "staging_limit": self.staging_limit,
        }

    def to_public(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        history = [dict(item) for item in self.resumes]
        resume_info: dict[str, Any] = {
            "available": bool(self.resumable and self.resume_state is not None),
            "attempts": len(self.resumes),
            "history": history,
            "retained": self._retained_public(),
        }
        if self.resume_state is not None and self.status == "failed":
            state = self.resume_state
            resume_info.update(
                {
                    "file_id": state["file_id"],
                    "file_name": state["file_name"],
                    "volume_id": state["volume_id"],
                    "volume_label": state["volume_label"],
                    "file_offset": state["file_offset"],
                    "file_size": state["file_size"],
                    "bytes_read": state["bytes_read"],
                    "remaining_bytes": state["file_size"] - state["bytes_read"],
                    "tape_position": state["tape_position"],
                    "mounts_used": self.mounts_used,
                    "mounts_remaining": max(0, self.max_mounts - self.mounts_used),
                }
            )
        if extra:
            resume_info.update(extra)
        return {
            "run_id": self.run_id,
            "status": self.status,
            "failure": self.failure,
            "steps": self.steps,
            "plan": self.plan,
            "mounts_used": self.mounts_used,
            "peak_staging": self.peak_staging,
            "staging_limit": self.staging_limit,
            "staging_now": self.staging_held(),
            "max_mounts": self.max_mounts,
            "delivered": [
                {
                    "index": item.index,
                    "id": item.file_id,
                    "name": item.name,
                    "volume_id": item.volume_id,
                    "size": item.size,
                    "sha256": item.sha256,
                    "download": f"/download/{self.run_id}/{item.index}",
                }
                for item in sorted(self.delivered.values(), key=lambda it: it.index)
            ],
            "resume": resume_info,
            "resumes": history,
        }


ProgressHook = Callable[[str, dict[str, Any]], None]


class TapeDrive:
    """The single physical drive shared by every round in this process.

    The drive is exclusive while a round executes or resumes.  Between rounds
    it remembers which volume is loaded and where the head sits, so an
    interrupted round can reuse its own head without paying another mount.
    Any *other* round that acquires the drive ejects that volume and bumps the
    epoch, which invalidates the interrupted round's head lease.
    """

    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self.mounted_volume_id: str | None = None
        self.position = 0
        self.owner_run_id: str | None = None
        self.epoch = 0
        self.busy_run_id: str | None = None

    def acquire(self, run_id: str, *, timeout: float = 10.0) -> "TapeDrive":
        if not self._mutex.acquire(timeout=timeout):
            raise DriveBusy("磁带机正被另一轮执行占用，请稍后重试。")
        self.busy_run_id = run_id
        if self.owner_run_id != run_id:
            if self.mounted_volume_id is not None:
                # Physically unload whatever the previous round left behind.
                self.mounted_volume_id = None
                self.position = 0
            self.owner_run_id = run_id
            self.epoch += 1
        return self

    def __enter__(self) -> "TapeDrive":
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()

    def release(self) -> None:
        self.busy_run_id = None
        self._mutex.release()

    def load(self, volume_id: str, position: int = 0) -> None:
        self.mounted_volume_id = volume_id
        self.position = position

    def unload(self) -> None:
        self.mounted_volume_id = None
        self.position = 0

    def snapshot(self) -> dict[str, Any]:
        # Reading a handful of attributes is harmless without the mutex and
        # keeps previews from blocking behind a running round.
        return {
            "mounted_volume_id": self.mounted_volume_id,
            "position": self.position,
            "owner_run_id": self.owner_run_id,
            "epoch": self.epoch,
            "busy_run_id": self.busy_run_id,
        }


def _head_lease_is_intact(record: RunRecord, drive: TapeDrive) -> bool:
    """True when the drive still holds this round's head at the breakpoint."""
    state = record.resume_state
    if state is None:
        return False
    snap = drive.snapshot()
    return (
        snap["owner_run_id"] == record.run_id
        and snap["mounted_volume_id"] == state["volume_id"]
        and snap["position"] == state["tape_position"]
        and snap["epoch"] == state["drive_epoch"]
    )


def _remaining_plan_mounts(record: RunRecord) -> int:
    state = record.resume_state
    if state is None:
        return 0
    return sum(
        1
        for step in record.plan["steps"][state["plan_step_cursor"] + 1 :]
        if step["type"] == "mount"
    )


def preview_resume(record: RunRecord, drive: TapeDrive) -> dict[str, Any]:
    """Describe what a resume would do, without touching the drive."""
    if not record.resumable or record.resume_state is None:
        return {"available": False}
    direct = _head_lease_is_intact(record, drive)
    plan_mounts = _remaining_plan_mounts(record)
    mode = "direct" if direct else "remount"
    extra_mounts = 0 if direct else 1
    needed = plan_mounts + extra_mounts
    remaining = max(0, record.max_mounts - record.mounts_used)
    blocked = None
    if needed > remaining:
        blocked = {
            "reason": "mount_limit",
            "message": (
                f"剩余挂载次数不足：按原方案还需 {needed} 次挂载"
                f"（其中补挂中断卷 {extra_mounts} 次），本轮只剩 {remaining} 次。"
                "系统不会挂载或读带；已交付文件的下载链接仍然可用。"
            ),
            "needed_mounts": needed,
            "extra_mounts": extra_mounts,
            "remaining_mounts": remaining,
            "mounts_used": record.mounts_used,
            "max_mounts": record.max_mounts,
            "mode": mode,
        }
    return {
        "available": True,
        "mode": mode,
        "direct": direct,
        "needed_mounts": needed,
        "remaining_mounts": remaining,
        "blocked": blocked,
    }


# --- execution engine ---


def _fault_position(item: CatalogFile, fault_after_bytes: int | None) -> int:
    if fault_after_bytes is None:
        return item.size // 2
    return fault_after_bytes


@dataclass
class _Runner:
    """Mutable state while replaying (or continuing) one plan."""

    record: RunRecord
    catalog: Catalog
    selected_by_index: dict[int, CatalogFile]
    staging_limit: int
    max_mounts: int
    chunk_size: int
    progress: ProgressHook | None
    fault_file_id: str | None = None
    fault_after_bytes: int | None = None
    cursor: int = 0
    mounts_used: int = 0
    mounted_volume_id: str | None = None
    read_position: int = 0
    delivered_order: list[int] = field(default_factory=list)
    stopped: bool = False

    # -- drive bookkeeping -------------------------------------------------
    def held_bytes(self) -> int:
        held = sum(item.size for item in self.record.staged.values())
        if self.record.partial is not None:
            held += int(self.record.partial["bytes_read"])
        return held

    def emit(self, step: dict[str, Any]) -> None:
        step["step"] = len(self.record.steps) + 1
        step["staging_bytes"] = self.held_bytes()
        step["resume_attempt"] = len(self.record.resumes)
        self.record.steps.append(step)
        if self.progress is not None:
            self.progress(self.record.run_id, step)

    def fail(
        self,
        reason: str,
        message: str,
        extra: dict[str, Any] | None = None,
        *,
        resumable: bool = False,
        resume_state: dict[str, Any] | None = None,
    ) -> None:
        failure = {
            "reason": reason,
            "message": message,
            "step": len(self.record.steps) + 1,
            "delivered_count": len(self.record.delivered),
            "staged_retained": sum(item.size for item in self.record.staged.values()),
            "partial_retained": (
                self.record.partial["bytes_read"] if self.record.partial else 0
            ),
            "staged_discarded": 0,
        }
        if extra:
            failure.update(extra)
        emit_extra = {
            "type": "abort",
            **failure,
        }
        if resumable:
            emit_extra["resume_available"] = True
        self.emit(emit_extra)
        self.stopped = True
        self.record.status = "failed"
        self.record.failure = failure
        self.record.resumable = resumable
        self.record.resume_state = resume_state
        self.record.staging_now = self.held_bytes()

    def mount(self, volume: CatalogVolume, *, mode: str = "plan", seek_to: int = 0) -> None:
        if self.mounted_volume_id is not None:
            raise ExecutionError("执行计划时驱动器仍装有上一卷。")
        if self.mounts_used >= self.max_mounts:
            self.fail(
                "mount_limit",
                f"挂载次数将达到上限 {self.max_mounts}，本轮停止。",
            )
            raise _Stop()
        self.mounts_used += 1
        self.mounted_volume_id = volume.volume_id
        self.read_position = 0
        step: dict[str, Any] = {
            "type": "mount",
            "mount_no": self.mounts_used,
            "volume_id": volume.volume_id,
            "volume_label": volume.label,
            "position": 0,
        }
        if mode != "plan":
            step["reason"] = mode
        self.emit(step)
        if seek_to:
            # A remount always starts at the beginning of the volume; the head
            # then has to travel forward to the breakpoint.
            self.read_position = seek_to
            self.emit(
                {
                    "type": "resume_seek",
                    "mount_no": self.mounts_used,
                    "volume_id": volume.volume_id,
                    "from": 0,
                    "to": seek_to,
                    "seek_bytes": seek_to,
                }
            )

    def unmount(self) -> None:
        if self.mounted_volume_id is None:
            return
        self.emit(
            {
                "type": "unmount",
                "mount_no": self.mounts_used,
                "volume_id": self.mounted_volume_id,
                "position": self.read_position,
            }
        )
        self.mounted_volume_id = None
        self.read_position = 0

    def read(
        self,
        index: int,
        *,
        start_at: int = 0,
        fault_file_id: str | None = None,
        fault_after_bytes: int | None = None,
        resuming: bool = False,
    ) -> None:
        item = self.selected_by_index[index]
        volume = self.catalog.volumes_by_id[item.volume_id]
        if self.mounted_volume_id is None:
            raise ExecutionError("驱动器为空却要求读取。")
        if self.mounted_volume_id != item.volume_id:
            raise ExecutionError("计划读取的卷与当前挂载卷不一致。")
        absolute_start = item.offset + start_at
        if absolute_start < self.read_position:
            raise ExecutionError("计划要求卷内位置回退，无法执行。")

        existing = b""
        if start_at:
            if self.record.partial is None or self.record.partial["index"] != index:
                raise ExecutionError("续跑状态与中断文件不一致。")
            existing = self.record.partial.get("data") or b""
            if len(existing) != start_at:
                raise ExecutionError("续跑状态中的已读字节不一致。")

        projected = sum(entry.size for entry in self.record.staged.values()) + item.size
        if projected > self.staging_limit:
            self.fail(
                "staging_limit",
                f"读取 {item.name} 将超出暂存上限 {self.staging_limit} 字节，本轮停止。",
            )
            raise _Stop()

        seek_bytes = absolute_start - self.read_position
        start_step: dict[str, Any] = {
            "type": "read_start",
            "index": index,
            "id": item.file_id,
            "name": item.name,
            "volume_id": volume.volume_id,
            "from": absolute_start,
            "size": item.size,
            "seek_bytes": seek_bytes,
            "position": self.read_position,
        }
        if resuming:
            start_step["resume"] = True
            start_step["skipped_bytes"] = start_at
        self.emit(start_step)

        fault_at: int | None = None
        if fault_file_id is not None and fault_file_id == item.file_id:
            fault_at = _fault_position(item, fault_after_bytes)
            assert fault_at is not None
            if fault_at <= 0 or fault_at >= item.size:
                raise ExecutionError(
                    "模拟错误位置必须落在文件内部（1 .. size-1 字节之间）。"
                )
        stop = fault_at if fault_at is not None else item.size
        if stop < start_at:
            stop = start_at
        buffer = bytearray(existing)
        buffer.extend(
            _read_span(volume, item, start_at, stop, self.chunk_size)
        )
        self.read_position = absolute_start + (stop - start_at)

        if fault_at is not None and len(buffer) >= fault_at:
            self.record.partial = {
                "index": index,
                "file_id": item.file_id,
                "name": item.name,
                "volume_id": item.volume_id,
                "file_offset": item.offset,
                "size": item.size,
                "bytes_read": len(buffer),
                "data": bytes(buffer),
            }
            self.fail(
                "tape_read_error",
                (
                    f"模拟磁带读取错误：{item.name} 读到 "
                    f"{len(buffer)} / {item.size} 字节时中断。"
                ),
                {
                    "file_id": item.file_id,
                    "file_name": item.name,
                    "bytes_read": len(buffer),
                    "file_size": item.size,
                },
                resumable=True,
                resume_state={
                    "volume_id": volume.volume_id,
                    "volume_label": volume.label,
                    "file_id": item.file_id,
                    "file_name": item.name,
                    "file_index": index,
                    "file_offset": item.offset,
                    "file_size": item.size,
                    "bytes_read": len(buffer),
                    "tape_position": self.read_position,
                    "plan_step_cursor": self.cursor,
                    "staged_indexes": sorted(self.record.staged),
                    "drive_epoch": None,  # filled in by the caller
                },
            )
            raise _Stop()

        data = bytes(buffer)
        if hashlib.sha256(data).hexdigest() != item.sha256:
            self.fail(
                "checksum",
                f"{item.name} 读取完成但 SHA-256 校验失败，数据可能损坏。",
                {"file_id": item.file_id, "file_name": item.name},
            )
            raise _Stop()

        self.record.partial = None
        self.record.staged[index] = StagedFile(
            index=index,
            file_id=item.file_id,
            name=item.name,
            volume_id=item.volume_id,
            size=item.size,
            sha256=item.sha256,
            data=data,
        )
        self.record.peak_staging = max(self.record.peak_staging, self.held_bytes())
        self.emit(
            {
                "type": "read_done",
                "index": index,
                "id": item.file_id,
                "name": item.name,
                "volume_id": volume.volume_id,
                "size": item.size,
                "position": self.read_position,
            }
        )

    def deliver(self, index: int) -> None:
        if index != len(self.delivered_order):
            raise ExecutionError("计划交付顺序不正确。")
        staged = self.record.staged.get(index)
        if staged is None:
            raise ExecutionError("计划交付了尚未完整读入的文件。")
        del self.record.staged[index]
        executed = ExecutedFile(
            index=index,
            file_id=staged.file_id,
            name=staged.name,
            volume_id=staged.volume_id,
            size=staged.size,
            sha256=staged.sha256,
            data=staged.data,
            delivered_at_step=len(self.record.steps) + 1,
        )
        self.record.delivered[staged.file_id] = executed
        self.delivered_order.append(index)
        self.emit(
            {
                "type": "deliver",
                "index": index,
                "id": staged.file_id,
                "name": staged.name,
                "volume_id": staged.volume_id,
                "size": staged.size,
                "position": self.read_position,
            }
        )

    # -- plan replay -------------------------------------------------------
    def run_from(self, cursor: int) -> None:
        self.cursor = cursor
        steps = self.record.plan["steps"]
        while self.cursor < len(steps):
            action = steps[self.cursor]
            kind = action["type"]
            if self.stopped:
                raise _Stop()
            if kind == "mount":
                volume = self.catalog.volumes_by_id.get(action["volume_id"])
                if volume is None:
                    raise ExecutionError(f"计划引用了未知卷 {action['volume_id']}。")
                self.mount(volume)
            elif kind == "unmount":
                self.unmount()
            elif kind == "read":
                self.read(
                    action["index"],
                    fault_file_id=self.fault_file_id,
                    fault_after_bytes=self.fault_after_bytes,
                )
            elif kind == "deliver":
                self.deliver(action["index"])
            else:  # pragma: no cover - plans are generated internally
                raise ExecutionError(f"未知计划步骤 {kind!r}")
            self.cursor += 1
        if self.stopped:
            raise _Stop()

    def finish(self) -> None:
        if self.stopped:
            return
        if self.mounted_volume_id is not None:
            self.unmount()
        if len(self.delivered_order) != len(self.selected_by_index):
            raise ExecutionError("计划执行完毕但仍有文件未交付。")
        if self.record.staged:
            raise ExecutionError("计划执行完毕但暂存区仍有文件。")
        if self.record.partial is not None:
            raise ExecutionError("计划执行完毕但仍有未读全的文件。")
        self.record.status = "delivered"
        self.record.failure = None
        self.record.resumable = False
        self.record.resume_state = None
        self.record.staging_now = 0


class _Stop(Exception):
    """Internal control-flow signal: the round stopped and is recorded."""


def _read_span(
    volume: CatalogVolume,
    item: CatalogFile,
    start: int,
    stop: int,
    chunk_size: int,
) -> bytes:
    if chunk_size <= 0:
        raise ExecutionError("读取块大小必须为正数。")
    if stop <= start:
        return b""
    out = bytearray()
    with volume.tar_path.open("rb") as handle:
        handle.seek(item.offset + start)
        wanted = stop - start
        while len(out) < wanted:
            chunk = handle.read(min(chunk_size, wanted - len(out)))
            if not chunk:
                raise ExecutionError(
                    f"卷 {volume.volume_id} 中 {item.name} 提前结束"
                    f"（期望 {item.size} 字节）。"
                )
            out.extend(chunk)
    return bytes(out)


def _new_record(
    *, run_id: str, plan: dict[str, Any], staging_limit: int, max_mounts: int
) -> RunRecord:
    return RunRecord(
        run_id=run_id,
        status="failed",
        failure=None,
        steps=[],
        delivered={},
        plan=plan,
        mounts_used=0,
        peak_staging=0,
        staging_limit=staging_limit,
        max_mounts=max_mounts,
        staging_now=0,
    )


def execute_plan(
    *,
    catalog: Catalog,
    plan: dict[str, Any],
    selected: list[CatalogFile],
    staging_limit: int,
    max_mounts: int,
    fault_file_id: str | None = None,
    fault_after_bytes: int | None = None,
    chunk_size: int = 16 * 1024,
    run_id: str = "",
    progress: ProgressHook | None = None,
    drive: TapeDrive | None = None,
) -> RunRecord:
    """Execute a solver plan; returns a record even when a fault aborts it."""
    if plan["mounts"] > max_mounts:
        raise ExecutionError(
            f"计划需要 {plan['mounts']} 次挂载，超过上限 {max_mounts}。"
        )
    if plan["peak_staging"] > staging_limit:
        raise ExecutionError(
            f"计划峰值暂存 {plan['peak_staging']} 字节，超过上限 {staging_limit}。"
        )
    selected_by_index = {index: item for index, item in enumerate(selected)}
    if len(selected_by_index) != len(plan["files"]):
        raise ExecutionError("计划与所选文件数量不一致。")

    drive = drive or TapeDrive()
    record = _new_record(
        run_id=run_id,
        plan=plan,
        staging_limit=staging_limit,
        max_mounts=max_mounts,
    )
    runner = _Runner(
        record=record,
        catalog=catalog,
        selected_by_index=selected_by_index,
        staging_limit=staging_limit,
        max_mounts=max_mounts,
        chunk_size=chunk_size,
        progress=progress,
        fault_file_id=fault_file_id,
        fault_after_bytes=fault_after_bytes,
    )

    with drive.acquire(run_id):
        try:
            runner.run_from(0)
            runner.finish()
        except _Stop:
            pass
        finally:
            record.mounts_used = runner.mounts_used
            record.peak_staging = max(
                record.peak_staging,
                sum(entry.size for entry in record.staged.values())
                + (record.partial["bytes_read"] if record.partial else 0),
            )
            if record.status == "failed" and record.resume_state is not None:
                record.resume_state["drive_epoch"] = drive.epoch
                if runner.mounted_volume_id is not None:
                    drive.load(runner.mounted_volume_id, runner.read_position)
                else:
                    drive.unload()
                record.resumable = True
                record.staging_now = runner.held_bytes()
            else:
                drive.unload()
    return record


def resume_plan(
    *,
    record: RunRecord,
    catalog: Catalog,
    selected: list[CatalogFile],
    chunk_size: int = 16 * 1024,
    progress: ProgressHook | None = None,
    drive: TapeDrive | None = None,
) -> RunRecord:
    """Continue a faulted round from its breakpoint.

    Raises :class:`ResumeBlocked` *before* mounting or reading anything when
    the remaining mount budget cannot finish the original plan.
    """
    if record.status != "failed" or not record.resumable or record.resume_state is None:
        raise ExecutionError("该轮没有可续跑的中断记录。")
    drive = drive or TapeDrive()
    state = record.resume_state
    selected_by_index = {index: item for index, item in enumerate(selected)}
    if len(selected_by_index) != len(record.plan["files"]):
        raise ExecutionError("续跑时选择的文件与原方案不一致。")

    with drive.acquire(record.run_id):
        direct = _head_lease_is_intact(record, drive)
        plan_mounts = _remaining_plan_mounts(record)
        needed = plan_mounts + (0 if direct else 1)
        remaining = record.max_mounts - record.mounts_used
        if needed > remaining:
            raise ResumeBlocked(
                "mount_limit",
                (
                    f"剩余挂载次数不足：按原方案还需 {needed} 次挂载"
                    f"（其中补挂中断卷 {0 if direct else 1} 次），本轮只剩 {remaining} 次。"
                    "未挂载、未读带；原下载链接仍然可用。"
                ),
                details={
                    "needed_mounts": needed,
                    "remaining_mounts": remaining,
                    "mounts_used": record.mounts_used,
                    "max_mounts": record.max_mounts,
                    "mode": "direct" if direct else "remount",
                },
            )

        volume = catalog.volumes_by_id[state["volume_id"]]
        index = state["file_index"]
        attempt = {
            "attempt": len(record.resumes) + 1,
            "mode": "direct" if direct else "remount",
            "file_id": state["file_id"],
            "file_name": state["file_name"],
            "volume_id": volume.volume_id,
            "from": state["file_offset"] + state["bytes_read"],
            "bytes_read_before": state["bytes_read"],
            "mounts_before": record.mounts_used,
            "status": "failed",
            "message": "",
        }
        record.resumes.append(attempt)
        attempt_no = attempt["attempt"]

        runner = _Runner(
            record=record,
            catalog=catalog,
            selected_by_index=selected_by_index,
            staging_limit=record.staging_limit,
            max_mounts=record.max_mounts,
            chunk_size=chunk_size,
            progress=progress,
            cursor=state["plan_step_cursor"],
            mounts_used=record.mounts_used,
            delivered_order=sorted(item.index for item in record.delivered.values()),
        )
        # Clear the failed state before continuing.  If an unexpected error
        # escapes, the ``except``/``finally`` below keep the record honest and
        # do not pretend the resume succeeded.
        record.status = "failed"
        record.failure = None
        record.resumable = False
        record.resume_state = None

        try:
            if direct:
                runner.mounted_volume_id = volume.volume_id
                runner.read_position = state["tape_position"]
                runner.emit(
                    {
                        "type": "resume",
                        "mode": "direct",
                        "attempt": attempt_no,
                        "volume_id": volume.volume_id,
                        "position": state["tape_position"],
                        "file_id": state["file_id"],
                        "file_name": state["file_name"],
                        "message": (
                            "驱动器仍停留在中断位置（未被其他轮次使用），直接续读。"
                        ),
                    }
                )
            else:
                runner.emit(
                    {
                        "type": "resume",
                        "mode": "remount",
                        "attempt": attempt_no,
                        "volume_id": volume.volume_id,
                        "position": 0,
                        "target_position": state["tape_position"],
                        "file_id": state["file_id"],
                        "file_name": state["file_name"],
                        "message": (
                            "读头已被其他轮次带走，需补挂中断的卷并把读头移到断点。"
                        ),
                    }
                )
                runner.mount(
                    volume, mode="resume_remount", seek_to=state["tape_position"]
                )

            runner.cursor = state["plan_step_cursor"]
            runner.read(
                index,
                start_at=state["bytes_read"],
                resuming=True,
            )
            runner.cursor = state["plan_step_cursor"] + 1
            runner.run_from(runner.cursor)
            runner.finish()
        except _Stop:
            pass
        except BaseException:
            # An unexpected error must not look like a successful resume.
            attempt["status"] = "error"
            attempt["message"] = "续跑过程中出现内部错误。"
            record.status = "failed"
            record.resumable = False
            drive.unload()
            raise
        else:
            record.status = "delivered"
            record.failure = None
            record.resumable = False
            record.resume_state = None
        finally:
            record.mounts_used = runner.mounts_used
            record.peak_staging = max(
                record.peak_staging,
                sum(entry.size for entry in record.staged.values())
                + (record.partial["bytes_read"] if record.partial else 0),
            )
            attempt["mounts_after"] = runner.mounts_used
            if record.status == "failed" and record.resume_state is not None:
                record.resume_state["drive_epoch"] = drive.epoch
                attempt["status"] = "failed"
                attempt["message"] = (record.failure or {}).get("message", "")
                if runner.mounted_volume_id is not None:
                    drive.load(runner.mounted_volume_id, runner.read_position)
                else:
                    drive.unload()
                record.resumable = True
            elif record.status == "delivered":
                attempt["status"] = "delivered"
                attempt["message"] = "续跑完成，原方案全部文件已按序交付。"
                drive.unload()
            record.staging_now = runner.held_bytes()
    return record


def check_download_allowed(record: RunRecord, index: int) -> ExecutedFile:
    item = next((f for f in record.delivered.values() if f.index == index), None)
    if item is None:
        raise ExecutionError("只有已交付的文件可以下载。")
    return item
