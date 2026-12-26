"""P2 QC operations: unified single-pass dual-export (apply-p2-qc), two-stage fallback extraction, and CLI wiring."""

from __future__ import annotations

import argparse
import hashlib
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
from ext_collab.p2_pack import (
    detect_flow_work_dir,
    detect_terminal_flow_error,
    extract_candidates,
    find_flow_job_entry,
    load_batch_jobs,
    load_flow_state_map,
    pack_p2_qc,
    _safe_filename,
)
from ext_collab.p2_validate import (
    REMEDY_CATEGORY_TO_PROCESSING,
    detect_batch_author_meta,
    extract_job_sha256,
    validate_reasons_cross_page,
    validate_remedy_fields,
)

_WS_ROOT = Path(__file__).resolve().parents[2]
_FLOW_RUNNER_SCRIPT = (_WS_ROOT / ".agents/skills/video-recreation/scripts/flow_image_runner.py").as_posix()
_BATCH_OPS_SCRIPT = (_WS_ROOT / ".agents/skills/video-recreation/scripts/batch_ops.py").as_posix()
_EXT_BRIDGE_SCRIPT = (_WS_ROOT / "tools/ext_collab/ext_bridge.py").as_posix()

_SKIP_JSON_NAMES = {
    "pack_manifest.json",
    "p2_qc_state.json",
    "fallback_jobs.json",
    "qc_result.json",
    "批次审核结论.json",
}
_SKIP_JSON_SUFFIXES = (
    "_input.json",
    "_qc_result.json",
    "_batch_audit.json",
)


def _select_round2_expected_uids(
    paths: EpisodePaths,
    batch_dir: Path,
    batch_id: str,
    all_jobs: list[dict[str, Any]],
) -> list[str]:
    selected: list[str] = []
    rem_doc = read_json(batch_dir / "remedy_jobs.json")
    rem_list = rem_doc.get("jobs", rem_doc) if isinstance(rem_doc, dict) else rem_doc
    if isinstance(rem_list, list) and rem_list:
        for item in rem_list:
            if isinstance(item, dict):
                uid = str(item.get("unit_id") or item.get("unit") or "").strip()
                if uid and uid not in selected:
                    selected.append(uid)

    if not selected:
        for audit_fp in (
            batch_dir / "批次审核结论.json",
            paths.handoff_dir / "p2_qc" / batch_id / "round1_batch_audit.json",
        ):
            audit_doc = read_json(audit_fp, {})
            if isinstance(audit_doc, dict) and isinstance(audit_doc.get("units"), dict):
                for uid, info in audit_doc["units"].items():
                    if isinstance(info, dict) and str(info.get("status") or "") in ("需补救", "补救", "REMEDY"):
                        if str(uid) not in selected:
                            selected.append(str(uid))
                if selected:
                    break

    if not selected:
        st_doc = read_json(paths.handoff_dir / "p2_qc" / batch_id / "p2_qc_state.json", {})
        if isinstance(st_doc, dict) and isinstance(st_doc.get("remedy_units"), list):
            selected = [str(u) for u in st_doc["remedy_units"] if str(u).strip()]

    order = {str(j.get("unit_id") or j.get("unit")): idx for idx, j in enumerate(all_jobs)}
    return sorted(selected, key=lambda u: order.get(u, 9999))


def _discover_review_files(
    batch_qc_dir: Path,
    round_num: int,
    reviews_dir: Path | None,
) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(fp: Path) -> None:
        rp = fp.resolve()
        if not fp.is_file() or rp in seen:
            return
        name = fp.name
        if name in _SKIP_JSON_NAMES or name.endswith(_SKIP_JSON_SUFFIXES):
            return
        seen.add(rp)
        found.append(fp)

    if reviews_dir is not None:
        if reviews_dir.is_file():
            _add(reviews_dir)
        elif reviews_dir.is_dir():
            for fp in sorted(reviews_dir.glob("*.json")):
                _add(fp)
        return found

    round_dir = batch_qc_dir / f"round{round_num}"
    if round_dir.is_dir():
        for pattern in ("page_*_review.json", "page_*_qc.json"):
            for fp in sorted(round_dir.glob(pattern)):
                _add(fp)
    if batch_qc_dir.is_dir():
        for pattern in (f"r{round_num}_page_*_review.json", f"r{round_num}_page_*_qc.json"):
            for fp in sorted(batch_qc_dir.glob(pattern)):
                _add(fp)
        if round_num == 1:
            for pattern in ("page_*_review.json", "page_*_qc.json"):
                for fp in sorted(batch_qc_dir.glob(pattern)):
                    _add(fp)
    return found


def _load_existing_audit_doc(
    paths: EpisodePaths,
    batch_dir: Path,
    batch_id: str,
    *,
    handoff_only: bool = False,
) -> dict[str, Any]:
    candidates = (
        (
            paths.handoff_dir / "p2_qc" / batch_id / "round2_batch_audit.json",
            paths.handoff_dir / "p2_qc" / batch_id / "round1_batch_audit.json",
            batch_dir / "批次审核结论.json",
        )
        if handoff_only
        else (
            batch_dir / "批次审核结论.json",
            paths.handoff_dir / "p2_qc" / batch_id / "round2_batch_audit.json",
            paths.handoff_dir / "p2_qc" / batch_id / "round1_batch_audit.json",
        )
    )
    for cand in candidates:
        doc = read_json(cand)
        if isinstance(doc, dict) and isinstance(doc.get("units"), dict):
            return doc
    return {}


def _parse_pick_index(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool) or str(raw).strip() == "":
        return None
    if type(raw) is int:
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        try:
            return int(raw)
        except ValueError:
            pass
    return None


def _build_next_commands(
    paths: EpisodePaths,
    batch_dir: Path,
    batch_id: str,
    round_num: int,
    flow_work_dir: Path,
    qc_result_path: Path,
    audit_path: Path,
    qc_items_count: int,
    remedy_units: list[str],
    terminal_units: list[str],
    fallback_units: list[str],
) -> list[str]:
    cmds: list[str] = []
    if qc_items_count > 0:
        cmds.append(
            f'python "{_FLOW_RUNNER_SCRIPT}" qc-prep --work-dir "{flow_work_dir}" --apply-qc-result "{qc_result_path}"'
        )
    if round_num == 1:
        if remedy_units:
            remedy_flow_dir = batch_dir / "_flow_work_remedy"
            remedy_flow_jobs_fp = batch_dir / "remedy_flow_jobs.json"
            cmds.append(
                f'python "{_BATCH_OPS_SCRIPT}" remedy-prep --batch-dir "{batch_dir}" --review-json "{audit_path}"'
            )
            cmds.append(
                f'python "{_FLOW_RUNNER_SCRIPT}" plan --adapter video-recreation-p2 --jobs-file "{remedy_flow_jobs_fp}" --work-dir "{remedy_flow_dir}" --count 4'
            )
            cmds.append(
                f'python "{_FLOW_RUNNER_SCRIPT}" run --work-dir "{remedy_flow_dir}"'
            )
            cmds.append(
                f'python "{_EXT_BRIDGE_SCRIPT}" pack-p2-qc --episode-dir "{paths.work_dir}" --batch "{batch_id}" --round 2'
            )
        if terminal_units:
            cmds.append(
                f'python "{_EXT_BRIDGE_SCRIPT}" extract-fallback --episode-dir "{paths.work_dir}" --batch "{batch_id}"'
            )
        if not remedy_units and not terminal_units:
            cmds.append(f'python "{_BATCH_OPS_SCRIPT}" contact --batch-dir "{batch_dir}"')
            cmds.append(
                f'python "{_BATCH_OPS_SCRIPT}" finalize --batch-dir "{batch_dir}" --review-json "{audit_path}"'
            )
    else:
        if fallback_units or terminal_units:
            cmds.append(
                f'python "{_EXT_BRIDGE_SCRIPT}" extract-fallback --episode-dir "{paths.work_dir}" --batch "{batch_id}"'
            )
        else:
            cmds.append(f'python "{_BATCH_OPS_SCRIPT}" contact --batch-dir "{batch_dir}"')
            cmds.append(
                f'python "{_BATCH_OPS_SCRIPT}" finalize --batch-dir "{batch_dir}" --review-json "{audit_path}"'
            )
    return cmds


