"""Recovery planner for a single forward-only tape drive.

Model
-----
* One drive is mounted at a time.  A mount starts at the beginning of the
  volume and the head can only move towards the end of the tape.
* A selected file can be transferred to staging only as one complete read.
* Staged files may be delivered in the requested delivery order; a delivery
  immediately releases the staged bytes.
* Every (re)mount costs one mount.  Once a volume is unmounted, mounting it
  again restarts at the beginning of that tape.

The planner searches the small state space exactly (at most 8 selected files)
with a lexicographic Dijkstra: first minimise the number of mounts, then the
peak number of staged bytes.  The staging limit is a hard constraint, so the
result is the fewest mounts achievable within that limit.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Any, Iterable


class PlanError(ValueError):
    """Raised when a plan cannot be produced for the given input."""


@dataclass(frozen=True)
class PlanItem:
    index: int
    file_id: str
    name: str
    volume_id: str
    volume_label: str
    offset: int
    size: int
    sha256: str
    position: int = field(default=0, compare=False)


def _close_deliveries(delivered: int, mask: int, count: int) -> tuple[int, int, list[int]]:
    """Deliver every read file that sits at the front of the delivery order."""
    released: list[int] = []
    while delivered < count and mask & (1 << delivered):
        mask &= ~(1 << delivered)
        released.append(delivered)
        delivered += 1
    return delivered, mask, released


def solve(
    items: Iterable[PlanItem],
    staging_limit: int,
) -> dict[str, Any]:
    """Return the minimum-mount plan that respects ``staging_limit``.

    The result is a dictionary with either ``feasible=True`` and a plan, or
    ``feasible=False`` plus a machine readable ``reason`` and hints.
    """
    items = _with_positions(list(items))
    count = len(items)
    if count == 0:
        raise PlanError("至少选择一个文件。")
    if count > 8:
        raise PlanError("一次最多选择 8 个文件。")

    largest = max(items, key=lambda item: item.size)
    if staging_limit < largest.size:
        return {
            "feasible": False,
            "reason": "staging_too_small",
            "message": (
                f"暂存上限 {staging_limit} 字节，小于所选最大文件 "
                f"{largest.size} 字节（{largest.name}）。单个文件必须完整读入暂存后才能交付。"
            ),
            "largest_file": _item_public(largest),
            "min_staging": largest.size,
            "max_mounts": None,
            "peak_staging": None,
        }

    volumes = sorted({item.volume_id for item in items})
    volume_index = {volume_id: index for index, volume_id in enumerate(volumes)}

    staging_by_mask = [0] * (1 << count)
    for mask in range(1, 1 << count):
        low = mask & -mask
        bit = low.bit_length() - 1
        staging_by_mask[mask] = staging_by_mask[mask ^ low] + items[bit].size

    # A volume may be mounted at most once per pass; reading one file per pass
    # always works when the staging limit fits the largest file, so at most
    # one mount per selected file is ever needed.
    mount_cap = count

    start = (0, 0, -1, 0)
    best: dict[tuple[int, int, int, int], tuple[int, int]] = {start: (0, 0)}
    parent: dict[tuple[int, int, int, int], tuple[tuple[int, int, int, int], tuple]] = {}
    counter = 0
    heap: list[tuple[int, int, int, tuple[int, int, int, int]]] = [
        (0, 0, counter, start)
    ]
    goal: tuple[int, int, int, int] | None = None

    # ``cursor`` is the byte offset of the head on the mounted volume; a read is
    # allowed when the member starts at or after it.  Using real offsets (not
    # member ordinals) keeps the search consistent with the executor, which
    # also validates forward-only movement in bytes.
    while heap:
        mounts_used, peak, _, state = heapq.heappop(heap)
        if best.get(state) != (mounts_used, peak):
            continue
        delivered, mask, mounted_volume, cursor = state
        if delivered == count and mask == 0:
            goal = state
            break

        def push(new_state, new_mounts, new_peak, action):
            nonlocal counter
            if new_mounts > mount_cap:
                return
            key = (new_mounts, new_peak)
            current = best.get(new_state)
            if current is not None and current <= key:
                return
            best[new_state] = key
            parent[new_state] = (state, action)
            counter += 1
            heapq.heappush(heap, (new_mounts, new_peak, counter, new_state))

        # Unmount the current volume (free, position is lost).
        if mounted_volume != -1:
            push((delivered, mask, -1, 0), mounts_used, peak, ("unmount",))

        # Mount some volume.  Mounting an empty-of-work volume is pointless.
        if mounted_volume == -1:
            for volume_id in volumes:
                volume_pos = volume_index[volume_id]
                has_unread = any(
                    index >= delivered
                    and not (mask >> index) & 1
                    and item.volume_id == volume_id
                    for index, item in enumerate(items)
                )
                if has_unread:
                    push(
                        (delivered, mask, volume_pos, 0),
                        mounts_used + 1,
                        peak,
                        ("mount", volume_pos),
                    )

        # Read a file from the mounted volume, moving forward only.
        if mounted_volume != -1:
            volume_id = volumes[mounted_volume]
            for index in range(delivered, count):
                if (mask >> index) & 1:
                    continue
                item = items[index]
                if item.volume_id != volume_id or item.offset < cursor:
                    continue
                next_mask = mask | (1 << index)
                staged_after = staging_by_mask[next_mask]
                if staged_after > staging_limit:
                    continue
                new_delivered, new_mask, released = _close_deliveries(
                    delivered, next_mask, count
                )
                new_state = (
                    new_delivered,
                    new_mask,
                    mounted_volume,
                    item.offset + item.size,
                )
                push(
                    new_state,
                    mounts_used,
                    max(peak, staged_after),
                    ("read", index, tuple(released)),
                )

    if goal is None:
        return {
            "feasible": False,
            "reason": "search_failed",
            "message": "在给定暂存上限下未找到可行的读取顺序（内部校验失败）。",
            "min_staging": largest.size,
            "max_mounts": None,
            "peak_staging": None,
        }

    actions = _reconstruct(parent, start, goal)
    plan = _build_plan(items, actions)
    return {
        "feasible": True,
        "reason": "ok",
        "min_mounts": plan["mounts"],
        "peak_staging": plan["peak_staging"],
        "plan": plan,
    }


def _with_positions(items: list[PlanItem]) -> list[PlanItem]:
    """Validate items and assign each one its forward position on its volume."""
    by_volume: dict[str, list[int]] = {}
    for index, item in enumerate(items):
        if item.size <= 0:
            raise PlanError(f"文件 {item.name} 的大小无效。")
        by_volume.setdefault(item.volume_id, []).append(index)

    positioned = list(items)
    for volume_id, indices in by_volume.items():
        indices.sort(key=lambda index: (items[index].offset, items[index].name))
        for position, index in enumerate(indices):
            item = items[index]
            positioned[index] = PlanItem(
                index=item.index,
                file_id=item.file_id,
                name=item.name,
                volume_id=item.volume_id,
                volume_label=item.volume_label,
                offset=item.offset,
                size=item.size,
                sha256=item.sha256,
                position=position,
            )
    return positioned


def _reconstruct(parent, start, goal) -> list[tuple]:
    actions: list[tuple] = []
    state = goal
    while state != start:
        previous, action = parent[state]
        actions.append(action)
        state = previous
    actions.reverse()
    return actions


def _item_public(item: PlanItem) -> dict[str, Any]:
    return {
        "id": item.file_id,
        "name": item.name,
        "volume_id": item.volume_id,
        "volume_label": item.volume_label,
        "size": item.size,
        "offset": item.offset,
    }


def _build_plan(items: list[PlanItem], actions: list[tuple]) -> dict[str, Any]:
    """Replay planner actions with sizes only to produce a display plan."""
    volumes = sorted({item.volume_id for item in items})
    mount_no = 0
    mounted: str | None = None
    position = 0
    staged: set[int] = set()
    staged_bytes = 0
    delivered = 0
    peak = 0
    sessions: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    session: dict[str, Any] | None = None
    total_bytes = sum(item.size for item in items)

    def add_step(step: dict[str, Any]) -> None:
        step["step"] = len(steps) + 1
        step["staging_after"] = staged_bytes
        steps.append(step)

    for action in actions:
        kind = action[0]
        if kind == "mount":
            volume_id = volumes[action[1]]
            mount_no += 1
            mounted = volume_id
            position = 0
            volume_items = [item for item in items if item.volume_id == volume_id]
            session = {
                "mount_no": mount_no,
                "volume_id": volume_id,
                "volume_label": volume_items[0].volume_label,
                "reads": [],
                "deliveries": [],
                "end_position": 0,
            }
            sessions.append(session)
            add_step(
                {
                    "type": "mount",
                    "mount_no": mount_no,
                    "volume_id": volume_id,
                    "volume_label": session["volume_label"],
                }
            )
        elif kind == "unmount":
            add_step({"type": "unmount", "mount_no": mount_no})
            if session is not None:
                session["end_position"] = position
            mounted = None
            position = 0
            session = None
        elif kind == "read":
            index = action[1]
            released = action[2]
            item = items[index]
            if mounted != item.volume_id:
                raise PlanError("内部计划错误：读取卷与当前挂载卷不一致。")
            if item.offset < position:
                raise PlanError("内部计划错误：卷内读取位置回退。")
            seek_bytes = item.offset - position
            staged.add(index)
            staged_bytes += item.size
            peak = max(peak, staged_bytes)
            position = item.offset + item.size
            read_info = {
                "index": index,
                "id": item.file_id,
                "name": item.name,
                "volume_id": item.volume_id,
                "offset": item.offset,
                "size": item.size,
                "seek_bytes": seek_bytes,
                "staging_after": staged_bytes,
                "delivery_index": index + 1,
            }
            if session is not None:
                session["reads"].append(read_info)
                session["end_position"] = position
            add_step({"type": "read", **read_info})
            for released_index in released:
                released_item = items[released_index]
                if released_index not in staged:
                    raise PlanError("内部计划错误：交付了未读取的文件。")
                staged.remove(released_index)
                staged_bytes -= released_item.size
                delivered += 1
                deliver_info = {
                    "index": released_index,
                    "id": released_item.file_id,
                    "name": released_item.name,
                    "volume_id": released_item.volume_id,
                    "size": released_item.size,
                    "delivery_index": released_index + 1,
                    "released_bytes": released_item.size,
                }
                if session is not None:
                    session["deliveries"].append(deliver_info)
                add_step({"type": "deliver", **deliver_info})
        else:  # pragma: no cover - guarded by the planner
            raise PlanError(f"未知计划动作 {kind!r}")

    if mounted is not None:
        add_step({"type": "unmount", "mount_no": mount_no})
        if session is not None:
            session["end_position"] = position
        mounted = None

    if delivered != len(items) or staged:
        raise PlanError("内部计划错误：计划未交付全部所选文件。")

    return {
        "mounts": mount_no,
        "peak_staging": peak,
        "total_bytes": total_bytes,
        "files": [
            {
                "index": item.index,
                "id": item.file_id,
                "name": item.name,
                "volume_id": item.volume_id,
                "volume_label": item.volume_label,
                "size": item.size,
                "offset": item.offset,
                "delivery_index": item.index + 1,
            }
            for item in items
        ],
        "sessions": sessions,
        "steps": steps,
    }


def validate_plan_against_items(
    plan: dict[str, Any], items: list[PlanItem], staging_limit: int
) -> None:
    """Independent consistency check used by tests and the executor."""
    mount_no = 0
    mounted = None
    position = 0
    staged: dict[int, int] = {}
    staged_bytes = 0
    delivered = 0
    for step in plan["steps"]:
        kind = step["type"]
        if kind == "mount":
            if mounted is not None:
                raise PlanError("挂载时仍有卷在驱动器中。")
            mount_no += 1
            if step["mount_no"] != mount_no:
                raise PlanError("挂载编号不连续。")
            mounted = step["volume_id"]
            position = 0
        elif kind == "unmount":
            if mounted is None:
                raise PlanError("卸载时驱动器为空。")
            mounted = None
            position = 0
        elif kind == "read":
            item = items[step["index"]]
            if mounted != item.volume_id:
                raise PlanError("读取卷与挂载卷不一致。")
            if item.offset < position:
                raise PlanError("卷内读取位置回退。")
            staged[step["index"]] = item.size
            staged_bytes += item.size
            if staged_bytes > staging_limit:
                raise PlanError("暂存字节超出上限。")
            position = item.offset + item.size
        elif kind == "deliver":
            index = step["index"]
            if index != delivered:
                raise PlanError("交付顺序不正确。")
            if index not in staged:
                raise PlanError("交付了未完整读取的文件。")
            staged_bytes -= staged.pop(index)
            delivered += 1
        if staged_bytes != step["staging_after"]:
            raise PlanError("暂存字节记录不一致。")
    if mounted is not None:
        raise PlanError("计划结束时卷仍在驱动器中。")
    if delivered != len(items) or staged:
        raise PlanError("计划未交付全部文件。")
    if mount_no != plan["mounts"]:
        raise PlanError("挂载次数统计不一致。")
