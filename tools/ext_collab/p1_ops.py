"""P1 external collaboration CLI commands: pack-w2, pack-w3, pack-p1-audit, validate-p1, merge-p1-audit."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from ext_collab.common import (
    EpisodePaths,
    make_run_id,
    read_json,
    resolve_episode_paths,
    utc_now_iso,
    write_json_atomic,
)
from ext_collab.p1_lint import lint_episode_p1
from ext_collab.p1_pack import collect_stage_a_units, pack_p1_audit, pack_w2, pack_w3

_BATCH_OPS_SCRIPT = Path(__file__).resolve().parents[2] / ".agents/skills/video-recreation/scripts/batch_ops.py"


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--episode-dir", help="单集目录（在制工作区/分集/原片分析）")
    parser.add_argument("--project-dir", help="项目根目录（与 --episode 配对）")
    parser.add_argument("--episode", help="分集名，如 第01集")
    parser.add_argument("--out-dir", help="外协输出目录覆盖路径（默认 _ext_handoff）")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")


def _paths_from_args(args: argparse.Namespace) -> EpisodePaths:
    return resolve_episode_paths(
        episode_dir=args.episode_dir,
        project_dir=args.project_dir,
        episode=args.episode,
        out_dir=args.out_dir,
    )


def _collect_expected_units(paths: EpisodePaths) -> tuple[set[str], Path | None]:
    manifest_fp: Path | None = None
    for cand in (paths.work_dir / "待生图帧清单.json", paths.delivery_dir / "待生图帧清单.json"):
        if cand.is_file():
            manifest_fp = cand
            break
    if manifest_fp:
        doc = read_json(manifest_fp, {})
        raw = doc.get("units", doc) if isinstance(doc, dict) else doc
        if isinstance(raw, dict):
            return set(str(k) for k in raw.keys()), manifest_fp
        if isinstance(raw, list):
            ids = {str(u.get("unit_id") or u.get("unit")) for u in raw if isinstance(u, dict) and (u.get("unit_id") or u.get("unit"))}
            if ids:
                return ids, manifest_fp

    expected: set[str] = set()
    for u in collect_stage_a_units(paths):
        uid = str(u.get("unit_id") or u.get("unit") or "")
        if uid:
            expected.add(uid)
    for fp in sorted(list(paths.work_dir.glob("scene_prompts_s*.json")) + list(paths.work_dir.glob("ms_*.json"))):
        doc = read_json(fp, {})
        if not isinstance(doc, dict):
            continue
        for seg in doc.get("segments") or []:
            if not isinstance(seg, dict):
                continue
            uid = str(seg.get("first_frame_unit_id") or f"{seg.get('segment', 'seg')}_{seg.get('shot', 'shot')}_首帧")
            expected.add(uid)
            if seg.get("need_tail_frame") and isinstance(seg.get("tail_frame"), dict):
                tuid = str(seg["tail_frame"].get("unit_id") or uid.replace("_首帧", "_尾帧"))
                expected.add(tuid)
    return expected, manifest_fp


def _detect_author_meta(paths: EpisodePaths) -> tuple[str, str]:
    cands = [paths.work_dir / "stage_a_prompts.json"] + sorted(paths.work_dir.glob("scene_prompts_s*.json")) + sorted(paths.work_dir.glob("ms_*.json"))
    for fp in cands:
        doc = read_json(fp)
        if isinstance(doc, dict) and doc.get("author_agent"):
            return str(doc["author_agent"]), str(doc.get("author_run_id") or "")
    return "aistudio-gemini", ""


def merge_p1_audit(
    paths: EpisodePaths,
    *,
    shards_dir: Path | None = None,
    out_file: Path | None = None,
    author_agent: str | None = None,
    author_run_id: str | None = None,
    inspector_agent: str = "gemini-desktop",
    inspector_run_id: str | None = None,
    include_stage_a_audit: bool = True,
) -> dict[str, Any]:
    sdir = shards_dir.resolve() if shards_dir else (paths.handoff_dir / "p1_audit")
    target_out = out_file.resolve() if out_file else (paths.work_dir / "prompt_visual_audit.json")

    det_author, det_run_id = _detect_author_meta(paths)
    final_author = (author_agent or det_author or "aistudio-gemini").strip()
    final_author_run = (author_run_id or det_run_id or make_run_id("aistudio_p1")).strip()
    final_inspector = inspector_agent.strip()
    final_inspector_run = (inspector_run_id or make_run_id("gemini_desktop_p1_audit")).strip()

    errors: list[str] = []
    if final_author.lower() == final_inspector.lower():
        errors.append(f"SAME_AUTHOR_INSPECTOR_FORBIDDEN: author_agent={final_author} 与 inspector_agent={final_inspector} 不可相同")
    if not final_author_run or not final_inspector_run or final_author_run == final_inspector_run:
        errors.append("INVALID_OR_IDENTICAL_RUN_ID: author_run_id 与 inspector_run_id 必须非空且严格区分")

    expected_units, manifest_fp = _collect_expected_units(paths)
    if not expected_units:
        errors.append("NO_EXPECTED_UNITS: 未从待生图帧清单或 P1 提示词中解析到任何单元")

    shard_files: list[Path] = []
    if sdir.is_dir():
        shard_files.extend(sorted(sdir.glob("audit_*.json")))
    has_stage_a_shard = any(p.name == "audit_stage_a.json" for p in shard_files)
    if include_stage_a_audit and not has_stage_a_shard:
        for legacy in (paths.work_dir / "stage_a_visual_audit.json", paths.work_dir / "audit" / "stage_a_visual_audit.json"):
            if legacy.is_file():
                shard_files.append(legacy)
                break

    if not shard_files:
        errors.append(f"NO_AUDIT_SHARDS: 目录 {sdir} 中未找到 audit_*.json 分片")

    merged_units: dict[str, dict[str, Any]] = {}
    used_shards: list[str] = []
    for sf in shard_files:
        doc = read_json(sf)
        if not isinstance(doc, dict) or not isinstance(doc.get("units"), dict):
            errors.append(f"INVALID_SHARD_SCHEMA: {sf.name} 缺少合法 units 对象")
            continue
        used_shards.append(str(sf))
        for uid, info in doc["units"].items():
            if not isinstance(info, dict):
                errors.append(f"INVALID_UNIT_ENTRY: {sf.name}::{uid}")
                continue
            status = str(info.get("status", "")).upper()
            if uid in merged_units and str(merged_units[uid].get("status", "")).upper() != status:
                errors.append(f"CONFLICTING_SHARD_STATUS: {uid} 在多份分片中结论冲突")
            merged_units[uid] = dict(info)

    missing_units = sorted(expected_units - set(merged_units.keys()))
    failed_units = sorted(uid for uid, info in merged_units.items() if str(info.get("status", "")).upper() != "PASS")
    short_notes = sorted(uid for uid, info in merged_units.items() if len(str(info.get("notes") or "").strip()) < 8)

    if missing_units:
        errors.append(f"MISSING_AUDIT_UNITS({len(missing_units)}): {missing_units[:10]}")
    if failed_units:
        errors.append(f"FAILED_AUDIT_UNITS({len(failed_units)}): {failed_units[:10]}")
    if short_notes:
        errors.append(f"EMPTY_OR_SHORT_NOTES({len(short_notes)}): {short_notes[:10]}")

    if errors:
        return {
            "passed": False,
            "episode": paths.episode,
            "expected_count": len(expected_units),
            "audited_count": len(merged_units),
            "missing_units": missing_units,
            "failed_units": failed_units,
            "short_notes_units": short_notes,
            "shards_checked": used_shards,
            "errors": errors,
        }

    merged_doc = {
        "schema_version": "4.9",
        "episode": paths.episode,
        "status": "PASS",
        "passed": True,
        "author_agent": final_author,
        "author_run_id": final_author_run,
        "inspector_agent": final_inspector,
        "inspector_run_id": final_inspector_run,
        "merged_at": utc_now_iso(),
        "audited_count": len(merged_units),
        "shards": used_shards,
        "units": merged_units,
    }
    written = write_json_atomic(target_out, merged_doc)

    stamp_parts = [
        f'python "{_BATCH_OPS_SCRIPT.as_posix()}" stamp-visual-audit',
        f'--audit-json "{written}"',
        f'--project-dir "{paths.project_dir}"',
        f'--episode "{paths.episode}"',
        f'--author-agent "{final_author}"',
        f'--author-run-id "{final_author_run}"',
        f'--inspector-agent "{final_inspector}"',
        f'--inspector-run-id "{final_inspector_run}"',
    ]
    if manifest_fp:
        stamp_parts.append(f'--manifest "{manifest_fp}"')
    return {
        "passed": True,
        "episode": paths.episode,
        "out_file": str(written),
        "expected_count": len(expected_units),
        "audited_count": len(merged_units),
        "shards_merged": used_shards,
        "stamp_command": " ".join(stamp_parts),
    }


def _emit(result: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for k, v in result.items():
            if k not in ("issues", "packed", "shards_merged"):
                print(f"{k}: {v}")
        if result.get("packed"):
            print(f"packed({len(result['packed'])}):")
            for item in result["packed"]:
                print(f"  - {item}")
        if result.get("issues"):
            print(f"issues({len(result['issues'])}):")
            for iss in result["issues"][:30]:
                print(f"  [{iss['level']}] {iss['code']} @ {iss['scope']}: {iss['detail']}")


def _cmd_pack_w2(args: argparse.Namespace) -> int:
    res = pack_w2(_paths_from_args(args), force=args.force)
    _emit(res, args.json)
    return 0


def _cmd_pack_w3(args: argparse.Namespace) -> int:
    res = pack_w3(_paths_from_args(args), micro_scene=args.micro_scene, force=args.force)
    _emit(res, args.json)
    return 0


def _cmd_pack_p1_audit(args: argparse.Namespace) -> int:
    res = pack_p1_audit(_paths_from_args(args), scope=args.scope, inline_rules=args.inline_rules, force=args.force)
    _emit(res, args.json)
    return 0


def _cmd_validate_p1(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    report = lint_episode_p1(paths)
    report_fp = write_json_atomic(paths.handoff_dir / "p1_validate_report.json", report)
    report["report_file"] = str(report_fp)
    _emit(report, args.json)
    return 0 if report["passed"] else 1


def _cmd_merge_p1_audit(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    res = merge_p1_audit(
        paths,
        shards_dir=Path(args.shards_dir) if args.shards_dir else None,
        out_file=Path(args.out_file) if args.out_file else None,
        author_agent=args.author_agent,
        author_run_id=args.author_run_id,
        inspector_agent=args.inspector_agent,
        inspector_run_id=args.inspector_run_id,
        include_stage_a_audit=not args.no_legacy_stage_a,
    )
    _emit(res, args.json)
    return 0 if res["passed"] else 1


def register_subcommands(subparsers: argparse._SubParsersAction) -> None:
    p_w2 = subparsers.add_parser("pack-w2", help="打包 P1-W2 物理切点与 ASR 投喂 AI Studio 生成圣经与 Stage A")
    _add_common_args(p_w2)
    p_w2.add_argument("--force", action="store_true", help="即使圣经已存在也强制重新打包")
    p_w2.set_defaults(func=_cmd_pack_w2)

    p_w3 = subparsers.add_parser("pack-w3", help="按微场次增量打包投喂 AI Studio 编写 V4.9 双轨提示词")
    _add_common_args(p_w3)
    p_w3.add_argument("--micro-scene", help="仅打包指定微场次 ID（如 ms_01）")
    p_w3.add_argument("--force", action="store_true", help="覆盖已存在微场次提示词的跳过逻辑")
    p_w3.set_defaults(func=_cmd_pack_w3)

    p_aud = subparsers.add_parser("pack-p1-audit", help="用 Pillow 合成带 shot_id 横幅的 P1 盲审图板（<=10附件）与轻载荷包")
    _add_common_args(p_aud)
    p_aud.add_argument("--scope", default="all", help="送审范围：all / stage_a / ms_XX（默认 all）")
    p_aud.add_argument("--inline-rules", action="store_true", help="兼容未挂 Skill 模式：将 references/03_p1_audit.md 内联进单份文本包")
    p_aud.add_argument("--force", action="store_true", help="强制重打已通过盲审的范围")
    p_aud.set_defaults(func=_cmd_pack_p1_audit)

    p_val = subparsers.add_parser("validate-p1", help="离线 V4.9 静态体检（3槽image_refs/5槽英文/停服模型/Handles/脱敏）")
    _add_common_args(p_val)
    p_val.set_defaults(func=_cmd_validate_p1)

    p_mrg = subparsers.add_parser("merge-p1-audit", help="校核 100%% 盲审覆盖并合流 prompt_visual_audit.json 与盖章命令")
    _add_common_args(p_mrg)
    p_mrg.add_argument("--shards-dir", help="盲审分片目录（默认 _ext_handoff/p1_audit）")
    p_mrg.add_argument("--out-file", help="合流输出文件路径（默认 <在制工作区>/prompt_visual_audit.json）")
    p_mrg.add_argument("--author-agent", help="执笔模型标识（默认读取提示词或 aistudio-gemini）")
    p_mrg.add_argument("--author-run-id", help="执笔运行 ID（默认读取提示词或自动生成）")
    p_mrg.add_argument("--inspector-agent", default="gemini-desktop", help="盲审模型标识（默认 gemini-desktop）")
    p_mrg.add_argument("--inspector-run-id", help="盲审运行 ID（默认自动生成独立时间戳 ID）")
    p_mrg.add_argument("--no-legacy-stage-a", action="store_true", help="不自动并入在制工作区旧版 stage_a_visual_audit.json")
    p_mrg.set_defaults(func=_cmd_merge_p1_audit)