def apply_p2_qc(
    paths: EpisodePaths,
    *,
    batch: str,
    round_num: int = 1,
    reviews_dir: Path | None = None,
    flow_work_dir: Path | None = None,
    qc_result_out: Path | None = None,
    audit_out: Path | None = None,
    author_agent: str | None = None,
    author_run_id: str | None = None,
    inspector_agent: str = "gemini-desktop",
    inspector_run_id: str | None = None,
    handoff_only: bool = False,
    no_merge_existing: bool = False,
) -> dict[str, Any]:
    if round_num not in (1, 2):
        raise ValueError("--round 仅支持 1 或 2")

    batch_dir = paths.batches_dir / batch
    batch_id, all_jobs = load_batch_jobs(batch_dir)
    job_by_uid = {str(j.get("unit_id") or j.get("unit")): j for j in all_jobs}
    all_uids = [str(j.get("unit_id") or j.get("unit")) for j in all_jobs]

    if round_num == 2:
        expected_uids = _select_round2_expected_uids(paths, batch_dir, batch_id, all_jobs)
    else:
        expected_uids = list(all_uids)

    errors: list[str] = []
    if not expected_uids:
        errors.append(f"NO_EXPECTED_UNITS: Round {round_num} 未找到待审核单元（批次 {batch_id}）")
        return {"passed": False, "batch_id": batch_id, "round": round_num, "errors": errors}

    det_author_agent, det_author_run_id = detect_batch_author_meta(all_jobs)
    eff_author_agent = (author_agent or det_author_agent or "aistudio-gemini").strip()
    eff_author_run_id = (author_run_id or det_author_run_id or make_run_id(f"author_{batch_id}")).strip()
    eff_inspector_agent = (inspector_agent or "gemini-desktop").strip()
    eff_inspector_run_id = (inspector_run_id or make_run_id(f"qc_r{round_num}_{batch_id}")).strip()

    if eff_author_agent.lower() == eff_inspector_agent.lower():
        errors.append(
            f"SAME_AUTHOR_INSPECTOR_AGENT: 审核者 ({eff_inspector_agent}) 与执笔/出图者 ({eff_author_agent}) 不得相同，严禁自审"
        )
    if eff_author_run_id == eff_inspector_run_id:
        errors.append(
            f"SAME_AUTHOR_INSPECTOR_RUN_ID: author_run_id 与 inspector_run_id 相同 ({eff_author_run_id})，必须分会话独立审计"
        )

    batch_qc_dir = paths.handoff_dir / "p2_qc" / batch_id
    batch_qc_dir.mkdir(parents=True, exist_ok=True)
    review_files = _discover_review_files(batch_qc_dir, round_num, reviews_dir)
    if not review_files:
        errors.append(
            f"NO_REVIEW_FILES_FOUND: 未在 {reviews_dir or (batch_qc_dir / f'round{round_num}')} 找到 Round {round_num} 审核 JSON"
        )
        return {"passed": False, "batch_id": batch_id, "round": round_num, "errors": errors}

    expected_set = set(expected_uids)
    reviewed_by_uid: dict[str, dict[str, Any]] = {}
    source_file_by_uid: dict[str, str] = {}

    for fp in review_files:
        doc = read_json(fp)
        if not isinstance(doc, dict) or not isinstance(doc.get("units"), list):
            errors.append(f"INVALID_REVIEW_JSON[{fp.name}]: 必须为含 units 列表的 JSON 对象")
            continue
        doc_batch = str(doc.get("batch_id") or "").strip()
        if doc_batch and doc_batch != batch_id:
            errors.append(f"REVIEW_BATCH_MISMATCH[{fp.name}]: 文件 batch_id={doc_batch!r} 与当前批次 {batch_id!r} 不一致")
        if doc.get("round") is not None:
            try:
                doc_round = int(doc["round"])
            except (TypeError, ValueError):
                errors.append(f"INVALID_REVIEW_ROUND[{fp.name}]: round 字段非法 ({doc.get('round')!r})")
                doc_round = round_num
            if doc_round != round_num:
                errors.append(f"REVIEW_ROUND_MISMATCH[{fp.name}]: 文件 round={doc_round} 与当前 --round {round_num} 不一致")
        for idx, item in enumerate(doc["units"]):
            if not isinstance(item, dict):
                errors.append(f"INVALID_UNIT_ENTRY[{fp.name}#{idx}]: 单元条目必须为 JSON 对象")
                continue
            uid = str(item.get("unit_id") or item.get("unit") or "").strip()
            if not uid:
                errors.append(f"MISSING_UNIT_ID[{fp.name}#{idx}]: 缺少 unit_id")
                continue
            if uid in reviewed_by_uid:
                errors.append(f"DUPLICATE_UNIT_IN_REVIEWS[{uid}]: 在 {source_file_by_uid[uid]} 与 {fp.name} 中重复出现")
                continue
            if uid not in expected_set:
                errors.append(f"UNKNOWN_OR_UNEXPECTED_UNIT[{uid}@{fp.name}]: 不在当前 Round {round_num} 待审单元清单中")
                continue
            reviewed_by_uid[uid] = item
            source_file_by_uid[uid] = fp.name

    missing_uids = [u for u in expected_uids if u not in reviewed_by_uid]
    if missing_uids:
        errors.append(f"MISSING_REVIEW_UNITS: 缺少 {len(missing_uids)} 个单元审核结果: {missing_uids}")

    fdir = detect_flow_work_dir(batch_dir, round_num=round_num, override=flow_work_dir)
    state_map = load_flow_state_map(fdir)
    existing_audit = (
        _load_existing_audit_doc(paths, batch_dir, batch_id, handoff_only=handoff_only)
        if (round_num == 2 and not no_merge_existing)
        else {}
    )
    existing_units = existing_audit.get("units", {}) if isinstance(existing_audit.get("units"), dict) else {}
    prev_state = read_json(batch_qc_dir / "p2_qc_state.json", {})
    if not isinstance(prev_state, dict):
        prev_state = {}

    qc_items: dict[str, dict[str, Any]] = {}
    new_audit_units: dict[str, dict[str, Any]] = {}
    unit_details: dict[str, dict[str, Any]] = {} if round_num == 1 else dict(prev_state.get("unit_details") or {})
    remedy_uids_this_round: list[str] = []
    terminal_uids_this_round: list[str] = []
    fallback_uids_this_round: list[str] = []

    for uid in expected_uids:
        item = reviewed_by_uid.get(uid)
        if item is None:
            continue
        job = job_by_uid[uid]
        p_sha, r_sha = extract_job_sha256(job)
        flow_jid, st_entry = find_flow_job_entry(state_map, uid, round_num)
        cands, pick_grid = extract_candidates(st_entry, batch_dir, uid, round_num)
        term_err, term_code = detect_terminal_flow_error(st_entry, cands, pick_grid)
        avail_indices = {int(c["index"]) for c in cands}

        verdict = str(item.get("verdict") or "").strip().upper()
        pick_idx = _parse_pick_index(item.get("pick_index"))
        default_src = "INITIAL" if round_num == 1 else "REMEDY"
        chosen_source = str(item.get("chosen_source") or default_src).strip().upper()
        reason = str(item.get("reason") or "").strip()
        rem_cat = str(item.get("remedy_category") or "").strip()
        rem_prompt = str(item.get("remedy_prompt") or "").strip()
        raw_tags = item.get("defect_tags")
        defect_tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []

        if round_num == 1:
            if verdict not in ("PASS", "REMEDY", "FALLBACK_REQUIRED"):
                errors.append(f"INVALID_VERDICT[{uid}]: Round 1 verdict 须为 PASS/REMEDY/FALLBACK_REQUIRED，当前为 {verdict!r}")
                continue
            if verdict == "FALLBACK_REQUIRED":
                if term_err is None:
                    errors.append(
                        f"ROUND1_PREMATURE_FALLBACK_FORBIDDEN[{uid}]: Round 1 严禁对非终态阻断单元直接标 FALLBACK_REQUIRED（仅限 Flow exit 47/43/49 且 0 有效图单元；请先标 REMEDY 走 Flow 补救）"
                    )
                    continue
                if rem_prompt:
                    errors.extend(validate_remedy_fields(uid, rem_cat or "prompt_fix", rem_prompt))
                terminal_uids_this_round.append(uid)
                entry: dict[str, Any] = {
                    "status": "需救急",
                    "chosen": "初始",
                    "reason": reason,
                    "fallback_required": True,
                    "fallback_stage": "round1_terminal",
                    "terminal_flow_error": term_err,
                    "defect_tags": defect_tags,
                    "prompt_sha256": p_sha,
                    "refs_sha256": r_sha,
                }
                if term_code is not None:
                    entry["terminal_exit_code"] = term_code
                if rem_prompt:
                    entry["remedy_prompt"] = rem_prompt
                new_audit_units[uid] = entry
                unit_details[uid] = {
                    "round": 1,
                    "verdict": verdict,
                    "flow_job_id": flow_jid,
                    "terminal_flow_error": term_err,
                    "terminal_exit_code": term_code,
                    "remedy_prompt": rem_prompt,
                    "reason": reason,
                }
                continue

            if term_err is not None:
                errors.append(
                    f"TERMINAL_UNIT_MUST_FALLBACK[{uid}]: 该单元命中 Flow 终态阻断且 0 候选图 ({term_err})，必须标 FALLBACK_REQUIRED"
                )
                continue
            if pick_idx is None or pick_idx < 1 or pick_idx > 4:
                errors.append(f"INVALID_PICK_INDEX[{uid}]: verdict={verdict} 必须提供 1..4 的整数 pick_index，当前为 {item.get('pick_index')!r}")
                continue
            if pick_idx not in avail_indices:
                errors.append(f"PICK_INDEX_OUT_OF_RANGE[{uid}]: pick_index={pick_idx} 不在可用候选图下标 {sorted(avail_indices)} 中")
                continue

            if verdict == "REMEDY":
                errors.extend(validate_remedy_fields(uid, rem_cat, rem_prompt))
                remedy_uids_this_round.append(uid)
                qc_items[flow_jid] = {
                    "qc_status": "REMEDY",
                    "pick_index": pick_idx,
                    "reason": reason,
                    "remedy_prompt": rem_prompt,
                }
                entry = {
                    "status": "需补救",
                    "chosen": "初始",
                    "reason": reason,
                    "pick_index": pick_idx,
                    "processing": REMEDY_CATEGORY_TO_PROCESSING.get(rem_cat, "修改提示词整张重绘"),
                    "remedy_category": rem_cat,
                    "defect_tags": defect_tags,
                    "prompt_sha256": p_sha,
                    "refs_sha256": r_sha,
                }
                if rem_prompt:
                    entry["full_prompt"] = rem_prompt
                elif rem_cat == "noise_redraw":
                    entry["same_prompt_remedy"] = True
                new_audit_units[uid] = entry
            else:
                qc_items[flow_jid] = {
                    "qc_status": "PASS",
                    "pick_index": pick_idx,
                    "reason": reason,
                    "remedy_prompt": "",
                }
                new_audit_units[uid] = {
                    "status": "通过",
                    "chosen": "初始",
                    "chosen_source": "INITIAL",
                    "reason": reason,
                    "pick_index": pick_idx,
                    "defect_tags": defect_tags,
                    "prompt_sha256": p_sha,
                    "refs_sha256": r_sha,
                }
            unit_details[uid] = {
                "round": 1,
                "verdict": verdict,
                "pick_index": pick_idx,
                "flow_job_id": flow_jid,
                "remedy_category": rem_cat,
                "remedy_prompt": rem_prompt,
                "reason": reason,
            }
        else:
            if verdict == "REMEDY":
                errors.append(
                    f"ROUND2_INFINITE_REMEDY_FORBIDDEN[{uid}]: 单单元最多补救 1 次，Round 2 严禁再标 REMEDY（请判 PASS 或 FALLBACK_REQUIRED）"
                )
                continue
            if verdict not in ("PASS", "FALLBACK_REQUIRED"):
                errors.append(f"INVALID_VERDICT[{uid}]: Round 2 verdict 须为 PASS 或 FALLBACK_REQUIRED，当前为 {verdict!r}")
                continue
            if verdict == "FALLBACK_REQUIRED":
                if rem_prompt:
                    errors.extend(validate_remedy_fields(uid, rem_cat or "prompt_fix", rem_prompt))
                fallback_uids_this_round.append(uid)
                prev_rem_prompt = str((unit_details.get(uid) or {}).get("remedy_prompt") or "").strip()
                if not prev_rem_prompt:
                    r1_audit = read_json(batch_qc_dir / "round1_batch_audit.json", {})
                    if isinstance(r1_audit, dict) and isinstance(r1_audit.get("units"), dict):
                        r1_u = r1_audit["units"].get(uid)
                        if isinstance(r1_u, dict):
                            prev_rem_prompt = str(r1_u.get("full_prompt") or r1_u.get("remedy_prompt") or "").strip()
                if not prev_rem_prompt:
                    rem_txt_fp = batch_dir / uid / "补救" / "完整提示词.txt"
                    if rem_txt_fp.is_file():
                        prev_rem_prompt = rem_txt_fp.read_text(encoding="utf-8").strip()
                eff_rem_prompt = rem_prompt or prev_rem_prompt
                entry = {
                    "status": "需救急",
                    "chosen": "初始",
                    "reason": reason,
                    "fallback_required": True,
                    "fallback_stage": "round2_post_remedy",
                    "defect_tags": defect_tags,
                    "prompt_sha256": p_sha,
                    "refs_sha256": r_sha,
                }
                if eff_rem_prompt:
                    entry["remedy_prompt"] = eff_rem_prompt
                if term_err:
                    entry["terminal_flow_error"] = term_err
                if term_code is not None:
                    entry["terminal_exit_code"] = term_code
                new_audit_units[uid] = entry
                unit_details[uid] = {
                    "round": 2,
                    "verdict": verdict,
                    "flow_job_id": flow_jid,
                    "terminal_flow_error": term_err,
                    "terminal_exit_code": term_code,
                    "remedy_prompt": eff_rem_prompt,
                    "reason": reason,
                }
                continue

            if chosen_source not in ("REMEDY", "INITIAL"):
                errors.append(f"INVALID_CHOSEN_SOURCE[{uid}]: Round 2 PASS 的 chosen_source 须为 REMEDY 或 INITIAL，当前为 {chosen_source!r}")
                continue
            if chosen_source == "REMEDY":
                if term_err is not None:
                    errors.append(f"TERMINAL_UNIT_MUST_FALLBACK[{uid}]: Round 2 补救命中 Flow 终态阻断 ({term_err})，不能选 REMEDY PASS")
                    continue
                if pick_idx is None or pick_idx < 1 or pick_idx > 4:
                    errors.append(f"INVALID_PICK_INDEX[{uid}]: Round 2 chosen_source=REMEDY 必须提供 1..4 整数 pick_index")
                    continue
                if not avail_indices:
                    errors.append(f"ROUND2_NO_VALID_CANDIDATES[{uid}]: Round 2 未找到任何有效补救候选图，不能选 REMEDY PASS")
                    continue
                if pick_idx not in avail_indices:
                    errors.append(f"PICK_INDEX_OUT_OF_RANGE[{uid}]: pick_index={pick_idx} 不在 Round 2 可用候选下标 {sorted(avail_indices)} 中")
                    continue
                qc_items[flow_jid] = {
                    "qc_status": "PASS",
                    "pick_index": pick_idx,
                    "reason": reason,
                    "remedy_prompt": "",
                }
                new_audit_units[uid] = {
                    "status": "通过",
                    "chosen": "补救",
                    "chosen_source": "REMEDY",
                    "reason": reason,
                    "pick_index": pick_idx,
                    "defect_tags": defect_tags,
                    "prompt_sha256": p_sha,
                    "refs_sha256": r_sha,
                }
            else:
                initial = batch_dir / uid / "初始.png"
                if not initial.is_file() or not initial.stat().st_size:
                    errors.append(f"ROUND2_INITIAL_IMAGE_MISSING[{uid}]: chosen_source=INITIAL 但未找到已入库的初始.png")
                    continue
                new_audit_units[uid] = {
                    "status": "通过",
                    "chosen": "初始",
                    "chosen_source": "INITIAL",
                    "reason": reason,
                    "defect_tags": defect_tags,
                    "prompt_sha256": p_sha,
                    "refs_sha256": r_sha,
                }
            prev_rem_keep = str((unit_details.get(uid) or {}).get("remedy_prompt") or "")
            unit_details[uid] = {
                "round": 2,
                "verdict": verdict,
                "chosen_source": chosen_source,
                "pick_index": pick_idx,
                "flow_job_id": flow_jid,
                "remedy_prompt": prev_rem_keep,
                "reason": reason,
            }

    merged_units: dict[str, dict[str, Any]] = {}
    for uid in all_uids:
        if uid in new_audit_units:
            merged_units[uid] = new_audit_units[uid]
        elif uid in existing_units and isinstance(existing_units[uid], dict):
            merged_units[uid] = dict(existing_units[uid])

    reasons_for_check = {
        uid: str(info.get("reason") or "")
        for uid, info in merged_units.items()
        if isinstance(info, dict)
    }
    errors.extend(validate_reasons_cross_page(reasons_for_check))

    if errors:
        return {
            "passed": False,
            "batch_id": batch_id,
            "round": round_num,
            "review_files": [str(fp) for fp in review_files],
            "errors": errors,
        }

    now_iso = utc_now_iso()
    qc_result_doc = {"items": qc_items}
    audit_doc = {
        "schema_version": "4.9",
        "batch_id": batch_id,
        "author_agent": eff_author_agent,
        "author_run_id": eff_author_run_id,
        "inspector_agent": eff_inspector_agent,
        "inspector_run_id": eff_inspector_run_id,
        "round": round_num,
        "updated_at": now_iso,
        "units": merged_units,
    }

    handoff_qc_fp = write_json_atomic(batch_qc_dir / f"round{round_num}_qc_result.json", qc_result_doc)
    handoff_audit_fp = write_json_atomic(batch_qc_dir / f"round{round_num}_batch_audit.json", audit_doc)

    written_qc_fp = handoff_qc_fp
    written_audit_fp = handoff_audit_fp
    if not handoff_only:
        target_qc = qc_result_out or (fdir / "qc_review" / "qc_result.json")
        target_audit = audit_out or (batch_dir / "批次审核结论.json")
        written_qc_fp = write_json_atomic(target_qc, qc_result_doc)
        written_audit_fp = write_json_atomic(target_audit, audit_doc)

    pass_units = [u for u, info in merged_units.items() if str(info.get("status") or "") == "通过"]
    remedy_units = [u for u, info in merged_units.items() if str(info.get("status") or "") in ("需补救", "补救")]
    prev_terminals = [] if round_num == 1 else [str(u) for u in (prev_state.get("terminal_fallback_units") or [])]
    terminal_all = list(dict.fromkeys(prev_terminals + terminal_uids_this_round))
    fallback_all = [u for u, info in merged_units.items() if str(info.get("status") or "") == "需救急"]

    remedy_flow_jobs_fp_str: str | None = None
    if round_num == 1 and remedy_units:
        rem_flow_jobs: list[dict[str, Any]] = []
        for uid in remedy_units:
            j_copy = dict(job_by_uid[uid])
            rem_dir = batch_dir / uid / "补救"
            rem_info = merged_units[uid]
            j_copy["attempt"] = "补救"
            j_copy["output_dir"] = str(rem_dir.as_posix())
            j_copy["prompt_file"] = str((rem_dir / "完整提示词.txt").as_posix())
            j_copy["processing"] = rem_info.get("processing", "修改提示词整张重绘")
            j_copy["remedy_reason"] = rem_info.get("reason", "")
            j_copy["prompt_modified"] = bool(rem_info.get("full_prompt"))
            if rem_info.get("full_prompt"):
                j_copy["image_prompt"] = rem_info["full_prompt"]
            rem_flow_jobs.append(j_copy)
        rem_flow_doc = {
            "schema_version": "4.9",
            "batch_id": batch_id,
            "round": 2,
            "generated_from": "apply-p2-qc",
            "jobs": rem_flow_jobs,
        }
        hf_rem_fp = write_json_atomic(batch_qc_dir / "remedy_flow_jobs.json", rem_flow_doc)
        remedy_flow_jobs_fp_str = str(hf_rem_fp)
        if not handoff_only:
            remedy_flow_jobs_fp_str = str(write_json_atomic(batch_dir / "remedy_flow_jobs.json", rem_flow_doc))

    qc_state = {
        "schema_version": "4.9",
        "batch_id": batch_id,
        "updated_at": now_iso,
        "flow_work_dir": str(fdir) if round_num == 1 else str(prev_state.get("flow_work_dir") or detect_flow_work_dir(batch_dir, 1)),
        "remedy_flow_dir": str(fdir) if round_num == 2 else str(prev_state.get("remedy_flow_dir") or (batch_dir / "_flow_work_remedy")),
        "round1_applied_at": now_iso if round_num == 1 else prev_state.get("round1_applied_at"),
        "round2_applied_at": now_iso if round_num == 2 else None,
        "pass_units": pass_units,
        "remedy_units": remedy_units,
        "terminal_fallback_units": terminal_all,
        "fallback_units": fallback_all,
        "unit_details": unit_details,
    }
    state_fp = write_json_atomic(batch_qc_dir / "p2_qc_state.json", qc_state)

    next_commands = _build_next_commands(
        paths=paths,
        batch_dir=batch_dir,
        batch_id=batch_id,
        round_num=round_num,
        flow_work_dir=fdir,
        qc_result_path=written_qc_fp,
        audit_path=written_audit_fp,
        qc_items_count=len(qc_items),
        remedy_units=remedy_units,
        terminal_units=terminal_all,
        fallback_units=fallback_all,
    )

    return {
        "passed": True,
        "batch_id": batch_id,
        "round": round_num,
        "handoff_only": handoff_only,
        "review_files": [str(fp) for fp in review_files],
        "qc_result_file": str(written_qc_fp),
        "handoff_qc_result_file": str(handoff_qc_fp),
        "audit_file": str(written_audit_fp),
        "handoff_audit_file": str(handoff_audit_fp),
        "remedy_flow_jobs_file": remedy_flow_jobs_fp_str,
        "state_file": str(state_fp),
        "counts": {
            "total_merged": len(merged_units),
            "qc_items_exported": len(qc_items),
            "pass": len(pass_units),
            "remedy": len(remedy_units),
            "terminal_fallback": len(terminal_all),
            "total_fallback": len(fallback_all),
        },
        "pass_units": pass_units,
        "remedy_units": remedy_units,
        "terminal_fallback_units": terminal_all,
        "fallback_units": fallback_all,
        "next_commands": next_commands,
    }


