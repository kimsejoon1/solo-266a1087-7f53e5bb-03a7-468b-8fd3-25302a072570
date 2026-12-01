#!/usr/bin/env python3
"""Build the three deterministic local TAR "tape" volumes used by the demo.

The generated files are byte-for-byte reproducible: fixed member metadata,
fixed mtimes and deterministic payloads.  A manifest is written next to the
tapes so the web UI can show friendly labels / notes.  The application never
trusts the manifest for integrity checks - it re-scans and re-hashes every TAR.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import tarfile
from pathlib import Path

MTIME = 1_700_000_000

SAMPLE_VOLUMES = [
    {
        "volume_id": "tape-a",
        "label": "A 卷 · ATLAS 设计备份",
        "description": "项目设计与图档的周六全量备份。",
        "files": [
            {
                "name": "atlas/design.md",
                "size": 3_600,
                "note": "设计说明定稿",
            },
            {
                "name": "atlas/drawing.dxf",
                "size": 180_000,
                "note": "总装图（大文件）",
            },
            {
                "name": "shared/glossary.txt",
                "size": 5_120,
                "note": "项目术语表",
            },
        ],
    },
    {
        "volume_id": "tape-b",
        "label": "B 卷 · ATLAS 模型备份",
        "description": "三维模型与共享素材的周日增量备份。",
        "files": [
            {
                "name": "atlas/model.step",
                "size": 96_000,
                "note": "装配模型",
            },
            {
                "name": "shared/logo.png",
                "size": 24_000,
                "note": "标识素材",
            },
            {
                "name": "legacy/runbook.pdf",
                "size": 64_000,
                "note": "历史运行手册",
            },
        ],
    },
    {
        "volume_id": "tape-c",
        "label": "C 卷 · 报告与照片备份",
        "description": "月度报告与现场照片的归档卷。",
        "files": [
            {
                "name": "atlas/report.pdf",
                "size": 120_000,
                "note": "月度评审报告",
            },
            {
                "name": "shared/photo.jpg",
                "size": 48_000,
                "note": "现场照片",
            },
        ],
    },
]


def _payload(name: str, size: int) -> bytes:
    """Deterministic, non-trivial payload with a readable header."""
    header = (
        f"sample archive member: {name}\n"
        "recovery drill payload - deterministic bytes follow\n"
    ).encode("utf-8")
    if size <= len(header):
        return header[:size]
    digest = hashlib.sha256(name.encode("utf-8"))
    counter = 0
    chunks = [header]
    remaining = size - len(header)
    while remaining > 0:
        block = hashlib.sha256(digest.digest() + counter.to_bytes(8, "big")).digest()
        chunks.append(block)
        remaining -= len(block)
        counter += 1
    return b"".join(chunks)[:size]


def _tar_info(name: str, size: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name=name)
    info.size = size
    info.mtime = MTIME
    info.mode = 0o644
    info.uid = 0
    info.gid = 0
    info.uname = "archive"
    info.gname = "archive"
    info.type = tarfile.REGTYPE
    return info


def build_volumes(dest: Path, volumes=SAMPLE_VOLUMES, *, quiet: bool = False) -> dict:
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    manifest = {
        "generated_by": "scripts/build_sample_volumes.py",
        "format": 1,
        "volumes": [],
    }

    for volume in volumes:
        tar_path = dest / f"{volume['volume_id']}.tar"
        with tarfile.open(tar_path, "w", format=tarfile.USTAR_FORMAT) as tar:
            for spec in volume["files"]:
                data = _payload(spec["name"], spec["size"])
                tar.addfile(_tar_info(spec["name"], len(data)), io.BytesIO(data))

        # Re-open so offsets come from the real TAR layout (headers + padding).
        files = []
        with tarfile.open(tar_path, "r:") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                extracted = tar.extractfile(member)
                assert extracted is not None
                digest = hashlib.sha256()
                while True:
                    chunk = extracted.read(64 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                note = next(
                    (s.get("note", "") for s in volume["files"] if s["name"] == member.name),
                    "",
                )
                files.append(
                    {
                        "name": member.name,
                        "size": member.size,
                        "offset": member.offset_data,
                        "sha256": digest.hexdigest(),
                        "note": note,
                    }
                )
        files.sort(key=lambda item: item["offset"])

        tar_digest = hashlib.sha256()
        with tar_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                tar_digest.update(chunk)

        manifest["volumes"].append(
            {
                "volume_id": volume["volume_id"],
                "label": volume["label"],
                "description": volume["description"],
                "tar_file": tar_path.name,
                "tar_sha256": tar_digest.hexdigest(),
                "tar_size": tar_path.stat().st_size,
                "files": files,
            }
        )

    manifest_path = dest / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if not quiet:
        total_files = sum(len(v["files"]) for v in manifest["volumes"])
        total_bytes = sum(
            f["size"] for v in manifest["volumes"] for f in v["files"]
        )
        print(
            f"built {len(manifest['volumes'])} volumes, {total_files} files, "
            f"{total_bytes} bytes of file data in {dest}"
        )
        for volume in manifest["volumes"]:
            print(
                f"  {volume['volume_id']}: {volume['tar_size']} bytes, "
                f"{len(volume['files'])} files"
            )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "dest",
        nargs="?",
        default=str(Path(__file__).resolve().parent.parent / "volumes"),
        help="directory for the generated TAR volumes (default: ./volumes)",
    )
    args = parser.parse_args()
    build_volumes(Path(args.dest))


if __name__ == "__main__":
    main()
