"""P2 Flow 4x comparison-board packer for Gemini Desktop (<=6 units/page, <=10 attachments)."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from ext_collab.board_render import render_p2_qc_board
from ext_collab.common import (
    EpisodePaths,
    read_json,
    utc_now_iso,
    write_json_atomic,
    write_text_atomic,
)

_SKILL_REF_04 = Path(__file__).resolve().parent / "gemini_skills" / "video-recreation-qc" / "references" / "04_p2_flow4x_qc.md"
TERMINAL_FLOW_EXIT_CODES = {43, 47, 49}
TERMINAL_FLOW_STATUSES = {
    "CONTENT_POLICY",
    "SAME_IMAGE_SUSPECT",
    "BLOCKED",
    "TERMINAL_FAILED",
    "POLICY_BLOCKED",
    "WAF_BLOCKED",
}


def _safe_filename(text: str) -> str:
    return re.sub(r'[<>:"/\\|?*\s]+', "_", text).strip("_") or "unit"


def resolve_project_asset(paths: EpisodePaths, raw_path: str | None) -> Path | None:
    if not raw_path:
        return None
    p = Path(str(raw_path))
    if p.is_absolute():
        return p
    cand = paths.project_dir / p
    if cand.exists():
        return cand
    cand2 = paths.work_dir / p
    if cand2.exists():
        return cand2
    return cand


def load_batch_jobs(batch_dir: Path) -> tuple[str, list[dict[str, Any]]]:
    jobs_fp = batch_dir / "jobs.json"
    if not jobs_fp.is_file():
        raise FileNotFoundError(f"未找到批次作业清单: {jobs_fp}")
    doc = read_json(jobs_fp, {})
    if isinstance(doc, dict):
        batch_id = str(doc.get("batch_id") or batch_dir.name)
        jobs = doc.get("jobs", [])
    elif isinstance(doc, list):
        batch_id = batch_dir.name
        jobs = doc
    else:
        raise ValueError(f"jobs.json 格式非法: {jobs_fp}")
    if not isinstance(jobs, list) or not jobs:
        raise ValueError(f"jobs.json 作业列表为空: {jobs_fp}")
    return batch_id, [j for j in jobs if isinstance(j, dict)]


def detect_flow_work_dir(batch_dir: Path, round_num: int, override: Path | None = None) -> Path:
    if override is not None:
        return override.resolve()
    candidates = (
        [batch_dir / "_flow_work_remedy", batch_dir / "remedy_flow", batch_dir / "_flow_remedy"]
        if round_num == 2
        else [batch_dir / "_flow_work", batch_dir / "flow_work", batch_dir]
    )
    for cand in candidates:
        if (cand / "flow_image_state.json").is_file() or (cand / "flow_image_plan.json").is_file():
            return cand
    return batch_dir / ("_flow_work_remedy" if round_num == 2 else "_flow_work")


def load_flow_state_map(flow_work_dir: Path) -> dict[str, dict[str, Any]]:
    doc = read_json(flow_work_dir / "flow_image_state.json", {})
    if isinstance(doc, dict) and isinstance(doc.get("jobs"), dict):
        return {str(k): v for k, v in doc["jobs"].items() if isinstance(v, dict)}
    return {}


def find_flow_job_entry(
    state_map: dict[str, dict[str, Any]],
    unit_id: str,
    round_num: int,
) -> tuple[str, dict[str, Any] | None]:
    if round_num == 2:
        for key in (f"{unit_id}_remedy1", f"{unit_id}_remedy", unit_id):
            if key in state_map:
                return key, state_map[key]
        return f"{unit_id}_remedy1", None
    if unit_id in state_map:
        return unit_id, state_map[unit_id]
    return unit_id, None


def extract_candidates(
    state_entry: dict[str, Any] | None,
    batch_dir: Path,
    unit_id: str,
    round_num: int,
) -> tuple[list[dict[str, Any]], Path | None]:
    cands: list[dict[str, Any]] = []
    pick_grid: Path | None = None
    if isinstance(state_entry, dict):
        raw_pg = state_entry.get("pick_grid")
        if raw_pg and Path(str(raw_pg)).is_file():
            pick_grid = Path(str(raw_pg))
        raw_cands = state_entry.get("candidates") or []
        if isinstance(raw_cands, list):
            for idx, item in enumerate(raw_cands, start=1):
                if isinstance(item, dict):
                    c_idx = int(item.get("index") or idx)
                    raw_p = item.get("local_path") or item.get("path") or item.get("file") or item.get("out_file")
                    if raw_p:
                        cands.append({"index": c_idx, "path": str(raw_p), "media_id": item.get("media_id")})
                elif isinstance(item, str) and item.strip():
                    cands.append({"index": idx, "path": item.strip(), "media_id": None})
        valid = [c for c in cands if Path(c["path"]).is_file()]
        if valid:
            return sorted(valid, key=lambda x: x["index"]), pick_grid
        out_f = state_entry.get("out_file")
        if out_f and Path(str(out_f)).is_file():
            return [{"index": 1, "path": str(out_f), "media_id": state_entry.get("media_id")}], pick_grid

    # Fallback: scan unit directory directly (supports 1x / legacy batches without flow_image_state)
    unit_dir = batch_dir / unit_id
    fallbacks = (
        [unit_dir / "补救" / "补救.png", unit_dir / "补救" / ".flow_raw_补救.png"]
        if round_num == 2
        else [unit_dir / "初始.png", unit_dir / ".flow_raw_初始.png"]
    )
    for fp in fallbacks:
        if fp.is_file():
            return [{"index": 1, "path": str(fp), "media_id": None}], pick_grid
    return [], pick_grid


def detect_terminal_flow_error(
    state_entry: dict[str, Any] | None,
    candidates: list[dict[str, Any]],
    pick_grid: Path | None,
) -> tuple[str | None, int | None]:
    """Return (terminal_error_label, exit_code) ONLY when Flow hit terminal 47/43/49 with 0 valid outputs."""
    if not isinstance(state_entry, dict):
        return None, None
    status = str(state_entry.get("status") or "").upper()
    raw_code = state_entry.get("exit_code") or state_entry.get("last_exit_code") or state_entry.get("error_code")
    code: int | None = None
    try:
        if raw_code is not None and str(raw_code).strip() != "":
            code = int(raw_code)
    except (TypeError, ValueError):
        code = None

    has_output = bool(candidates) or bool(pick_grid and pick_grid.is_file())
    if has_output:
        return None, code

    if code in TERMINAL_FLOW_EXIT_CODES or status in TERMINAL_FLOW_STATUSES:
        tag = f"exit {code}" if code is not None else status
        if status and code is not None:
            tag = f"{status} (exit {code})"
        return tag, code
    return None, code


def _label_ref_slot(slot_idx: int, raw_path: str, is_char_card: bool) -> str:
    low = raw_path.replace("\\", "/")
    if slot_idx == 1 and ("ref_clean_frames" in low or "净参考" in low or "_源" in low):
        return "IMAGE 1 · 净参考帧 (构图/机位)"
    if "场景参考" in low or "_母图" in low:
        return f"IMAGE {slot_idx} · Stage A 场景母图"
    if "角色合集" in low or "合集_" in low:
        return f"IMAGE {slot_idx} · 多人角色合集"
    if "人物/" in low or "_肖像" in low or "_主体" in low:
        return f"IMAGE {slot_idx} · Stage A 角色母图"
    if is_char_card:
        return f"REF {slot_idx} · 角色设定参考"
    return f"IMAGE {slot_idx} · 参考基准图"


def _build_ref_items(
    paths: EpisodePaths,
    batch_dir: Path,
    job: dict[str, Any],
    unit_id: str,
    round_num: int,
) -> list[dict[str, Any]]:
    is_char_card = str(job.get("type") or job.get("asset_type") or "") == "character" or any(
        tok in unit_id for tok in ("_肖像", "_主体")
    )
    raw_refs = list(job.get("image_refs") or job.get("reference_images") or job.get("refs") or [])
    items: list[dict[str, Any]] = []

    if round_num == 2:
        if raw_refs:
            p0 = resolve_project_asset(paths, raw_refs[0])
            items.append({"label": _label_ref_slot(1, str(raw_refs[0]), is_char_card), "path": str(p0) if p0 else None, "accent": False})
        elif job.get("source_frame"):
            p0 = resolve_project_asset(paths, str(job["source_frame"]))
            items.append({"label": "REF · 原片源帧", "path": str(p0) if p0 else None, "accent": False})
        second_raw = job.get("scene_ref") or (raw_refs[1] if len(raw_refs) > 1 else None)
        if second_raw:
            p1 = resolve_project_asset(paths, str(second_raw))
            items.append({"label": _label_ref_slot(2, str(second_raw), is_char_card), "path": str(p1) if p1 else None, "accent": False})
        if len(raw_refs) > 2:
            third_raw = str(raw_refs[2])
            if third_raw != str(second_raw or ""):
                p2 = resolve_project_asset(paths, third_raw)
                items.append({"label": _label_ref_slot(3, third_raw, is_char_card), "path": str(p2) if p2 else None, "accent": False})
        init_png = batch_dir / unit_id / "初始.png"
        if not init_png.is_file():
            init_png = batch_dir / unit_id / ".flow_raw_初始.png"
        items.append({
            "label": "INITIAL · Round 1 初选图 (对比基准)",
            "path": str(init_png) if init_png.is_file() else None,
            "accent": True,
        })
        return items[:4]

    for idx, r in enumerate(raw_refs[:3], start=1):
        resolved = resolve_project_asset(paths, str(r))
        items.append({
            "label": _label_ref_slot(idx, str(r), is_char_card),
            "path": str(resolved) if resolved else None,
            "accent": False,
        })
    scene_ref = job.get("scene_ref")
    if scene_ref and len(items) < 3 and all(str(scene_ref) != str(r) for r in raw_refs):
        resolved_sc = resolve_project_asset(paths, str(scene_ref))
        items.append({
            "label": "STAGE A · 场景母图 (辅助对照)",
            "path": str(resolved_sc) if resolved_sc else None,
            "accent": False,
        })
    return items[:3]


def _select_round2_unit_ids(paths: EpisodePaths, batch_dir: Path, batch_id: str, all_jobs: list[dict[str, Any]]) -> list[str]:
    selected: list[str] = []
    # 1) Prefer batch_dir/remedy_jobs.json
    rem_doc = read_json(batch_dir / "remedy_jobs.json")
    rem_list = rem_doc.get("jobs", rem_doc) if isinstance(rem_doc, dict) else rem_doc
    if isinstance(rem_list, list) and rem_list:
        for item in rem_list:
            if isinstance(item, dict):
                uid = str(item.get("unit_id") or item.get("unit") or "").strip()
                if uid and uid not in selected:
                    selected.append(uid)
    # 2) Fallback: check 批次审核结论.json for status == 需补救 / 补救
    if not selected:
        audit_doc = read_json(batch_dir / "批次审核结论.json", {})
        if isinstance(audit_doc, dict) and isinstance(audit_doc.get("units"), dict):
            for uid, info in audit_doc["units"].items():
                if isinstance(info, dict) and str(info.get("status") or "") in ("需补救", "补救", "REMEDY"):
                    selected.append(str(uid))
    # 3) Fallback: check p2_qc_state.json
    if not selected:
        st_doc = read_json(paths.handoff_dir / "p2_qc" / batch_id / "p2_qc_state.json", {})
        if isinstance(st_doc, dict) and isinstance(st_doc.get("remedy_units"), list):
            selected = [str(u) for u in st_doc["remedy_units"]]
    if not selected:
        raise ValueError(f"Round 2 未找到待复审的补救单元（请先完成 Round 1 apply-p2-qc 与 remedy-prep）: {batch_dir}")
    order = {str(j.get("unit_id") or j.get("unit")): idx for idx, j in enumerate(all_jobs)}
    return sorted(selected, key=lambda u: order.get(u, 9999))


def _find_existing_page_review(round_dir: Path, batch_qc_dir: Path, round_num: int, page_idx: int) -> Path | None:
    names = [
        round_dir / f"page_{page_idx:02d}_review.json",
        round_dir / f"page_{page_idx:02d}_qc.json",
        batch_qc_dir / f"r{round_num}_page_{page_idx:02d}_review.json",
    ]
    if round_num == 1:
        names.extend([
            batch_qc_dir / f"page_{page_idx:02d}_review.json",
            batch_qc_dir / f"page_{page_idx:02d}_qc.json",
        ])
    for cand in names:
        if cand.is_file():
            doc = read_json(cand)
            if isinstance(doc, dict) and isinstance(doc.get("units"), list) and doc["units"]:
                return cand
    return None


def _collect_prev_reason_hints(batch_dir: Path, round_dir: Path, batch_qc_dir: Path, round_num: int) -> list[str]:
    hints: list[str] = []
    seen: set[str] = set()

    def _add(text: str) -> None:
        t = text.strip()
        if len(t) >= 8 and t not in seen:
            seen.add(t)
            hints.append(t)

    if round_num == 2:
        audit_doc = read_json(batch_dir / "批次审核结论.json", {})
        if isinstance(audit_doc, dict) and isinstance(audit_doc.get("units"), dict):
            for info in audit_doc["units"].values():
                if isinstance(info, dict) and str(info.get("status") or "") == "通过":
                    _add(str(info.get("reason") or ""))

    for pattern_dir in (round_dir, batch_qc_dir):
        if not pattern_dir.is_dir():
            continue
        for fp in sorted(pattern_dir.glob("*page_*_review.json")) + sorted(pattern_dir.glob("*page_*_qc.json")):
            doc = read_json(fp)
            if isinstance(doc, dict) and isinstance(doc.get("units"), list):
                for u in doc["units"]:
                    if isinstance(u, dict):
                        _add(str(u.get("reason") or ""))
    return hints[:30]


def pack_p2_qc(
    paths: EpisodePaths,
    *,
    batch: str,
    per_page: int = 6,
    round_num: int = 1,
    flow_work_dir: Path | None = None,
    inline_rules: bool = False,
    force: bool = False,
    group_by: str = "segment",
) -> dict[str, Any]:
    if round_num not in (1, 2):
        raise ValueError("--round 仅支持 1 或 2")
    if group_by not in ("segment", "scene", "fixed"):
        raise ValueError("--group-by 仅支持 segment、scene 或 fixed")
    if per_page < 1 or per_page > 9:
        raise ValueError(f"--per-page 必须为 1..9（默认 6），确保总附件数 <= 10，当前收到: {per_page}")

    batch_dir = paths.batches_dir / batch
    batch_id, all_jobs = load_batch_jobs(batch_dir)
    job_by_uid = {str(j.get("unit_id") or j.get("unit")): j for j in all_jobs}

    if round_num == 2:
        target_uids = _select_round2_unit_ids(paths, batch_dir, batch_id, all_jobs)
        remedy_overrides: dict[str, dict[str, Any]] = {}
        for rem_jobs_fp in (
            batch_dir / "remedy_flow_jobs.json",
            paths.handoff_dir / "p2_qc" / batch_id / "remedy_flow_jobs.json",
        ):
            rem_doc = read_json(rem_jobs_fp)
            rem_list = rem_doc.get("jobs", rem_doc) if isinstance(rem_doc, dict) else rem_doc
            if isinstance(rem_list, list) and rem_list:
                for item in rem_list:
                    if isinstance(item, dict):
                        ruid = str(item.get("unit_id") or item.get("unit") or "").strip()
                        if ruid:
                            remedy_overrides[ruid] = item
                break
        target_jobs = []
        for u in target_uids:
            if u not in job_by_uid:
                continue
            merged_job = dict(job_by_uid[u])
            ov = remedy_overrides.get(u)
            if ov:
                for key in ("image_prompt", "remedy_reason", "processing", "prompt_modified"):
                    if ov.get(key) not in (None, ""):
                        merged_job[key] = ov[key]
            target_jobs.append(merged_job)
    else:
        target_jobs = all_jobs

    fdir = detect_flow_work_dir(batch_dir, round_num=round_num, override=flow_work_dir)
    state_map = load_flow_state_map(fdir)

    batch_qc_dir = paths.handoff_dir / "p2_qc" / batch_id
    round_dir = batch_qc_dir / f"round{round_num}"
    round_dir.mkdir(parents=True, exist_ok=True)

    def group_key(job, index):
        uid = str(job.get("unit_id") or job.get("unit") or f"unit_{index}")
        match = re.match(r"(segment_[^_]+)", uid)
        segment = str(job.get("segment_key") or (match.group(1) if match else uid))
        if group_by == "fixed":
            return f"fixed:{index}"
        if group_by == "scene":
            scene = job.get("continuity_group") or job.get("micro_scene_id") or job.get("scene") or job.get("canonical_scene")
            return f"scene:{scene or segment}|segment:{segment}"
        return f"segment:{segment}"

    grouped = []
    seen_groups = {}
    for index, job in enumerate(target_jobs):
        key = group_key(job, index)
        if key not in seen_groups:
            seen_groups[key] = len(grouped)
            grouped.append([])
        grouped[seen_groups[key]].append(job)
    page_chunks, current = [], []
    if group_by == "scene":
        scene_groups: list[list[list[dict[str, Any]]]] = []
        for group in grouped:
            first = group[0]
            scene_key = str(first.get("continuity_group") or first.get("micro_scene_id")
                            or first.get("scene") or first.get("canonical_scene") or "")
            if not scene_groups:
                scene_groups.append([group])
                continue
            previous = scene_groups[-1][0][0]
            previous_key = str(previous.get("continuity_group") or previous.get("micro_scene_id")
                               or previous.get("scene") or previous.get("canonical_scene") or "")
            if scene_key == previous_key:
                scene_groups[-1].append(group)
            else:
                scene_groups.append([group])
        for scene_segments in scene_groups:
            scene_size = sum(len(group) for group in scene_segments)
            if scene_size <= per_page:
                if current and len(current) + scene_size > per_page:
                    page_chunks.append(current)
                    current = []
                for group in scene_segments:
                    current.extend(group)
                continue
            if current:
                page_chunks.append(current)
                current = []
            for group in scene_segments:
                if len(group) > per_page:
                    raise ValueError(f"连续分段组超过每页容量 {per_page}")
                if current and len(current) + len(group) > per_page:
                    page_chunks.append(current)
                    current = []
                current.extend(group)
    else:
        for group in grouped:
            if len(group) > per_page:
                raise ValueError(f"连续分组 {group_key(group[0], 0)} 超过每页容量 {per_page}")
            if current and len(current) + len(group) > per_page:
                page_chunks.append(current)
                current = []
            current.extend(group)
    if current:
        page_chunks.append(current)
    total_pages = len(page_chunks)
    prev_hints = _collect_prev_reason_hints(batch_dir, round_dir, batch_qc_dir, round_num)
    inline_rule_text = _SKILL_REF_04.read_text(encoding="utf-8") if inline_rules and _SKILL_REF_04.is_file() else ""

    pages_summary: list[dict[str, Any]] = []
    skipped_pages: list[int] = []

    for p_idx in range(1, total_pages + 1):
        existing_rev = _find_existing_page_review(round_dir, batch_qc_dir, round_num, p_idx)
        if existing_rev and not force:
            skipped_pages.append(p_idx)
            page_input_fp = round_dir / f"page_{p_idx:02d}" / f"page_{p_idx:02d}_input.json"
            entry: dict[str, Any] = {
                "page_index": p_idx,
                "status": "SKIPPED_REVIEWED",
                "existing_review": str(existing_rev),
            }
            if page_input_fp.is_file():
                entry["input_json"] = str(page_input_fp)
            pages_summary.append(entry)
            continue

        chunk = page_chunks[p_idx - 1]
        page_dir = round_dir / f"page_{p_idx:02d}"
        page_dir.mkdir(parents=True, exist_ok=True)

        board_files: list[str] = []
        unit_payloads: list[dict[str, Any]] = []

        for u_pos, job in enumerate(chunk, start=1):
            uid = str(job.get("unit_id") or job.get("unit"))
            flow_jid, st_entry = find_flow_job_entry(state_map, uid, round_num)
            cands, pick_grid = extract_candidates(st_entry, batch_dir, uid, round_num)
            term_err, term_code = detect_terminal_flow_error(st_entry, cands, pick_grid)
            is_char_card = str(job.get("type") or job.get("asset_type") or "") == "character" or any(
                tok in uid for tok in ("_肖像", "_主体")
            )
            ref_items = _build_ref_items(paths, batch_dir, job, uid, round_num)

            board_out = page_dir / f"{u_pos:02d}_{_safe_filename(uid)}.png"
            board_meta = render_p2_qc_board(
                unit_id=uid,
                batch_id=batch_id,
                round_num=round_num,
                page_index=p_idx,
                total_pages=total_pages,
                ref_items=ref_items,
                candidate_items=cands,
                out_path=board_out,
                pick_grid_path=pick_grid,
                exact_person_count=job.get("exact_person_count"),
                white_bg_check=is_char_card,
                terminal_error=term_err,
            )
            board_files.append(board_meta["file"])
            segment_match = re.match(r"(segment_[^_]+)", uid)
            segment_key = str(job.get("segment_key") or (segment_match.group(1) if segment_match else uid))
            continuity_group = str(job.get("continuity_group") or job.get("micro_scene_id") or job.get("scene") or job.get("canonical_scene") or segment_key)
            unit_payloads.append({
                "unit_id": uid,
                "segment_key": segment_key,
                "continuity_group": continuity_group,
                "ref_items": [
                    {
                        "label": str(r.get("label") or ""),
                        "path": str(r["path"]),
                        "accent": bool(r.get("accent")),
                    }
                    for r in ref_items
                    if r.get("path")
                ],
                "candidate_paths": [str(c["path"]) for c in cands],
                "flow_job_id": flow_jid,
                "board_filename": board_meta["filename"],
                "candidate_indices": [c["index"] for c in cands] or ([1, 2, 3, 4] if board_meta["used_pick_grid_fallback"] else []),
                "exact_person_count": job.get("exact_person_count"),
                "visible_characters": job.get("visible_characters") or [],
                "shot_scale": job.get("shot_scale"),
                "scene": job.get("scene") or job.get("canonical_scene"),
                "white_bg_check": is_char_card,
                "terminal_flow_error": term_err,
                "terminal_exit_code": term_code,
                "current_image_prompt": job.get("image_prompt") or job.get("_manifest_prompt") or "",
            })

        input_doc = {
            "schema_version": "4.9",
            "episode": paths.episode,
            "batch_id": batch_id,
            "round": round_num,
            "group_by": group_by,
            "page_index": p_idx,
            "total_pages": total_pages,
            "expected_save_path": str(round_dir / f"page_{p_idx:02d}_review.json"),
            "prev_page_reason_hints": prev_hints,
            "units": unit_payloads,
        }
        input_fp = write_json_atomic(page_dir / f"page_{p_idx:02d}_input.json", input_doc)

        if inline_rules and inline_rule_text:
            prompt_content = "\n".join([
                inline_rule_text.strip(),
                "",
                "---",
                f"## 当前待审页：`{batch_id}` · Round {round_num} · Page {p_idx}/{total_pages}",
                f"- 随本文件拖入同目录的 `{len(board_files)}` 张对比图板 PNG（总附件 `{len(board_files) + 1}/10`）。",
                f"- 请严格按顶部 `UNIT_ID` 横幅与 `1..4` 角标输出单个 JSON 代码块，并保存至：`{round_dir / f'page_{p_idx:02d}_review.json'}`。",
                "",
                "```json",
                input_fp.read_text(encoding="utf-8").strip(),
                "```",
                "",
            ])
            prompt_fp = write_text_atomic(page_dir / f"page_{p_idx:02d}_prompt_inline.md", prompt_content)
            attachment_files = board_files + [str(prompt_fp)]
        else:
            trigger_content = "\n".join([
                f"请按 `video-recreation-qc` Skill 执行 **P2 Flow 4x 选优与 `p2_qc_page` 双检**（`{batch_id}` · Round {round_num} · Page {p_idx}/{total_pages}）。",
                "",
                f"- 附件清单（严格 `{len(board_files) + 1}/10` ≤ 10）：`{len(board_files)}` 张单单元 Pillow 对比图板 PNG + `page_{p_idx:02d}_input.json`。",
                "- 严守图板顶部 `UNIT_ID` 横幅与 `1..4` 候选角标；每条中文 `reason` ≥ 12 字且必须含具体人物/服饰/动作/景别特征词，严禁与 `prev_page_reason_hints` 或同批他镜撞词。",
                f"- 输出单个严格 JSON 代码块，保存为：`{round_dir / f'page_{p_idx:02d}_review.json'}`。",
                "",
            ])
            prompt_fp = write_text_atomic(page_dir / f"page_{p_idx:02d}_prompt_trigger.md", trigger_content)
            attachment_files = board_files + [str(input_fp)]

        pages_summary.append({
            "page_index": p_idx,
            "status": "PACKED",
            "unit_count": len(chunk),
            "unit_ids": [u["unit_id"] for u in unit_payloads],
            "boards": board_files,
            "input_json": str(input_fp),
            "prompt_file": str(prompt_fp),
            "expected_review_json": str(round_dir / f"page_{p_idx:02d}_review.json"),
            "attachment_count": len(attachment_files),
            "attachments": attachment_files,
        })

    pack_manifest = {
        "schema_version": "4.9",
        "packed_at": utc_now_iso(),
        "episode": paths.episode,
        "batch_id": batch_id,
        "round": round_num,
        "per_page": per_page,
        "group_by": group_by,
        "inline_rules": inline_rules,
        "flow_work_dir": str(fdir),
        "total_units": len(target_jobs),
        "total_pages": total_pages,
        "skipped_pages": skipped_pages,
        "pages": pages_summary,
    }
    manifest_fp = write_json_atomic(round_dir / "pack_manifest.json", pack_manifest)
    pack_manifest["manifest_file"] = str(manifest_fp)
    return pack_manifest