def extract_fallback(
    paths: EpisodePaths,
    *,
    batch: str,
    flow_work_dir: Path | None = None,
    remedy_flow_dir: Path | None = None,
    out_file: Path | None = None,
    handoff_only: bool = False,
) -> dict[str, Any]:
    batch_dir = paths.batches_dir / batch
    batch_id, all_jobs = load_batch_jobs(batch_dir)
    job_by_uid = {str(j.get("unit_id") or j.get("unit")): j for j in all_jobs}
    all_uids = [str(j.get("unit_id") or j.get("unit")) for j in all_jobs]

    batch_qc_dir = paths.handoff_dir / "p2_qc" / batch_id
    batch_qc_dir.mkdir(parents=True, exist_ok=True)
    qc_state = read_json(batch_qc_dir / "p2_qc_state.json", {})
    if not isinstance(qc_state, dict):
        qc_state = {}
    audit_doc = _load_existing_audit_doc(paths, batch_dir, batch_id)
    audit_units = audit_doc.get("units", {}) if isinstance(audit_doc.get("units"), dict) else {}

    r1_fdir = detect_flow_work_dir(batch_dir, round_num=1, override=flow_work_dir)
    r2_fdir = detect_flow_work_dir(batch_dir, round_num=2, override=remedy_flow_dir)
    r1_state_map = load_flow_state_map(r1_fdir)
    r2_state_map = load_flow_state_map(r2_fdir)

    round1_applied = bool(qc_state.get("round1_applied_at")) or bool(audit_units)
    round2_applied = bool(qc_state.get("round2_applied_at")) or (
        isinstance(audit_doc, dict) and str(audit_doc.get("round") or "") == "2"
    )

    terminal_meta: dict[str, tuple[str, int | None]] = {}
    recorded_terminals = set(str(u) for u in (qc_state.get("terminal_fallback_units") or []))
    for uid in all_uids:
        _, r1_entry = find_flow_job_entry(r1_state_map, uid, round_num=1)
        r1_cands, r1_pg = extract_candidates(r1_entry, batch_dir, uid, round_num=1)
        t_err, t_code = detect_terminal_flow_error(r1_entry, r1_cands, r1_pg)
        if t_err is not None:
            terminal_meta[uid] = (t_err, t_code)
            continue
        if round2_applied:
            _, r2_entry = find_flow_job_entry(r2_state_map, uid, round_num=2)
            r2_cands, r2_pg = extract_candidates(r2_entry, batch_dir, uid, round_num=2)
            t2_err, t2_code = detect_terminal_flow_error(r2_entry, r2_cands, r2_pg)
            if t2_err is not None:
                terminal_meta[uid] = (t2_err, t2_code)
                continue
        a_info = audit_units.get(uid) if isinstance(audit_units.get(uid), dict) else {}
        if uid in recorded_terminals or str(a_info.get("fallback_stage") or "") == "round1_terminal":
            err_label = str(a_info.get("terminal_flow_error") or "FLOW_TERMINAL_BLOCKED")
            raw_tc = a_info.get("terminal_exit_code")
            tc_int = int(raw_tc) if isinstance(raw_tc, int) else None
            terminal_meta[uid] = (err_label, tc_int)

    terminal_uids = [u for u in all_uids if u in terminal_meta]

    pending_remedy_uids: list[str] = []
    if not round2_applied:
        rem_set = set(str(u) for u in (qc_state.get("remedy_units") or []))
        for uid, info in audit_units.items():
            if isinstance(info, dict) and str(info.get("status") or "") in ("需补救", "补救", "REMEDY"):
                rem_set.add(str(uid))
        pending_remedy_uids = [u for u in all_uids if u in rem_set and u not in terminal_meta]

    if not round2_applied and pending_remedy_uids:
        if not terminal_uids:
            return {
                "passed": False,
                "batch_id": batch_id,
                "pending_remedy_units": pending_remedy_uids,
                "errors": [
                    f"FALLBACK_LOCKED_PENDING_FLOW_REMEDY: 批次 {batch_id} 尚有 {len(pending_remedy_uids)} 个待 Flow 补救单元 {pending_remedy_uids} 未完成 Round 2 复审，且无 Flow 终态阻断（exit 47/43/49 无图）单元。严禁跳过 Flow 补救提前抽离 AGY 救急任务！"
                ],
            }
        extraction_stage = "round1_terminal_only"
        selected_uids = list(terminal_uids)
        skipped_pending = list(pending_remedy_uids)
    elif not round1_applied and not round2_applied:
        if terminal_uids:
            extraction_stage = "round1_terminal_only"
            selected_uids = list(terminal_uids)
            skipped_pending = []
        else:
            return {
                "passed": False,
                "batch_id": batch_id,
                "errors": [
                    f"NO_QC_OR_TERMINAL_FAILURE: 批次 {batch_id} 尚未执行 apply-p2-qc，且 Flow 状态中未检出终态阻断（exit 47/43/49 无图）单元"
                ],
            }
    else:
        extraction_stage = "post_remedy_round2" if round2_applied else "round1_terminal_only"
        fb_set: set[str] = set(terminal_uids)
        for u in qc_state.get("fallback_units") or []:
            fb_set.add(str(u))
        for uid, info in audit_units.items():
            if not isinstance(info, dict):
                continue
            st = str(info.get("status") or "")
            if st == "需救急" or bool(info.get("fallback_required")) or (round2_applied and st != "通过"):
                fb_set.add(str(uid))
        selected_uids = [u for u in all_uids if u in fb_set]
        skipped_pending = []

    unit_details = qc_state.get("unit_details") if isinstance(qc_state.get("unit_details"), dict) else {}
    extracted_jobs: list[dict[str, Any]] = []
    for uid in selected_uids:
        base_job = dict(job_by_uid[uid])
        p_sha, r_sha = extract_job_sha256(base_job)
        a_info = audit_units.get(uid) if isinstance(audit_units.get(uid), dict) else {}
        d_info = unit_details.get(uid) if isinstance(unit_details.get(uid), dict) else {}
        t_err, t_code = terminal_meta.get(uid, (a_info.get("terminal_flow_error"), a_info.get("terminal_exit_code")))
        fb_stage = str(
            a_info.get("fallback_stage")
            or ("round1_terminal" if uid in terminal_meta and not round2_applied else "round2_post_remedy")
        )
        rem_prompt = str(a_info.get("remedy_prompt") or d_info.get("remedy_prompt") or "").strip()
        fb_reason = str(a_info.get("reason") or d_info.get("reason") or (f"Flow 终态阻断 ({t_err}) 且 0 有效成图" if t_err else "Flow Round 2 补救后仍未通过质检")).strip()

        base_job["fallback_stage"] = fb_stage
        base_job["fallback_reason"] = fb_reason
        base_job["terminal_flow_error"] = t_err
        base_job["flow_exit_code"] = t_code
        base_job["remedy_prompt"] = rem_prompt
        base_job["effective_prompt"] = rem_prompt or str(base_job.get("image_prompt") or base_job.get("_manifest_prompt") or "")
        base_job["prompt_sha256"] = p_sha
        base_job["refs_sha256"] = r_sha
        extracted_jobs.append(base_job)

    payload = {
        "schema_version": "4.9",
        "batch_id": batch_id,
        "extraction_stage": extraction_stage,
        "extracted_at": utc_now_iso(),
        "count": len(extracted_jobs),
        "skipped_pending_remedy_units": skipped_pending,
        "recommended_backends": ["local", "codex"],
        "jobs": extracted_jobs,
    }
    handoff_fb_fp = write_json_atomic(batch_qc_dir / "fallback_jobs.json", payload)
    written_fp = handoff_fb_fp
    if not handoff_only:
        target_fp = out_file or (batch_dir / "fallback_jobs.json")
        written_fp = write_json_atomic(target_fp, payload)

    return {
        "passed": True,
        "batch_id": batch_id,
        "extraction_stage": extraction_stage,
        "handoff_only": handoff_only,
        "count": len(extracted_jobs),
        "unit_ids": selected_uids,
        "skipped_pending_remedy_units": skipped_pending,
        "fallback_jobs_file": str(written_fp),
        "handoff_fallback_jobs_file": str(handoff_fb_fp),
        "recommended_backends": ["local", "codex"],
    }


