"""Replay a recovery plan against the local TAR tapes.

Execution follows the plan's mount / read / deliver steps literally:

* only one volume is mounted at a time; each mount starts at byte 0,
* within a volume the read offset never moves backwards,
* a file is read in chunks into staging and only counted as staged once the
  whole file (and its SHA-256) has been read,
* staged files are delivered strictly in delivery order, releasing bytes.

An optional fault injection can abort a read half-way, which stops the round.
Only files that were already delivered remain downloadable.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Callable

from .catalog import Catalog, CatalogFile, CatalogVolume


class ExecutionError(RuntimeError):
    """The plan could not be executed safely."""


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
class RunRecord:
    run_id: str
    status: str  # delivered | failed | partial
    failure: dict[str, Any] | None
    steps: list[dict[str, Any]]
    delivered: dict[str, ExecutedFile]
    plan: dict[str, Any]
    mounts_used: int
    peak_staging: int
    staging_limit: int
    max_mounts: int
    staging_now: int = 0

    def to_public(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "failure": self.failure,
            "steps": self.steps,
            "plan": self.plan,
            "mounts_used": self.mounts_used,
            "peak_staging": self.peak_staging,
            "staging_limit": self.staging_limit,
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
        }


ProgressHook = Callable[[str, dict[str, Any]], None]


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

    mount_limit = max_mounts
    staged: dict[int, bytes] = {}
    staged_bytes = 0
    peak = 0
    delivered: dict[str, ExecutedFile] = {}
    delivered_order: list[int] = []
    steps: list[dict[str, Any]] = []
    mounts_used = 0
    mounted_volume_id: str | None = None
    read_position = 0

    def emit(step: dict[str, Any]) -> None:
        step["step"] = len(steps) + 1
        step["staging_bytes"] = staged_bytes
        steps.append(step)
        if progress is not None:
            progress(run_id, step)

    def fail(reason: str, message: str, extra: dict[str, Any] | None = None) -> RunRecord:
        failure = {
            "reason": reason,
            "message": message,
            "step": len(steps) + 1,
            "delivered_count": len(delivered),
            "staged_discarded": staged_bytes,
        }
        if extra:
            failure.update(extra)
        emit({"type": "abort", **failure})
        return RunRecord(
            run_id=run_id,
            status="failed",
            failure=failure,
            steps=steps,
            delivered=delivered,
            plan=plan,
            mounts_used=mounts_used,
            peak_staging=peak,
            staging_limit=staging_limit,
            max_mounts=mount_limit,
            staging_now=staged_bytes,
        )

    for action in plan["steps"]:
        kind = action["type"]
        if kind == "mount":
            if mounted_volume_id is not None:
                raise ExecutionError("执行计划时驱动器仍装有上一卷。")
            if mounts_used >= mount_limit:
                return fail(
                    "mount_limit",
                    f"挂载次数将达到上限 {mount_limit}，本轮停止。",
                )
            volume = catalog.volumes_by_id.get(action["volume_id"])
            if volume is None:
                raise ExecutionError(f"计划引用了未知卷 {action['volume_id']}。")
            mounts_used += 1
            mounted_volume_id = volume.volume_id
            read_position = 0
            emit(
                {
                    "type": "mount",
                    "mount_no": mounts_used,
                    "volume_id": volume.volume_id,
                    "volume_label": volume.label,
                    "position": 0,
                }
            )
        elif kind == "unmount":
            if mounted_volume_id is None:
                continue
            emit(
                {
                    "type": "unmount",
                    "mount_no": mounts_used,
                    "volume_id": mounted_volume_id,
                    "position": read_position,
                }
            )
            mounted_volume_id = None
            read_position = 0
        elif kind == "read":
            index = action["index"]
            item = selected_by_index[index]
            volume = catalog.volumes_by_id[item.volume_id]
            if mounted_volume_id is None:
                raise ExecutionError("驱动器为空却要求读取。")
            if mounted_volume_id != item.volume_id:
                raise ExecutionError("计划读取的卷与当前挂载卷不一致。")
            if item.offset < read_position:
                raise ExecutionError("计划要求卷内位置回退，无法执行。")
            if staged_bytes + item.size > staging_limit:
                return fail(
                    "staging_limit",
                    f"读取 {item.name} 将超出暂存上限 {staging_limit} 字节，本轮停止。",
                )
            emit(
                {
                    "type": "read_start",
                    "index": index,
                    "id": item.file_id,
                    "name": item.name,
                    "volume_id": volume.volume_id,
                    "from": item.offset,
                    "size": item.size,
                    "seek_bytes": item.offset - read_position,
                    "position": read_position,
                }
            )
            data, fault = _read_file(
                volume=volume,
                item=item,
                chunk_size=chunk_size,
                fault_file_id=fault_file_id,
                fault_after_bytes=fault_after_bytes,
            )
            read_position = item.offset + item.size if fault is None else item.offset + fault["bytes_read"]
            if fault is not None:
                return fail(
                    "tape_read_error",
                    (
                        f"模拟磁带读取错误：{item.name} 读到 "
                        f"{fault['bytes_read']} / {item.size} 字节时中断。"
                    ),
                    {
                        "file_id": item.file_id,
                        "file_name": item.name,
                        "bytes_read": fault["bytes_read"],
                        "file_size": item.size,
                    },
                )
            if hashlib.sha256(data).hexdigest() != item.sha256:
                return fail(
                    "checksum",
                    f"{item.name} 读取完成但 SHA-256 校验失败，数据可能损坏。",
                    {"file_id": item.file_id, "file_name": item.name},
                )

            # A file is staged only once fully read; delivery follows the
            # explicit deliver steps of the plan, in order.
            staged[index] = data
            staged_bytes += len(data)
            peak = max(peak, staged_bytes)
            emit(
                {
                    "type": "read_done",
                    "index": index,
                    "id": item.file_id,
                    "name": item.name,
                    "volume_id": volume.volume_id,
                    "size": item.size,
                    "position": read_position,
                }
            )
        elif kind == "deliver":
            index = action["index"]
            if index != len(delivered_order):
                raise ExecutionError("计划交付顺序不正确。")
            if index not in staged:
                raise ExecutionError("计划交付了尚未完整读入的文件。")
            ready = selected_by_index[index]
            payload = staged.pop(index)
            staged_bytes -= len(payload)
            executed = ExecutedFile(
                index=index,
                file_id=ready.file_id,
                name=ready.name,
                volume_id=ready.volume_id,
                size=ready.size,
                sha256=ready.sha256,
                data=payload,
                delivered_at_step=len(steps) + 1,
            )
            delivered[ready.file_id] = executed
            delivered_order.append(index)
            emit(
                {
                    "type": "deliver",
                    "index": index,
                    "id": ready.file_id,
                    "name": ready.name,
                    "volume_id": ready.volume_id,
                    "size": ready.size,
                    "position": read_position,
                }
            )
        else:  # pragma: no cover - plans are generated internally
            raise ExecutionError(f"未知计划步骤 {kind!r}")

    if mounted_volume_id is not None:
        emit(
            {
                "type": "unmount",
                "mount_no": mounts_used,
                "volume_id": mounted_volume_id,
                "position": read_position,
            }
        )
        mounted_volume_id = None
        read_position = 0

    if len(delivered_order) != len(selected):
        raise ExecutionError("计划执行完毕但仍有文件未交付。")
    if staged:
        raise ExecutionError("计划执行完毕但暂存区仍有文件。")
    return RunRecord(
        run_id=run_id,
        status="delivered",
        failure=None,
        steps=steps,
        delivered=delivered,
        plan=plan,
        mounts_used=mounts_used,
        peak_staging=peak,
        staging_limit=staging_limit,
        max_mounts=mount_limit,
        staging_now=staged_bytes,
    )


def _read_file(
    *,
    volume: CatalogVolume,
    item: CatalogFile,
    chunk_size: int,
    fault_file_id: str | None,
    fault_after_bytes: int | None,
) -> tuple[bytes | None, dict[str, Any] | None]:
    """Read one member with forward-only seeking and optional mid-read fault."""
    if chunk_size <= 0:
        raise ExecutionError("读取块大小必须为正数。")
    trigger_fault = fault_file_id is not None and fault_file_id == item.file_id
    fault_at = None
    if trigger_fault:
        fault_at = item.size // 2 if fault_after_bytes is None else fault_after_bytes
        if fault_at <= 0 or fault_at >= item.size:
            raise ExecutionError(
                "模拟错误位置必须落在文件内部（1 .. size-1 字节之间）。"
            )

    buffer = bytearray()
    with volume.tar_path.open("rb") as handle:
        handle.seek(item.offset)
        remaining = item.size
        while remaining > 0:
            want = min(chunk_size, remaining)
            if trigger_fault and fault_at is not None:
                until_fault = fault_at - len(buffer)
                if until_fault <= 0:
                    return None, {"bytes_read": len(buffer)}
                want = min(want, until_fault)
            chunk = handle.read(want)
            if not chunk:
                raise ExecutionError(
                    f"卷 {volume.volume_id} 中 {item.name} 提前结束（期望 {item.size} 字节）。"
                )
            buffer.extend(chunk)
            remaining -= len(chunk)
            if trigger_fault and len(buffer) >= fault_at:
                return None, {"bytes_read": len(buffer)}
    return bytes(buffer), None


def check_download_allowed(record: RunRecord, index: int) -> ExecutedFile:
    item = next((f for f in record.delivered.values() if f.index == index), None)
    if item is None:
        raise ExecutionError("只有已交付的文件可以下载。")
    return item
