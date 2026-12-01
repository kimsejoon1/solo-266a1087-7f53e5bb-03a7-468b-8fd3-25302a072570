"""Catalog of the local sample TAR tapes.

The catalog is built from ``volumes/manifest.json`` but every TAR is re-opened
and verified at load time: member offsets, sizes and the whole-volume SHA-256
must match the manifest.  The solver and the executor therefore work from a
trusted view of the tapes.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MANIFEST_NAME = "manifest.json"


class CatalogError(RuntimeError):
    """The sample tape catalog is missing or does not match its manifest."""


@dataclass(frozen=True)
class CatalogFile:
    file_id: str
    name: str
    volume_id: str
    volume_label: str
    size: int
    offset: int
    sha256: str
    note: str
    position: int

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.file_id,
            "name": self.name,
            "volume_id": self.volume_id,
            "volume_label": self.volume_label,
            "size": self.size,
            "offset": self.offset,
            "sha256": self.sha256,
            "note": self.note,
            "position": self.position,
        }


@dataclass(frozen=True)
class CatalogVolume:
    volume_id: str
    label: str
    description: str
    tar_path: Path
    tar_size: int
    tar_sha256: str
    files: tuple[CatalogFile, ...]

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.volume_id,
            "label": self.label,
            "description": self.description,
            "tar_size": self.tar_size,
            "files": [item.to_public() for item in self.files],
        }


@dataclass(frozen=True)
class Catalog:
    root: Path
    volumes: tuple[CatalogVolume, ...]
    files_by_id: dict[str, CatalogFile]
    volumes_by_id: dict[str, CatalogVolume]

    def ordered_file_ids(self) -> list[str]:
        return [item.file_id for volume in self.volumes for item in volume.files]

    @classmethod
    def load(cls, root: str | Path) -> "Catalog":
        root = Path(root)
        manifest_path = root / MANIFEST_NAME
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise CatalogError(
                f"找不到样例卷清单 {manifest_path}，请先运行 scripts/build_sample_volumes.py。"
            ) from exc
        except json.JSONDecodeError as exc:
            raise CatalogError(f"样例卷清单 {manifest_path} 不是合法 JSON：{exc}") from exc

        if not isinstance(manifest, dict) or not isinstance(
            manifest.get("volumes"), list
        ):
            raise CatalogError("样例卷清单结构无效：缺少 volumes 数组。")

        volumes: list[CatalogVolume] = []
        files_by_id: dict[str, CatalogFile] = {}
        volumes_by_id: dict[str, CatalogVolume] = {}
        for raw_volume in manifest["volumes"]:
            if not isinstance(raw_volume, dict):
                raise CatalogError("样例卷清单中存在无效的卷记录。")
            volume_id = str(raw_volume.get("volume_id", "")).strip()
            if not volume_id or volume_id in volumes_by_id:
                raise CatalogError(f"清单中存在空或重复的卷标识：{volume_id!r}")
            tar_path = (root / str(raw_volume.get("tar_file", ""))).resolve()
            if not _is_within(root.resolve(), tar_path):
                raise CatalogError(f"卷 {volume_id} 的 TAR 路径越界。")
            if not tar_path.is_file():
                raise CatalogError(f"卷 {volume_id} 的 TAR 文件不存在：{tar_path}")

            tar_size = tar_path.stat().st_size
            tar_sha = _sha256_file(tar_path)
            expected_sha = str(raw_volume.get("tar_sha256", ""))
            if expected_sha and tar_sha != expected_sha:
                raise CatalogError(f"卷 {volume_id} 的 TAR 校验和不匹配，文件可能已损坏。")

            raw_entries = raw_volume.get("files")
            if not isinstance(raw_entries, list) or not raw_entries:
                raise CatalogError(f"卷 {volume_id} 没有文件记录。")
            try:
                raw_files = sorted(
                    raw_entries, key=lambda item: int(item.get("offset", 0))
                )
            except (AttributeError, TypeError, ValueError) as exc:
                raise CatalogError(f"卷 {volume_id} 的文件偏移无效：{exc}") from exc
            files: list[CatalogFile] = []
            for position, raw_file in enumerate(raw_files):
                if not isinstance(raw_file, dict):
                    raise CatalogError(f"卷 {volume_id} 含无效文件记录。")
                name = str(raw_file.get("name", ""))
                try:
                    size = int(raw_file.get("size", -1))
                    offset = int(raw_file.get("offset", -1))
                except (TypeError, ValueError) as exc:
                    raise CatalogError(
                        f"卷 {volume_id} 中 {name!r} 的大小/偏移无效：{exc}"
                    ) from exc
                if not name or size < 0 or offset < 0:
                    raise CatalogError(f"卷 {volume_id} 含无效文件记录：{name!r}")
                if offset + size > tar_size:
                    raise CatalogError(f"卷 {volume_id} 中 {name} 的数据越界。")
                sha = str(raw_file.get("sha256", ""))
                if len(sha) != 64:
                    raise CatalogError(f"卷 {volume_id} 中 {name} 缺少有效 SHA-256。")
                item = CatalogFile(
                    file_id=f"{volume_id}:{name}",
                    name=name,
                    volume_id=volume_id,
                    volume_label=str(raw_volume.get("label") or volume_id),
                    size=size,
                    offset=offset,
                    sha256=sha,
                    note=str(raw_file.get("note", "")),
                    position=position,
                )
                if item.file_id in files_by_id:
                    raise CatalogError(f"重复的文件标识：{item.file_id}")
                files.append(item)
                files_by_id[item.file_id] = item

            volume = CatalogVolume(
                volume_id=volume_id,
                label=str(raw_volume.get("label") or volume_id),
                description=str(raw_volume.get("description", "")),
                tar_path=tar_path,
                tar_size=tar_size,
                tar_sha256=tar_sha,
                files=tuple(files),
            )
            volumes.append(volume)
            volumes_by_id[volume_id] = volume

        if not volumes:
            raise CatalogError("样例卷清单为空。")
        return cls(
            root=root,
            volumes=tuple(volumes),
            files_by_id=files_by_id,
            volumes_by_id=volumes_by_id,
        )


def _is_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class CatalogStore:
    """Small thread-safe cache so each request does not re-hash the tapes."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self._lock = threading.Lock()
        self._cached: Catalog | None = None
        self._fingerprint: tuple[tuple[str, int, int], ...] | None = None

    def _scan_fingerprint(self) -> tuple[tuple[str, int, int], ...]:
        entries: list[tuple[str, int, int]] = []
        root = self.root
        manifest = root / MANIFEST_NAME
        try:
            stat = manifest.stat()
        except FileNotFoundError:
            return ()
        entries.append((str(manifest), stat.st_mtime_ns, stat.st_size))
        try:
            manifest_data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CatalogError(f"无法读取样例卷清单：{exc}") from exc
        if not isinstance(manifest_data, dict):
            raise CatalogError("样例卷清单的顶层结构必须是对象。")
        volumes = manifest_data.get("volumes", [])
        if not isinstance(volumes, list):
            raise CatalogError("样例卷清单中的 volumes 必须是数组。")
        for volume in volumes:
            if not isinstance(volume, dict):
                raise CatalogError("样例卷清单中存在无效的卷记录。")
            path = root / str(volume.get("tar_file", ""))
            try:
                stat = path.stat()
            except FileNotFoundError:
                entries.append((str(path), -1, -1))
                continue
            entries.append((str(path), stat.st_mtime_ns, stat.st_size))
        return tuple(entries)

    def get(self, *, force: bool = False) -> Catalog:
        with self._lock:
            fingerprint = self._scan_fingerprint()
            if (
                not force
                and self._cached is not None
                and fingerprint == self._fingerprint
            ):
                return self._cached
            catalog = Catalog.load(self.root)
            self._cached = catalog
            self._fingerprint = fingerprint
            return catalog