def _norm_asset_key(path: Path) -> str:
    try:
        return str(path.resolve()).casefold()
    except OSError:
        return str(path).casefold()


def _prepare_native_turn_attachments(
    unit_entries: list[tuple[dict[str, Any], Path]],
    *,
    native_root: Path,
    turn_index: int = 1,
    session_ref_state: dict[str, dict[str, Any]] | None = None,
    session_bytes: int = 0,
    dedup_budget_bytes: int = 0,
) -> tuple[list[Path], list[dict[str, Any]], list[dict[str, Any]], int]:
    """Build full-resolution JPEG Q95 attachments (refs deduplicated + badged native candidates).

    Returns (attachments, attachment_manifest, reused_session_refs, added_bytes).
    Falls back to the rendered comparison board for any unit lacking valid candidate files
    (e.g. terminal Flow errors or pick_grid-only legacy runs).
    """
    from ext_collab.board_render import render_native_qc_image

    native_root.mkdir(parents=True, exist_ok=True)
    attachments: list[Path] = []
    manifest: list[dict[str, Any]] = []
    reused_refs: list[dict[str, Any]] = []
    reused_by_key: dict[str, dict[str, Any]] = {}
    turn_refs_by_key: dict[str, dict[str, Any]] = {}
    added_bytes = 0

    for unit, _page_dir in unit_entries:
        uid = str(unit.get("unit_id") or "")
        for ref in unit.get("ref_items") or []:
            if not isinstance(ref, dict) or not ref.get("path"):
                continue
            ref_path = Path(str(ref["path"]))
            if not ref_path.is_file() or ref_path.stat().st_size <= 0:
                continue
            key = _norm_asset_key(ref_path)
            label = str(ref.get("label") or ref_path.name)

            if key in turn_refs_by_key:
                if uid and uid not in turn_refs_by_key[key]["for_units"]:
                    turn_refs_by_key[key]["for_units"].append(uid)
                continue

            if key in reused_by_key:
                if uid and uid not in reused_by_key[key]["for_units"]:
                    reused_by_key[key]["for_units"].append(uid)
                continue

            if (
                session_ref_state is not None
                and turn_index > 1
                and dedup_budget_bytes > 0
                and key in session_ref_state
            ):
                prev = session_ref_state[key]
                if (session_bytes - int(prev.get("turn_start_bytes", 0))) < dedup_budget_bytes:
                    reuse_entry = {
                        "role": "reused_ref",
                        "label": label,
                        "reused_from_turn": int(prev["turn"]),
                        "filename": str(prev["filename"]),
                        "for_units": [uid] if uid else [],
                    }
                    reused_refs.append(reuse_entry)
                    reused_by_key[key] = reuse_entry
                    continue

            digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
            out_jpg = native_root / f"ref_{digest}_{_safe_filename(ref_path.stem)}.jpg"
            meta = render_native_qc_image(ref_path, out_jpg, badge=None)
            attachments.append(Path(meta["file"]))
            added_bytes += int(meta["bytes"])
            entry = {
                "attachment_index": len(attachments),
                "role": "ref",
                "label": label,
                "filename": meta["filename"],
                "resolution": f"{meta['width']}x{meta['height']}",
                "for_units": [uid] if uid else [],
            }
            manifest.append(entry)
            turn_refs_by_key[key] = entry
            if session_ref_state is not None:
                session_ref_state[key] = {
                    "turn": turn_index,
                    "label": label,
                    "filename": meta["filename"],
                    "turn_start_bytes": session_bytes,
                }

    for unit, page_dir in unit_entries:
        uid = str(unit.get("unit_id") or "")
        cand_paths = unit.get("candidate_paths") or []
        cand_indices = unit.get("candidate_indices") or list(range(1, len(cand_paths) + 1))
        valid_cands = [
            (int(idx), Path(str(cp)))
            for idx, cp in zip(cand_indices, cand_paths)
            if cp and Path(str(cp)).is_file() and Path(str(cp)).stat().st_size > 0
        ]
        if valid_cands and not unit.get("terminal_flow_error"):
            for idx, cpath in valid_cands:
                out_jpg = native_root / f"{_safe_filename(uid)}_cand_{idx}.jpg"
                meta = render_native_qc_image(cpath, out_jpg, badge=f"#{idx}")
                attachments.append(Path(meta["file"]))
                added_bytes += int(meta["bytes"])
                manifest.append({
                    "attachment_index": len(attachments),
                    "role": "candidate",
                    "unit_id": uid,
                    "candidate_index": idx,
                    "badge": meta["badge"] or f"#{idx}",
                    "filename": meta["filename"],
                    "resolution": f"{meta['width']}x{meta['height']}",
                })
        else:
            board_fp = page_dir / str(unit["board_filename"])
            attachments.append(board_fp)
            if board_fp.is_file():
                added_bytes += board_fp.stat().st_size
            manifest.append({
                "attachment_index": len(attachments),
                "role": "fallback_board",
                "unit_id": uid,
                "filename": board_fp.name,
            })

    return attachments, manifest, reused_refs, added_bytes


