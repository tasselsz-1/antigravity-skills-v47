# -*- coding: utf-8 -*-
"""AI 动漫六步流水线 · 第五步「Google Drive 网盘上传与远端校验」（0 GPU）。

职责：
1. 校验第四步 epNN/h3_jobs/manifest.json 及全部引用资产本地存在且非空；
2. 使用本机 rclone（默认 remote gdrive:）推送至 gdrive:ai_anime/<系列名>（默认排除旧 clips/review/草图）；
3. 上传后通过 rclone lsjson 逐项核验云端文件存在性与字节大小 100% 一致；
4. 探查 gdrive:models/minimax_h3 权重缓存状态（只读）；
5. 落盘 epNN/h3_jobs/upload_receipt.json（含 manifest_sha256 与 assets_fingerprint）与 epNN/网盘上传核对单.md。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8")

DEFAULT_EXCLUDES = [
    "clips/**",
    "review/**",
    "**/storyboards/_refs/**",
    "**/__pycache__/**",
    "*.tmp",
]


def find_rclone() -> str:
    preferred = Path.home() / ".local" / "bin" / "rclone.exe"
    if preferred.is_file():
        return str(preferred)
    found = shutil.which("rclone")
    if found:
        return found
    raise FileNotFoundError("未找到 rclone 可执行文件（已检查 ~/.local/bin/rclone.exe 与 PATH）")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_required_files(
    series_dir: Path, episode: str, only_parts: list[str]
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Path]]:
    ep_dir = series_dir / episode
    jobs_dir = ep_dir / "h3_jobs"
    manifest_path = jobs_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"未找到第四步任务清单: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    all_jobs = manifest.get("jobs") or []
    selected = [j for j in all_jobs if not only_parts or j.get("part") in only_parts]
    if not selected:
        avail = [str(j.get("part")) for j in all_jobs]
        raise ValueError(f"按 --only-parts {only_parts} 未匹配到段落，可用段号: {avail}")

    req_map: dict[str, Path] = {}
    errors: list[str] = []

    def add_rel(rel_posix: str, label: str) -> None:
        norm = rel_posix.replace("\\", "/").lstrip("/")
        p = (series_dir / norm).resolve()
        if not p.is_file() or p.stat().st_size <= 0:
            errors.append(f"缺失或空文件 ({label}): {norm}")
            return
        req_map[norm] = p

    add_rel(f"{episode}/h3_jobs/manifest.json", "manifest")
    if (series_dir / "series.json").is_file():
        add_rel("series.json", "series.json")
    if (ep_dir / "episode.json").is_file():
        add_rel(f"{episode}/episode.json", "episode.json")

    for j in selected:
        part = str(j.get("part") or "?")
        for mf in j.get("missing_files") or []:
            errors.append(f"段 {part} 在 manifest 中标记缺料: {mf}")
        if j.get("api_file"):
            add_rel(f"{episode}/h3_jobs/{j['api_file']}", f"段{part} API图")
        if j.get("prompt_file"):
            add_rel(f"{episode}/h3_jobs/{j['prompt_file']}", f"段{part} H3提示词")
        for ri in j.get("ref_images") or []:
            add_rel(str(ri["src_rel"]), f"段{part} {ri.get('tag','')} {ri.get('name','')}")
        for ra in j.get("ref_audios") or []:
            add_rel(str(ra["src_rel"]), f"段{part} {ra.get('tag','')} {ra.get('name','')}")

    if errors:
        raise ValueError("第四步任务包本地核验未通过：\n  - " + "\n  - ".join(errors))
    return manifest, selected, req_map


def compute_fingerprints(series_dir: Path, episode: str, req_map: dict[str, Path]) -> tuple[str, str, list[dict[str, Any]]]:
    manifest_rel = f"{episode}/h3_jobs/manifest.json"
    manifest_sha = sha256_file(req_map[manifest_rel])
    items: list[dict[str, Any]] = []
    agg = hashlib.sha256()
    for rel in sorted(req_map.keys()):
        p = req_map[rel]
        size = p.stat().st_size
        digest = manifest_sha if rel == manifest_rel else sha256_file(p)
        items.append({"rel_path": rel, "local_size": size, "sha256": digest})
        agg.update(f"{rel}|{size}|{digest}\n".encode("utf-8"))
    return manifest_sha, agg.hexdigest(), items


def run_cmd(cmd: list[str], capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )


def ensure_remote_configured(rclone_bin: str, remote: str) -> None:
    if not remote.endswith(":"):
        return
    res = run_cmd([rclone_bin, "listremotes"], capture=True)
    if res.returncode != 0:
        raise RuntimeError(f"rclone listremotes 失败: {(res.stderr or res.stdout).strip()}")
    remotes = [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]
    if remote not in remotes:
        raise RuntimeError(f"本机 rclone 未配置目标网盘 '{remote}'（已配置: {remotes}）")


def query_remote_files(rclone_bin: str, remote_dest: str) -> dict[str, dict[str, Any]]:
    res = run_cmd([rclone_bin, "lsjson", "--recursive", "--files-only", remote_dest], capture=True)
    if res.returncode != 0:
        raise RuntimeError(f"远端校验 rclone lsjson 失败 ({remote_dest}): {(res.stderr or res.stdout).strip()}")
    raw = json.loads(res.stdout or "[]")
    out: dict[str, dict[str, Any]] = {}
    for entry in raw:
        p = str(entry.get("Path") or "").replace("\\", "/").lstrip("/")
        if p:
            out[p] = {"size": int(entry.get("Size", -1)), "mod_time": entry.get("ModTime")}
    return out


def probe_model_cache(rclone_bin: str, remote: str, cache_dir: str) -> dict[str, Any]:
    target = f"{remote}{cache_dir.strip('/')}"
    res = run_cmd([rclone_bin, "lsjson", "--recursive", "--files-only", target], capture=True)
    if res.returncode != 0:
        return {"path": target, "checked": True, "ready": False, "file_count": 0, "total_gb": 0.0, "note": "远端目录不存在或暂不可达"}
    try:
        entries = json.loads(res.stdout or "[]")
    except Exception:
        return {"path": target, "checked": True, "ready": False, "file_count": 0, "total_gb": 0.0, "note": "返回非标准 JSON"}
    total_bytes = sum(int(e.get("Size", 0)) for e in entries)
    ready = len(entries) >= 3 and total_bytes >= 5 * 1024**3
    return {
        "path": target,
        "checked": True,
        "ready": ready,
        "file_count": len(entries),
        "total_gb": round(total_bytes / (1024**3), 2),
        "note": "G 盘权重缓存已就绪" if ready else "文件数或体积偏小，如需提速可先跑第六步 precache_colab_cli.ps1",
    }


def check_receipt_cmd(series_dir: Path, episode: str, only_parts: list[str], want_drive_dir: str, as_json: bool) -> int:
    receipt_path = series_dir / episode / "h3_jobs" / "upload_receipt.json"
    if not receipt_path.is_file():
        msg = {"valid": False, "reason": f"未找到第五步上传回执: {receipt_path}"}
        print(json.dumps(msg, ensure_ascii=False) if as_json else f"❌ {msg['reason']}")
        return 2
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        _, _, req_map = collect_required_files(series_dir, episode, only_parts)
        cur_m_sha, cur_fp, cur_items = compute_fingerprints(series_dir, episode, req_map)
    except Exception as exc:
        msg = {"valid": False, "reason": str(exc)}
        print(json.dumps(msg, ensure_ascii=False) if as_json else f"❌ {exc}")
        return 2

    reasons: list[str] = []
    if receipt.get("status") != "ok":
        reasons.append(f"回执状态非 ok ({receipt.get('status')})")
    if receipt.get("manifest_sha256") != cur_m_sha:
        reasons.append("本地 manifest.json 在上次上传后已变更")
    if receipt.get("assets_fingerprint") != cur_fp:
        old_by_rel = {f["rel_path"]: f.get("sha256") for f in (receipt.get("verified_files") or [])}
        changed = [f["rel_path"] for f in cur_items if old_by_rel.get(f["rel_path"]) != f["sha256"]]
        reasons.append(f"本地素材指纹已更新，需重跑第五步上传: {changed[:6]}")
    if want_drive_dir and receipt.get("drive_series_dir") != want_drive_dir.strip("/"):
        reasons.append(f"云端目录不一致（回执={receipt.get('drive_series_dir')}，目标={want_drive_dir.strip('/')}）")

    valid = not reasons
    payload = {
        "valid": valid,
        "drive_series_dir": receipt.get("drive_series_dir"),
        "drive_full_path": receipt.get("drive_full_path"),
        "uploaded_at": receipt.get("uploaded_at"),
        "manifest_sha256": cur_m_sha,
        "reasons": reasons,
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    elif valid:
        print(f"✅ 第五步上传回执有效: {payload['drive_full_path']} (上传于 {payload['uploaded_at']})")
    else:
        print("❌ 第五步上传回执已失效: " + "；".join(reasons))
    return 0 if valid else 2


def write_upload_sheet(ep_dir: Path, series_dir: Path, receipt: dict[str, Any], selected_jobs: list[dict[str, Any]]) -> Path:
    ep = receipt["episode"]
    nb = receipt["notebook_params"]
    mc = receipt["model_cache"]
    lines = [
        f"# 第五步 Google Drive 网盘上传核对单（{ep}）",
        "",
        f"- **上传时间（UTC）**：`{receipt['uploaded_at']}`",
        f"- **本地工程目录**：`{series_dir}`",
        f"- **云端目标路径**：`{receipt['drive_full_path']}`",
        f"- **上传模式**：`{receipt['upload_mode']}`",
        f"- **覆盖段数**：`{len(selected_jobs)}` 段（`{', '.join(str(j['part']) for j in selected_jobs)}`）",
        f"- **远端校验结果**：`{receipt['verified_files_count']}/{receipt['verified_files_count']}` 项 100% 匹配（共 `{round(receipt['verified_total_bytes'] / (1024*1024), 2)} MB`）",
        f"- **manifest SHA256**：`{receipt['manifest_sha256'][:16]}...`",
        f"- **G 盘权重缓存**：`{mc['path']}` → `{'✅ 已就绪' if mc.get('ready') else '⚠️ ' + str(mc.get('note','未核查'))}`（{mc.get('file_count',0)} 个文件，{mc.get('total_gb',0)} GB）",
        "",
        "## 远端校验通过文件明细",
        "",
        "| 相对路径 | 本地字节 | 云端字节 | 状态 |",
        "| :--- | ---: | ---: | :---: |",
    ]
    for item in receipt["verified_files"]:
        lines.append(f"| `{item['rel_path']}` | {item['local_size']} | {item['remote_size']} | ✅ |")

    lines += [
        "",
        "## 下一步：进入第六步 Colab 生视频（`anime-s6-colab-video`）",
        "",
        "### 通道 A：本机 CLI 全自动出片（自动命中本回执免重复上传）",
        "```powershell",
        'powershell -ExecutionPolicy Bypass -File "<WORKSPACE_ROOT>\\.agents\\skills\\anime-s6-colab-video\\scripts\\run_colab_cli.ps1" `',
        f'  -SeriesLocalDir "{series_dir}" -Episode "{ep}" -Gpu "G4"',
        "```",
        "",
        "### 通道 B：Colab 网页端 Notebook 直填参数（`MiniMax_H3_Colab_H200.ipynb`）",
        "```python",
        f'SERIES_DIR = "{nb["SERIES_DIR"]}"',
        f'EPISODE = "{nb["EPISODE"]}"',
        f'USE_EXISTING_MANIFEST = {nb["USE_EXISTING_MANIFEST"]}',
        "```",
        "",
    ]
    out = ep_dir / "网盘上传核对单.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="第五步：上传本地 H3 工程素材与任务包到 Google Drive 并远端核验（0 GPU）")
    parser.add_argument("series_dir", help="系列工程目录（含 series.json、refs/、epNN/h3_jobs/manifest.json）")
    parser.add_argument("episode", help="集号目录名（如 ep01）")
    parser.add_argument("--remote", default="gdrive:", help="rclone remote 名（默认 gdrive:）")
    parser.add_argument("--drive-dir", default="", help="云端相对目录（默认 ai_anime/<SERIES目录名>）")
    parser.add_argument("--dest-override", default="", help="高级/测试参数：直接覆盖 rclone 目标路径")
    parser.add_argument("--only-parts", default="", help="仅校验/上传指定段，逗号分隔（如 S01,S02）")
    parser.add_argument("--only-manifest-files", action="store_true", help="仅精准上传 manifest 引用的最小必需文件集")
    parser.add_argument("--include-clips", action="store_true", help="整工程同步时一并包含 clips/（默认排除）")
    parser.add_argument("--transfers", type=int, default=4, help="rclone 并发传输数（默认 4）")
    parser.add_argument("--checkers", type=int, default=8, help="rclone 并发校验数（默认 8）")
    parser.add_argument("--dry-run", action="store_true", help="仅演习本地核验与待传清单，不实际上传也不写回执")
    parser.add_argument("--verify-only", action="store_true", help="跳过上传，仅做远端一致性核验并刷新回执")
    parser.add_argument("--check-receipt", action="store_true", help="仅离线核验已有 upload_receipt.json 是否仍与本地一致")
    parser.add_argument("--model-cache-dir", default="models/minimax_h3", help="G 盘权重缓存目录（只读探查）")
    parser.add_argument("--skip-cache-check", action="store_true", help="跳过 G 盘权重缓存只读探查")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出关键结果")
    args = parser.parse_args()

    series_dir = Path(args.series_dir).expanduser().resolve()
    ep = args.episode
    ep_dir = series_dir / ep
    only_parts = [p.strip() for p in args.only_parts.split(",") if p.strip()]
    drive_series_dir = (args.drive_dir.strip("/") if args.drive_dir else f"ai_anime/{series_dir.name}")

    if args.check_receipt:
        return check_receipt_cmd(series_dir, ep, only_parts, args.drive_dir, args.json)

    try:
        rclone_bin = find_rclone()
        manifest, selected_jobs, req_map = collect_required_files(series_dir, ep, only_parts)
        manifest_sha, assets_fp, local_items = compute_fingerprints(series_dir, ep, req_map)
        remote_dest = args.dest_override or f"{args.remote}{drive_series_dir}"
        if not args.dest_override:
            ensure_remote_configured(rclone_bin, args.remote)
    except Exception as exc:
        print(f"❌ 第五步前置校验失败: {exc}", file=sys.stderr)
        return 1

    upload_mode = "only-manifest-files" if args.only_manifest_files else "series-sync"
    print(f"📦 本地校验通过: {len(local_items)} 项必需文件 | 目标: {remote_dest} | 模式: {upload_mode}")

    if not args.verify_only:
        if args.only_manifest_files:
            files_list = ep_dir / "h3_jobs" / "_rclone_files_from.tmp"
            try:
                files_list.write_text("\n".join(sorted(req_map.keys())) + "\n", encoding="utf-8")
                cmd = [
                    rclone_bin, "copy", str(series_dir), remote_dest,
                    "--files-from", str(files_list),
                    "--transfers", str(args.transfers),
                    "--checkers", str(args.checkers),
                    "--retries", "3",
                ]
                if args.dry_run:
                    cmd.append("--dry-run")
                res = run_cmd(cmd)
            finally:
                files_list.unlink(missing_ok=True)
        else:
            cmd = [
                rclone_bin, "copy", str(series_dir), remote_dest,
                "--transfers", str(args.transfers),
                "--checkers", str(args.checkers),
                "--retries", "3",
            ]
            for pat in DEFAULT_EXCLUDES:
                if args.include_clips and pat == "clips/**":
                    continue
                cmd.extend(["--exclude", pat])
            if args.dry_run:
                cmd.append("--dry-run")
            res = run_cmd(cmd)
        if res.returncode != 0:
            print(f"❌ rclone 上传失败，退出码 {res.returncode}", file=sys.stderr)
            return res.returncode

    if args.dry_run:
        print("✅ Dry-run 演习完成（未实际上传，未写入 upload_receipt.json）。")
        return 0

    try:
        remote_map = query_remote_files(rclone_bin, remote_dest)
    except Exception as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1

    mismatches: list[str] = []
    verified_files: list[dict[str, Any]] = []
    total_bytes = 0
    for item in local_items:
        rel = item["rel_path"]
        rm = remote_map.get(rel)
        if not rm:
            mismatches.append(f"云端缺失: {rel}")
            continue
        if rm["size"] != item["local_size"]:
            mismatches.append(f"字节大小不一致: {rel} (本地={item['local_size']}, 云端={rm['size']})")
            continue
        verified_files.append({
            "rel_path": rel,
            "local_size": item["local_size"],
            "remote_size": rm["size"],
            "sha256": item["sha256"],
        })
        total_bytes += item["local_size"]

    if mismatches:
        print("❌ 远端完整性校验失败（未写出成功回执）：", file=sys.stderr)
        for m in mismatches:
            print(f"  - {m}", file=sys.stderr)
        return 1

    if args.skip_cache_check or args.dest_override:
        model_cache = {"path": f"{args.remote}{args.model_cache_dir}", "checked": False, "ready": False, "file_count": 0, "total_gb": 0.0, "note": "已跳过权重缓存探查"}
    else:
        model_cache = probe_model_cache(rclone_bin, args.remote, args.model_cache_dir)

    receipt = {
        "schema": "anime-drive-upload/v1",
        "status": "ok",
        "uploaded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "remote": args.remote,
        "drive_series_dir": drive_series_dir,
        "drive_full_path": remote_dest,
        "episode": ep,
        "parts": [str(j.get("part")) for j in selected_jobs],
        "upload_mode": upload_mode,
        "manifest_sha256": manifest_sha,
        "assets_fingerprint": assets_fp,
        "verified_files_count": len(verified_files),
        "verified_total_bytes": total_bytes,
        "verified_files": verified_files,
        "model_cache": model_cache,
        "notebook_params": {
            "SERIES_DIR": f"/content/drive/MyDrive/{drive_series_dir}",
            "EPISODE": ep,
            "USE_EXISTING_MANIFEST": True,
        },
    }
    receipt_path = ep_dir / "h3_jobs" / "upload_receipt.json"
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    sheet_path = write_upload_sheet(ep_dir, series_dir, receipt, selected_jobs)

    if args.json:
        print(json.dumps({"status": "ok", "receipt": str(receipt_path), "sheet": str(sheet_path), "drive_full_path": remote_dest, "verified_files_count": len(verified_files)}, ensure_ascii=False))
    else:
        print(f"✅ 第五步网盘上传与远端校验全部通过！")
        print(f"   云端目录: {remote_dest}")
        print(f"   校验文件: {len(verified_files)} 项 ({round(total_bytes / (1024*1024), 2)} MB)")
        print(f"   上传回执: {receipt_path}")
        print(f"   核对报告: {sheet_path}")
        print(f"   权重缓存: {model_cache['note']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
