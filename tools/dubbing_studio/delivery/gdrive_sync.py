"""交付目录镜像同步与 100% SHA-256 逐文件对账校验（零残留旧哈希文件）。"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from ..core.dsp_clean import sha256_file


def sync_and_verify_parity(
    local_dir: Path | str,
    remote_dir: Path | str,
    prune_stale: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """将本地交付目录同步到目标目录（如 Google Drive 本地挂载），并做 100% SHA-256 校验。"""
    src_root = Path(local_dir).resolve()
    dst_root = Path(remote_dir).resolve()
    if not src_root.is_dir():
        raise FileNotFoundError(f"本地交付目录不存在: {src_root}")

    src_files = {
        p.relative_to(src_root).as_posix(): p
        for p in sorted(src_root.rglob("*"))
        if p.is_file()
    }
    copied: list[str] = []
    skipped_same: list[str] = []
    pruned: list[str] = []

    if not dry_run:
        dst_root.mkdir(parents=True, exist_ok=True)

    for rel, sp in src_files.items():
        dp = dst_root / rel
        s_sha = sha256_file(sp)
        if dp.is_file() and sha256_file(dp) == s_sha:
            skipped_same.append(rel)
            continue
        if not dry_run:
            dp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sp, dp)
        copied.append(rel)

    if prune_stale and dst_root.is_dir():
        for dp in sorted(dst_root.rglob("*")):
            if not dp.is_file():
                continue
            rel = dp.relative_to(dst_root).as_posix()
            if rel not in src_files:
                if not dry_run:
                    dp.unlink()
                pruned.append(rel)

    # 最终 100% SHA-256 逐文件校验
    mismatches: list[str] = []
    if not dry_run:
        for rel, sp in src_files.items():
            dp = dst_root / rel
            if not dp.is_file() or sha256_file(dp) != sha256_file(sp):
                mismatches.append(rel)

    return {
        "passed": len(mismatches) == 0,
        "dry_run": dry_run,
        "total_files": len(src_files),
        "copied_count": len(copied),
        "skipped_same_count": len(skipped_same),
        "pruned_stale_count": len(pruned),
        "mismatches": mismatches,
    }