def run_p2_qc(
    paths: EpisodePaths, *, batch: str, round_num: int = 1, qc_backend: str = "openai_api",
    qc_model: str | None = None, audit_granularity: str = "segment_then_scene",
    per_page: int = 6, flow_work_dir: Path | None = None, handoff_only: bool = False,
    group_by: str = "segment", board_mode: str = "native",
) -> dict[str, Any]:
    if qc_backend != "openai_api":
        raise ValueError("run-p2-qc 仅支持 openai_api（GPT API · gpt-6.3-astra）；gemini_relay 已正式弃用，官方 gemini_api 仅用于视频拆分")
    if audit_granularity not in ("segment_then_scene", "scene"):
        raise ValueError("--audit-granularity 仅支持 segment_then_scene 或 scene")
    if board_mode not in ("native", "board"):
        raise ValueError("--board-mode 仅支持 native 或 board")
    from ext_collab.adapters.base import AdapterRequest
    from ext_collab.adapters.openai_api_adapter import OpenAIApiAdapter
    from ext_collab.board_render import render_scene_continuity_strip

    batch_dir = paths.batches_dir / batch
    packed = pack_p2_qc(paths, batch=batch, per_page=per_page, round_num=round_num,
                        flow_work_dir=flow_work_dir, group_by=group_by)
    adapter = OpenAIApiAdapter(qc_model)
    max_hist_bytes = int(getattr(adapter, "max_history_image_bytes", 8 * 1024 * 1024) or 0)
    dedup_budget_bytes = int(max_hist_bytes * 0.85) if max_hist_bytes > 0 else 0
    inspector_name = qc_backend
    manifest_doc = read_json(paths.work_dir / "待生图帧清单.json", {})
    manifest_units_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(manifest_doc, dict) and isinstance(manifest_doc.get("units"), list):
        for mu in manifest_doc["units"]:
            if isinstance(mu, dict) and mu.get("unit_id"):
                manifest_units_by_id[str(mu["unit_id"])] = mu
    run_ids = []
    try:
        page_records = []
        skipped_page_records = []
        reviewed_by_uid: dict[str, dict[str, Any]] = {}
        dirty_skipped_pages: set[int] = set()
        for page in packed["pages"]:
            if page.get("status") == "SKIPPED_REVIEWED":
                rev_path_str = page.get("existing_review")
                inp_path_str = page.get("input_json")
                if rev_path_str and inp_path_str and Path(inp_path_str).is_file():
                    rev_doc = read_json(Path(rev_path_str), {})
                    inp_doc = read_json(Path(inp_path_str), {})
                    if isinstance(rev_doc, dict) and isinstance(rev_doc.get("units"), list):
                        for row in rev_doc["units"]:
                            if isinstance(row, dict):
                                ruid = str(row.get("unit_id") or row.get("unit") or "").strip()
                                if ruid:
                                    reviewed_by_uid[ruid] = dict(row)
                        skipped_page_records.append((page, inp_doc, Path(inp_path_str).parent, Path(rev_path_str), rev_doc))
                continue
            input_doc = read_json(Path(page["input_json"]), {})
            page_records.append((page, input_doc, Path(page["input_json"]).parent))

        if audit_granularity == "scene":
            for page, input_doc, page_dir in page_records:
                units = input_doc.get("units", [])
                if board_mode == "native":
                    images, att_manifest, _, _ = _prepare_native_turn_attachments(
                        [(unit, page_dir) for unit in units],
                        native_root=page_dir / "_native_api",
                        turn_index=1,
                    )
                    prompt_doc = {**input_doc, "board_mode": "native", "attachments_order": att_manifest}
                    prompt_text = (
                        "依据 P2 Flow 4x 规则审查本页所有全分辨率原生单图（未缩板），严格按 `attachments_order` 顺序核对参考图与候选图；"
                        "候选图左上角黄色 `#1`–`#4` 仅作候选编号标识（非瑕疵）。请逐张排查四角水印、边缘白边/黑边、手部与人脸微瑕疵，返回完整 units JSON。\n"
                        + json.dumps(prompt_doc, ensure_ascii=False, indent=2)
                    )
                else:
                    images = [page_dir / unit["board_filename"] for unit in units]
                    prompt_text = (
                        "依据 P2 Flow 4x 规则审查本页所有图板，逐张核对 UNIT_ID 与候选角标，返回完整 units JSON。\n"
                        + json.dumps(input_doc, ensure_ascii=False, indent=2)
                    )
                request = AdapterRequest(
                    f"p2_qc.{packed['batch_id']}.r{round_num}.p{page['page_index']:02d}",
                    "p2_qc", prompt_text, images, model_hint=qc_model,
                )
                response = adapter.run(request)
                rows_out = response.json_blocks[0].get("units")
                expected = {str(unit["unit_id"]) for unit in units}
                actual = {str(row.get("unit_id") or row.get("unit")) for row in rows_out or [] if isinstance(row, dict)}
                if not isinstance(rows_out, list) or actual != expected:
                    raise ValueError(f"P2 整场审图回包覆盖错误：第 {page['page_index']} 页")
                reviewed_by_uid.update({str(row.get("unit_id") or row.get("unit")): row for row in rows_out})
                run_ids.append(response.run_id)
        else:
            scenes: dict[str, list[tuple[dict[str, Any], Path, dict[str, Any], bool]]] = {}
            page_order_entries: list[tuple[int, dict[str, Any], dict[str, Any], Path, bool]] = []
            for page, input_doc, page_dir, _, _ in skipped_page_records:
                page_order_entries.append((int(page["page_index"]), page, input_doc, page_dir, True))
            for page, input_doc, page_dir in page_records:
                page_order_entries.append((int(page["page_index"]), page, input_doc, page_dir, False))
            page_order_entries.sort(key=lambda item: item[0])

            active_scenes: set[str] = set()
            for _, page, input_doc, page_dir, is_skipped in page_order_entries:
                for unit in input_doc.get("units", []):
                    scene = str(unit.get("continuity_group") or unit.get("segment_key") or unit["unit_id"])
                    scenes.setdefault(scene, []).append((unit, page_dir, page, is_skipped))
                    if not is_skipped:
                        active_scenes.add(scene)

            for scene, located_units in scenes.items():
                if scene not in active_scenes:
                    continue
                segments: dict[str, list[tuple[dict[str, Any], Path, dict[str, Any], bool]]] = {}
                for record in located_units:
                    unit = record[0]
                    segments.setdefault(str(unit.get("segment_key") or unit["unit_id"]), []).append(record)
                session = None
                session_ref_state: dict[str, dict[str, Any]] = {}
                session_bytes = 0
                turn_index = 0
                scene_results: dict[str, dict[str, Any]] = {}
                for unit, _, _, is_skipped in located_units:
                    uid = str(unit["unit_id"])
                    if is_skipped and uid in reviewed_by_uid:
                        scene_results[uid] = reviewed_by_uid[uid]
                for segment, records in segments.items():
                    pending_records = [rec for rec in records if not rec[3]]
                    if not pending_records:
                        continue
                    turn_index += 1
                    rows = [record[0] for record in pending_records]
                    payload: dict[str, Any] = {
                        "schema_version": "4.9", "batch_id": packed["batch_id"],
                        "round": round_num, "segment_key": segment, "units": rows,
                    }
                    if board_mode == "native":
                        native_root = paths.handoff_dir / "p2_qc" / packed["batch_id"] / f"round{round_num}" / "_native_api"
                        images, att_manifest, reused_refs, added_bytes = _prepare_native_turn_attachments(
                            [(row, page_dir) for row, page_dir, _, _ in pending_records],
                            native_root=native_root,
                            turn_index=turn_index,
                            session_ref_state=session_ref_state,
                            session_bytes=session_bytes,
                            dedup_budget_bytes=dedup_budget_bytes,
                        )
                        payload["board_mode"] = "native"
                        payload["attachments_order"] = att_manifest
                        if reused_refs:
                            payload["reused_session_refs"] = reused_refs
                        prompt = (
                            f"依据 P2 Flow 4x 规则审查批次 {packed['batch_id']} Round {round_num} 场景 {scene} 的段 {segment}。\n"
                            "- 本轮为全分辨率原生单图直传（未缩板），请严格按 `attachments_order` 顺序核对参考图与候选图。\n"
                            "- 候选图左上角黄色 `#1`–`#4` 仅作候选编号标识（非瑕疵）；若 `reused_session_refs` 非空，表示共享角色/场景母图已在本会话前序轮次上传，请结合前文原图一致核对。\n"
                            "- 本段首尾单元同轮核对，重点细查四角水印、边缘白边/黑边、手部/人脸微瑕疵与骨相一致性（人物白底肖像必须为 #FFFFFF 纯白底、免冠无道具无多余人；竖屏项目人物肖像统一以 9:16 竖幅为准，即使提示词文本残余 1:1 字样亦属正常，严禁仅因 9:16 竖幅判 REMEDY；空场景母图必须 STRICTLY 0 PERSON(S) 无人物/无水印/无现代杂物）。\n"
                            "- 严格只输出 1 个 ```json ... ``` 代码块（禁止在代码块外输出任何文字，禁止省略 ```json 标记）：\n"
                            "```json\n"
                            '{"units": [{"unit_id": "...", "pick_index": 1, "verdict": "PASS", "chosen_source": "INITIAL", "reason": "不少于12字且含人物/服饰/场景具体特征的中文理由", "remedy_category": null, "remedy_prompt": null, "defect_tags": []}]}\n'
                            "```\n"
                            "Round 1 无论 `verdict` 为 `PASS` 还是 `REMEDY` 都**必须**填写整数 `pick_index`（1..4，选当前四张候选中最佳基准图）；Round 2 `chosen_source=\"REMEDY\"` 时必填整数 `pick_index`（1..4）；"
                            "若命中硬伤需重绘则 `verdict=\"REMEDY\"` 并填 `remedy_category`（`scene_redraw`/`prompt_fix`/`noise_redraw`）与完整 5 槽全英文 `remedy_prompt`。\n"
                            + json.dumps(payload, ensure_ascii=False, indent=2)
                        )
                    else:
                        added_bytes = 0
                        images = [page_dir / row["board_filename"] for row, page_dir, _, _ in pending_records]
                        prompt = (
                            f"依据 P2 Flow 4x 规则审查批次 {packed['batch_id']} Round {round_num} 场景 {scene} 的段 {segment}。"
                            "本段首尾单元同轮核对，返回完整 units JSON。\n"
                            + json.dumps(payload, ensure_ascii=False, indent=2)
                        )
                    page_index = pending_records[0][2]["page_index"]
                    request = AdapterRequest(
                        f"p2_qc.{packed['batch_id']}.r{round_num}.p{page_index:02d}.{segment}",
                        "p2_qc", prompt, images, model_hint=qc_model,
                    )
                    try:
                        response = adapter.run(request, session=session)
                    except Exception as exc:
                        if getattr(exc, "retryable_candidate", False) and getattr(exc, "session", None) is not None and hasattr(adapter, "follow_up"):
                            try:
                                response = adapter.follow_up(
                                    exc.session,
                                    "请仅输出 1 个严格合法的 ```json ... ``` 代码块，禁止在代码块外附加任何文字。",
                                    request,
                                )
                            except Exception:
                                if session is not None:
                                    response = adapter.run(request, session=None)
                                else:
                                    raise
                        else:
                            raise
                    session = response.session
                    session_bytes += added_bytes
                    rows_out = response.json_blocks[0].get("units")
                    expected = {str(row["unit_id"]) for row in rows}
                    actual = {str(row.get("unit_id") or row.get("unit")) for row in rows_out or [] if isinstance(row, dict)}
                    if not isinstance(rows_out, list) or actual != expected:
                        raise ValueError(f"P2 段审回包覆盖错误：{segment}")
                    for result in rows_out:
                        uid = str(result.get("unit_id") or result.get("unit"))
                        reviewed_by_uid[uid] = result
                        scene_results[uid] = result
                    run_ids.append(response.run_id)

                strip_items, summaries = [], []
                for unit, _, _, _ in located_units:
                    uid = str(unit["unit_id"])
                    result = scene_results.get(uid)
                    if result is None:
                        continue
                    verdict_str = str(result.get("verdict") or "").strip().upper()
                    default_src = "INITIAL" if round_num == 1 else "REMEDY"
                    chosen_src = str(result.get("chosen_source") or default_src).strip().upper()
                    chosen: str | None = None
                    if round_num == 2 and chosen_src == "INITIAL":
                        init_fp = batch_dir / uid / "初始.png"
                        if init_fp.is_file() and init_fp.stat().st_size > 0:
                            chosen = str(init_fp)
                    else:
                        candidate_paths = unit.get("candidate_paths") or []
                        indices = unit.get("candidate_indices") or list(range(1, len(candidate_paths) + 1))
                        chosen = next((path for index, path in zip(indices, candidate_paths)
                                       if int(index) == int(result.get("pick_index") or 0)), None)
                    if chosen:
                        strip_items.append({
                            "segment_key": unit.get("segment_key") or scene,
                            "unit_id": uid,
                            "pick_index": None if (round_num == 2 and chosen_src == "INITIAL") else result.get("pick_index"),
                            "path": chosen,
                        })
                    elif verdict_str == "PASS":
                        raise ValueError(
                            f"P2 连续性条带无法解析 PASS 单元选图：{uid}（round={round_num}, chosen_source={chosen_src}）"
                        )
                    summaries.append({
                        key: result.get(key)
                        for key in ("unit_id", "pick_index", "chosen_source", "verdict", "reason")
                        if key in result or key in ("unit_id", "verdict", "reason")
                    })
                if strip_items:
                    # Cross-batch same-shot / chained anchor injection: include finalized anchor PNG from earlier batches
                    present_uids = {str(it.get("unit_id") or "") for it in strip_items}
                    anchor_prepend: list[dict[str, Any]] = []
                    seen_anchors: set[str] = set()
                    for unit, _, _, _ in located_units:
                        uid = str(unit["unit_id"])
                        mu = manifest_units_by_id.get(uid) or {}
                        for a_uid_key, a_path_key in (
                            ("camera_anchor_unit_id", "camera_anchor_path"),
                            ("reuse_source_unit_id", "reuse_source_path"),
                        ):
                            a_uid = str(mu.get(a_uid_key) or "").strip()
                            a_rel = str(mu.get(a_path_key) or "").strip()
                            if not a_rel or not a_uid or a_uid in present_uids or a_uid in seen_anchors:
                                continue
                            a_fp = paths.project_dir / a_rel
                            if a_fp.is_file() and a_fp.stat().st_size > 0:
                                seen_anchors.add(a_uid)
                                anchor_prepend.append({
                                    "segment_key": f"[ANCHOR]{a_uid}",
                                    "unit_id": a_uid,
                                    "pick_index": None,
                                    "path": str(a_fp),
                                })
                    if anchor_prepend:
                        strip_items = anchor_prepend + strip_items
                    strips = render_scene_continuity_strip(
                        strip_items, paths.handoff_dir / "p2_qc" / packed["batch_id"] / "continuity" / _safe_filename(scene),
                        title_prefix=f"{packed['batch_id']} Round {round_num} {scene}",
                    )
                    p2_cont_schema = json.dumps({
                        "schema_version": "4.9",
                        "batch_id": packed["batch_id"],
                        "round": round_num,
                        "scene": scene,
                        "mode": "scene_continuity_review",
                        "continuity_status": "PASS",
                        "continuity_summary": "跨段骨相、服饰、光影与机位连续性总结",
                        "overrides": {},
                    }, ensure_ascii=False, indent=2)
                    prompt = (
                        f"复审 {packed['batch_id']} Round {round_num} 场景 {scene} 的跨段连续性，核对附图时序条带中的骨相、服饰、光影和机位。\n"
                        "- 无跨段漂移时 `continuity_status` 填 `PASS` 且 `overrides` 为 `{}`。\n"
                        "- 存在漂移时 `continuity_status` 填 `FAIL`，并在 `overrides` 中按 `unit_id` 填写需覆盖的字段"
                        "（如 `pick_index`/`verdict`/`reason`/`remedy_category`/`remedy_prompt`/`defect_tags`）。\n"
                        f"仅返回 1 个严格合法的 JSON 代码块：\n```json\n{p2_cont_schema}\n```\n\n首轮选优摘要：\n"
                        + json.dumps(summaries, ensure_ascii=False, indent=2)
                    )
                    request = AdapterRequest(
                        f"p2_qc.{packed['batch_id']}.r{round_num}.{scene}.continuity", "p2_qc", prompt,
                        [Path(item["file"]) for item in strips], model_hint=qc_model,
                    )
                    try:
                        response = adapter.run(request, session=session)
                    except Exception as exc:
                        if getattr(exc, "retryable_candidate", False) and getattr(exc, "session", None) is not None and hasattr(adapter, "follow_up"):
                            try:
                                response = adapter.follow_up(
                                    exc.session,
                                    "请仅输出 1 个严格合法的 ```json ... ``` 代码块，禁止在代码块外附加任何文字。",
                                    request,
                                )
                            except Exception:
                                if session is not None:
                                    response = adapter.run(request, session=None)
                                else:
                                    raise
                        else:
                            raise
                    block = response.json_blocks[0]
                    if (not isinstance(block, dict) or block.get("mode") != "scene_continuity_review"
                            or block.get("continuity_status") not in ("PASS", "FAIL")
                            or not isinstance(block.get("overrides", {}), dict)):
                        raise ValueError(f"P2 连续性复审回包结构无效：{scene}")
                    if block["continuity_status"] == "FAIL" and not block["overrides"]:
                        raise ValueError(f"P2 连续性 FAIL 回包必须列出受影响单元：{scene}")
                    meaningful_change = False
                    unit_page_map = {str(u["unit_id"]): (int(pg["page_index"]), is_sk) for u, _, pg, is_sk in located_units}
                    for uid, override in block.get("overrides", {}).items():
                        target = scene_results.get(uid)
                        if target is None or not isinstance(override, dict):
                            raise ValueError(f"P2 连续性复审含有未知单元：{uid}")
                        unit = next(item[0] for item in located_units if str(item[0]["unit_id"]) == uid)
                        valid_indices = {int(value) for value in unit.get("candidate_indices", [])}
                        if "pick_index" in override and int(override["pick_index"]) not in valid_indices:
                            raise ValueError(f"P2 连续性复审选择了不可用候选：{uid}")
                        old_verdict = str(target.get("verdict") or "").strip().upper()
                        old_pick = target.get("pick_index")
                        old_source = str(target.get("chosen_source") or "").strip().upper()
                        new_verdict = str(override.get("verdict", old_verdict) or "").strip().upper()
                        new_pick = override.get("pick_index", old_pick)
                        new_source = str(override.get("chosen_source", old_source) or "").strip().upper()
                        if (
                            new_verdict in ("REMEDY", "FALLBACK_REQUIRED")
                            or new_pick != old_pick
                            or new_source != old_source
                        ):
                            meaningful_change = True
                        target.update({key: override[key] for key in (
                            "pick_index", "verdict", "reason", "chosen_source", "remedy_category", "remedy_prompt", "defect_tags"
                        ) if key in override})
                        pg_idx, was_skipped = unit_page_map.get(uid, (0, False))
                        if was_skipped:
                            dirty_skipped_pages.add(pg_idx)
                    if block["continuity_status"] == "FAIL" and not meaningful_change:
                        raise ValueError(
                            f"P2 连续性 FAIL 复审未对任何单元做出降级（REMEDY/FALLBACK_REQUIRED）或换选调整：{scene}"
                        )
                    run_ids.append(response.run_id)

        for page, input_doc, _ in page_records:
            page_units = [reviewed_by_uid[str(unit["unit_id"])] for unit in input_doc.get("units", [])]
            review = {"schema_version": "4.9", "batch_id": packed["batch_id"],
                      "page_index": page["page_index"], "round": round_num,
                      "inspector_agent": inspector_name, "inspector_run_id": run_ids[-1], "units": page_units}
            write_json_atomic(Path(page["expected_review_json"]), review)
        for page, input_doc, _, rev_path, rev_doc in skipped_page_records:
            if int(page["page_index"]) in dirty_skipped_pages:
                updated_units = [reviewed_by_uid[str(unit["unit_id"])] for unit in input_doc.get("units", [])]
                updated_rev = {
                    **rev_doc,
                    "inspector_agent": inspector_name,
                    "inspector_run_id": run_ids[-1] if run_ids else rev_doc.get("inspector_run_id"),
                    "units": updated_units,
                }
                write_json_atomic(rev_path, updated_rev)
    finally:
        adapter.close()
    applied = apply_p2_qc(
        paths, batch=batch, round_num=round_num, flow_work_dir=flow_work_dir,
        inspector_agent=inspector_name, inspector_run_id=make_run_id(f"{inspector_name}_p2"),
        handoff_only=handoff_only,
    )
    if isinstance(applied, dict):
        applied = {**applied, "board_mode": board_mode}
    return applied


def _cmd_run_p2_qc(args: argparse.Namespace) -> int:
    result = run_p2_qc(
        _paths_from_args(args), batch=args.batch, round_num=args.round, qc_backend=args.qc_backend,
        qc_model=args.qc_model, audit_granularity=args.audit_granularity, per_page=args.per_page,
        flow_work_dir=Path(args.flow_work_dir) if args.flow_work_dir else None,
        handoff_only=args.handoff_only, group_by=args.group_by, board_mode=args.board_mode,
    )
    _emit(result, args.json)
    return 0 if result.get("passed") else 1


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--episode-dir", help="剧集目录（支持 作品集/第X集 或 直接传入在制工作区）")
    parser.add_argument("--project-dir", help="工程根目录（配合 --episode 使用）")
    parser.add_argument("--episode", help="剧集名（如 第1集）")
    parser.add_argument("--out-dir", help="覆盖 _ext_handoff 输出目录（可用于零污染外置打包）")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")


def _paths_from_args(args: argparse.Namespace) -> EpisodePaths:
    return resolve_episode_paths(
        episode_dir=args.episode_dir,
        project_dir=args.project_dir,
        episode=args.episode,
        out_dir=args.out_dir,
    )


def _emit(result: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(f"batch_id: {result.get('batch_id', '-')}")
    if "round" in result:
        print(f"round: {result['round']}")
    if "passed" in result:
        print(f"passed: {result['passed']}")
    if "extraction_stage" in result:
        print(f"extraction_stage: {result['extraction_stage']}")
    if "total_pages" in result:
        print(f"total_units: {result.get('total_units')}  total_pages: {result.get('total_pages')}  skipped_pages: {result.get('skipped_pages')}")
    if "counts" in result:
        print(f"counts: {result['counts']}")
    if "count" in result:
        print(f"count: {result['count']}  units: {result.get('unit_ids', [])}")
    if result.get("skipped_pending_remedy_units"):
        print(f"skipped_pending_remedy_units: {result['skipped_pending_remedy_units']}")
    for k in ("manifest_file", "qc_result_file", "audit_file", "remedy_flow_jobs_file", "state_file", "fallback_jobs_file"):
        if result.get(k):
            print(f"{k}: {result[k]}")
    if result.get("errors"):
        print(f"errors({len(result['errors'])}):")
        for err in result["errors"][:30]:
            print(f"  - {err}")
    if result.get("next_commands"):
        print("next_commands:")
        for cmd in result["next_commands"]:
            print(f"  {cmd}")


def _cmd_pack_p2_qc(args: argparse.Namespace) -> int:
    res = pack_p2_qc(
        _paths_from_args(args),
        batch=args.batch,
        per_page=args.per_page,
        round_num=args.round,
        flow_work_dir=Path(args.flow_work_dir) if args.flow_work_dir else None,
        inline_rules=args.inline_rules,
        force=args.force,
        group_by=args.group_by,
    )
    _emit(res, args.json)
    return 0


def _cmd_apply_p2_qc(args: argparse.Namespace) -> int:
    res = apply_p2_qc(
        _paths_from_args(args),
        batch=args.batch,
        round_num=args.round,
        reviews_dir=Path(args.reviews_dir) if args.reviews_dir else None,
        flow_work_dir=Path(args.flow_work_dir) if args.flow_work_dir else None,
        qc_result_out=Path(args.qc_result_out) if args.qc_result_out else None,
        audit_out=Path(args.audit_out) if args.audit_out else None,
        author_agent=args.author_agent,
        author_run_id=args.author_run_id,
        inspector_agent=args.inspector_agent,
        inspector_run_id=args.inspector_run_id,
        handoff_only=args.handoff_only,
        no_merge_existing=args.no_merge_existing,
    )
    _emit(res, args.json)
    return 0 if res["passed"] else 1


def audit_chain_seam_integrity(paths: EpisodePaths) -> dict[str, Any]:
    """Cross-batch deterministic audit for chained seam SHA-256 identity and same-shot consistency."""
    from ext_collab.common import sha256_file

    manifest_path = paths.work_dir / "待生图帧清单.json"
    manifest = read_json(manifest_path, {})
    units = manifest.get("units") if isinstance(manifest, dict) and isinstance(manifest.get("units"), list) else []
    by_id = {str(u.get("unit_id")): u for u in units if isinstance(u, dict) and u.get("unit_id")}

    issues: list[dict[str, Any]] = []
    checked_seams: list[dict[str, Any]] = []
    same_shot_groups: dict[str, list[dict[str, Any]]] = {}

    def _resolve_final_png(unit: dict[str, Any]) -> Path | None:
        rel = str(unit.get("target_path") or "").strip()
        if rel:
            fp = paths.project_dir / rel
            if fp.is_file() and fp.stat().st_size > 0:
                return fp
        uid = str(unit.get("unit_id") or "")
        for batch_dir in sorted(paths.batches_dir.glob("批次*")):
            for cand_name in ("补救/补救.png", "初始.png"):
                fp = batch_dir / uid / cand_name
                if fp.is_file() and fp.stat().st_size > 0:
                    return fp
        return None

    for unit in units:
        if not isinstance(unit, dict) or not unit.get("unit_id"):
            continue
        uid = str(unit["unit_id"])
        parent_id = str(unit.get("parent_shot_id") or "").strip()
        if parent_id:
            same_shot_groups.setdefault(parent_id, []).append(unit)
        if unit.get("reuse_prev_end"):
            src_uid = str(unit.get("reuse_source_unit_id") or "").strip()
            src_rel = str(unit.get("reuse_source_path") or "").strip()
            src_unit = by_id.get(src_uid) if src_uid else None
            src_fp = _resolve_final_png(src_unit) if src_unit else (paths.project_dir / src_rel if src_rel else None)
            dst_fp = _resolve_final_png(unit)
            seam_entry: dict[str, Any] = {
                "unit_id": uid,
                "reuse_source_unit_id": src_uid,
                "source_path": str(src_fp) if src_fp else "",
                "target_path": str(dst_fp) if dst_fp else "",
                "matched": False,
            }
            if not src_fp or not src_fp.is_file() or not dst_fp or not dst_fp.is_file():
                issues.append({
                    "level": "ERROR",
                    "code": "CHAIN_SEAM_MISSING_FILE",
                    "unit_id": uid,
                    "detail": f"链式接缝文件缺失: src={src_fp}, dst={dst_fp}",
                })
            else:
                src_sha = sha256_file(src_fp)
                dst_sha = sha256_file(dst_fp)
                seam_entry["source_sha256"] = src_sha
                seam_entry["target_sha256"] = dst_sha
                seam_entry["matched"] = (src_sha == dst_sha)
                if src_sha != dst_sha:
                    issues.append({
                        "level": "ERROR",
                        "code": "CHAIN_SEAM_HASH_MISMATCH",
                        "unit_id": uid,
                        "detail": f"链式接缝 {src_uid} -> {uid} 像素不一致（sha256 不等），将导致切点背景跳帧",
                    })
            checked_seams.append(seam_entry)

    # Check single-character card tier consistency inside each parent_shot_id group
    group_summary: dict[str, Any] = {}
    for parent_id, members in same_shot_groups.items():
        cast_tier: dict[tuple[str, ...], tuple[str, str]] = {}
        anchors = sorted({str(m.get("camera_anchor_unit_id") or "") for m in members if m.get("camera_anchor_unit_id")})
        for m in members:
            uid = str(m["unit_id"])
            chars = sorted({str(c).strip() for c in (m.get("visible_characters") or []) if str(c).strip()})
            refs = [str(r).replace("\\", "/") for r in (m.get("image_refs") or [])]
            if len(chars) == 1 and len(refs) >= 3:
                tier = "_肖像" if refs[2].endswith("_肖像.png") else ("_主体" if refs[2].endswith("_主体.png") else "")
                if tier:
                    key = tuple(chars)
                    prev = cast_tier.get(key)
                    if prev is None:
                        cast_tier[key] = (tier, uid)
                    elif prev[0] != tier:
                        issues.append({
                            "level": "WARN",
                            "code": "SAME_SHOT_CHAR_REF_TIER_DRIFT",
                            "unit_id": uid,
                            "detail": f"同镜 {parent_id} 跨单元角色卡混用：{prev[1]}({prev[0]}) vs {uid}({tier})",
                        })
        group_summary[parent_id] = {
            "unit_count": len(members),
            "camera_anchors": anchors,
            "units": [str(m["unit_id"]) for m in members],
        }

    err_count = sum(1 for i in issues if i["level"] == "ERROR")
    return {
        "ok": err_count == 0,
        "episode": paths.episode,
        "checked_seams": len(checked_seams),
        "mismatches": sum(1 for s in checked_seams if not s["matched"]),
        "seams": checked_seams,
        "same_shot_groups": group_summary,
        "error_count": err_count,
        "warning_count": sum(1 for i in issues if i["level"] == "WARN"),
        "issues": issues,
    }


def _cmd_audit_chain_seams(args: argparse.Namespace) -> int:
    res = audit_chain_seam_integrity(_paths_from_args(args))
    _emit(res, args.json)
    return 0 if res["ok"] else 1


def _cmd_extract_fallback(args: argparse.Namespace) -> int:
    res = extract_fallback(
        _paths_from_args(args),
        batch=args.batch,
        flow_work_dir=Path(args.flow_work_dir) if args.flow_work_dir else None,
        remedy_flow_dir=Path(args.remedy_flow_dir) if args.remedy_flow_dir else None,
        out_file=Path(args.out_file) if args.out_file else None,
        handoff_only=args.handoff_only,
    )
    _emit(res, args.json)
    return 0 if res["passed"] else 1


def register_subcommands(subparsers: argparse._SubParsersAction) -> None:
    p_run = subparsers.add_parser("run-p2-qc", help="自动执行 P2 分段选优与连续性复审（仅支持 openai_api GPT API）")
    _add_common_args(p_run)
    p_run.add_argument("--batch", required=True)
    p_run.add_argument("--round", type=int, default=1, choices=(1, 2))
    p_run.add_argument("--qc-backend", choices=("openai_api",), default="openai_api")
    p_run.add_argument("--qc-model")
    p_run.add_argument("--audit-granularity", choices=("segment_then_scene", "scene"), default="segment_then_scene")
    p_run.add_argument("--per-page", type=int, default=6)
    p_run.add_argument("--group-by", choices=("segment", "scene", "fixed"), default="segment")
    p_run.add_argument(
        "--board-mode",
        choices=("native", "board"),
        default="native",
        help="API 审图送图模式：native=全分辨率单图 JPEG Q95 直传+同会话参考去重（默认，规避中转忽略 HIGH 分辨率）；board=传统 1920x1040 拼板",
    )
    p_run.add_argument("--flow-work-dir")
    p_run.add_argument("--handoff-only", action="store_true")
    p_run.set_defaults(func=_cmd_run_p2_qc)

    p_pack = subparsers.add_parser("pack-p2-qc", help="打包 P2 Flow 4x 对比图板（<=6单元/页，<=10附件）投喂 Gemini 客户端")
    _add_common_args(p_pack)
    p_pack.add_argument("--batch", required=True, help="批次目录名（如 批次03）")
    p_pack.add_argument("--per-page", type=int, default=6, help="每页单元数（1..9，默认 6 -> 7/10 附件）")
    p_pack.add_argument("--round", type=int, default=1, choices=(1, 2), help="质检轮次：1=初检选优，2=补救后复审（默认 1）")
    p_pack.add_argument("--flow-work-dir", help="显式指定 Flow 工作目录（默认自动探测 _flow_work / _flow_work_remedy）")
    p_pack.add_argument("--inline-rules", action="store_true", help="兼容未挂 Skill 模式：将 references/04_p2_flow4x_qc.md 内联进单份文本包")
    p_pack.add_argument("--force", action="store_true", help="忽略已有分页审核 JSON，强制重打")
    p_pack.add_argument("--group-by", choices=("segment", "scene", "fixed"), default="segment")
    p_pack.set_defaults(func=_cmd_pack_p2_qc)

    p_apply = subparsers.add_parser("apply-p2-qc", help="一体化校验分页审图 JSON 并双写 Flow qc_result.json 与 批次审核结论.json")
    _add_common_args(p_apply)
    p_apply.add_argument("--batch", required=True, help="批次目录名（如 批次03）")
    p_apply.add_argument("--round", type=int, default=1, choices=(1, 2), help="质检轮次：1=初检，2=补救复审并自动合并 Round 1 通过项")
    p_apply.add_argument("--reviews-dir", help="审核 JSON 目录或单文件（默认 _ext_handoff/p2_qc/<batch>/roundN）")
    p_apply.add_argument("--flow-work-dir", help="显式指定 Flow 工作目录")
    p_apply.add_argument("--qc-result-out", help="覆盖 Flow qc_result.json 输出路径")
    p_apply.add_argument("--audit-out", help="覆盖 批次审核结论.json 输出路径")
    p_apply.add_argument("--author-agent", help="执笔/出图模型标识（默认读取 jobs.json 或 aistudio-gemini）")
    p_apply.add_argument("--author-run-id", help="执笔运行 ID（默认读取 jobs.json 或自动生成）")
    p_apply.add_argument("--inspector-agent", default="gemini-desktop", help="审核模型标识（默认 gemini-desktop）")
    p_apply.add_argument("--inspector-run-id", help="审核运行 ID（默认自动生成独立时间戳 ID）")
    p_apply.add_argument("--handoff-only", action="store_true", help="仅写入 _ext_handoff 副本，不改动批次目录与 Flow 目录")
    p_apply.add_argument("--no-merge-existing", action="store_true", help="Round 2 时不合并既有 Round 1 审核结论")
    p_apply.set_defaults(func=_cmd_apply_p2_qc)

    p_fb = subparsers.add_parser("extract-fallback", help="按二阶段顺位锁抽离 AGY 救急清单 fallback_jobs.json（禁跳过 Flow 补救）")
    _add_common_args(p_fb)
    p_fb.add_argument("--batch", required=True, help="批次目录名（如 批次03）")
    p_fb.add_argument("--flow-work-dir", help="显式指定 Round 1 Flow 工作目录")
    p_fb.add_argument("--remedy-flow-dir", help="显式指定 Round 2 Flow 工作目录")
    p_fb.add_argument("--out-file", help="覆盖 fallback_jobs.json 输出路径（默认 <batch_dir>/fallback_jobs.json）")
    p_fb.add_argument("--handoff-only", action="store_true", help="仅写入 _ext_handoff 副本，不改动批次目录")
    p_fb.set_defaults(func=_cmd_extract_fallback)

    p_seam = subparsers.add_parser("audit-chain-seams", help="跨批次核验同镜链式接缝字节一致性与角色卡层级锁")
    _add_common_args(p_seam)
    p_seam.set_defaults(func=_cmd_audit_chain_seams)

