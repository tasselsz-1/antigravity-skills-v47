"""Deterministic zero-token local P1-W4 deliverable builder.

Assembles all V4.9 P1-W4 deliverables directly from audited W2/W3 JSON artifacts,
cuts.csv, and ASR without calling any LLM or altering audited image prompts/refs.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from copy import copy
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR.parent))

from ext_collab.autopilot_state import episode_locks, read_optional
from ext_collab.common import (
    EpisodePaths,
    resolve_episode_paths,
    resolve_project_aspect_ratio,
    sha256_file,
    utc_now_iso,
    write_json_atomic,
    write_text_atomic,
)
from ext_collab.p1_lint import build_scene_master_index
from ext_collab.p1_pack import normalize_shots_list
from ext_collab.p1_sources import check_cut_alignment, cut_rows, cuts_path

ROOT = _THIS_DIR.parents[1]
PILOT = ROOT / "pilot_test" / "pilot_v46_p1p2"
BATCH_OPS = ROOT / ".agents" / "skills" / "video-recreation" / "scripts" / "batch_ops.py"
STORYBOARD_TEMPLATE = (
    ROOT / ".agents" / "skills" / "video-prompt-writer" / "assets" / "分镜头脚本模板.xlsx"
)

DIALOGUE_HEADERS = [
    "分段与镜号",
    "说话角色",
    "绑定声线母本",
    "台词类型",
    "视频通道与口型策略",
    "情绪导演指令",
    "台词正文",
    "起止时间轴与目标时长",
    "输出音频文件名",
]
SUBTITLE_HEADERS = ["segment", "shot", "start_sec", "end_sec", "内容"]


def _main_python() -> str:
    return os.environ.get("EXT_COLLAB_MAIN_PYTHON") or getattr(sys, "_base_executable", sys.executable)


def _norm_slash(value: str) -> str:
    return str(value).replace("\\", "/")


def _contains(directory: Path, path: Path) -> bool:
    resolved = path.resolve()
    return directory == resolved or directory in resolved.parents


def _check_writable(paths: EpisodePaths) -> None:
    pilot = PILOT.resolve()
    if any(_contains(pilot, p) for p in (paths.work_dir, paths.handoff_dir, paths.project_dir)):
        raise ValueError("保护样例目录只读，禁止生成 W4 产物")


def _atomic_write_bytes(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return path


def _find_asr(paths: EpisodePaths) -> Path | None:
    for cand in (paths.analysis_dir / "asr_transcript.json", paths.work_dir / "asr_transcript.json"):
        if cand.is_file():
            return cand
    return None


def _load_scene_prompt_docs(paths: EpisodePaths) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Return segment_id -> segment_doc and segment_id -> micro_scene_id."""
    seg_map: dict[str, dict[str, Any]] = {}
    ms_map: dict[str, str] = {}
    files = sorted(
        list(paths.work_dir.glob("scene_prompts_s*.json"))
        + list(paths.work_dir.glob("ms_*.json"))
    )
    if not files:
        raise ValueError(f"缺少 W3 微场次提示词文件：{paths.work_dir}")
    for fp in files:
        doc = read_optional(fp)
        if not isinstance(doc, dict) or not isinstance(doc.get("segments"), list):
            raise ValueError(f"W3 微场次文件结构无效：{fp}")
        ms_id = str(doc.get("micro_scene_id") or fp.stem)
        for seg in doc["segments"]:
            if not isinstance(seg, dict) or not seg.get("segment"):
                raise ValueError(f"W3 微场次文件存在无效段项：{fp}")
            sid = str(seg["segment"])
            if sid in seg_map:
                raise ValueError(f"W3 微场次存在重复段号：{sid}")
            seg_map[sid] = seg
            ms_map[sid] = ms_id
    return seg_map, ms_map


def _fmt_mmss(sec: float) -> str:
    sec = max(0.0, float(sec))
    mins = int(sec // 60)
    rem = sec - mins * 60
    return f"{mins:02d}:{rem:05.2f}"


def _fmt_srt_time(sec: float) -> str:
    ms_total = max(0, int(round(float(sec) * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def _infer_shot_size(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ("extreme close-up", "ecu", "大特写")):
        return "大特写"
    if any(k in low for k in ("medium close-up", "mcu", "chest-up", "bust", "中近景", "近景")):
        return "近景"
    if any(k in low for k in ("close-up", "closeup", "特写")):
        return "特写"
    if any(k in low for k in ("extreme long", "establishing", "aerial", "远景", "大远景")):
        return "远景"
    if any(k in low for k in ("wide", "full-body", "full shot", "全景")):
        return "全景"
    return "中景"


def _infer_angle(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ("over-the-shoulder", "over shoulder", "ots", "过肩")):
        return "过肩"
    if any(k in low for k in ("pov", "point of view", "subjective", "主观")):
        return "主观镜头"
    if any(k in low for k in ("high-angle", "high angle", "top-down", "bird", "俯拍", "俯视")):
        return "俯拍"
    if any(k in low for k in ("low-angle", "low angle", "worm", "仰拍", "仰视")):
        return "仰拍"
    if any(k in low for k in ("side profile", "side angle", "侧面")):
        return "侧面"
    return "平视"


def _infer_camera_move(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ("dolly in", "push in", "push-in", "zoom in", "推镜头", "缓推")):
        return "推镜头"
    if any(k in low for k in ("dolly out", "pull back", "pull-back", "zoom out", "拉镜头", "缓拉")):
        return "拉镜头"
    if any(k in low for k in ("pan ", "panning", "tilt ", "tilting", "摇镜头", "横摇", "俯仰摇")):
        return "摇镜头"
    if any(k in low for k in ("tracking", "follow", "跟拍", "跟随")):
        return "跟拍"
    if any(k in low for k in ("handheld", "手持")):
        return "手持"
    if any(k in low for k in ("glide", "gliding", "truck", "lateral", "shift", "slide", "平移", "横移")):
        return "平移"
    return "固定"


def _extract_prompt_section(video_prompt: str, index: int) -> str:
    pattern = rf"\[{index}\.\s*[^\]]+\]\s*(.*?)(?=\n\[{index + 1}\.|\Z)"
    match = re.search(pattern, video_prompt or "", flags=re.S)
    return match.group(1).strip() if match else ""


def _build_character_lookup(
    bible: dict[str, Any], style_cast: dict[str, Any]
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Build lookup by role_id / name / combined key and original_name -> new_name map."""
    by_key: dict[str, dict[str, Any]] = {}
    rename_map: dict[str, str] = {}
    for ch in bible.get("characters") or []:
        if not isinstance(ch, dict):
            continue
        role_id = str(ch.get("role_id") or "").strip()
        new_name = str(ch.get("new_name") or "").strip()
        orig_name = str(ch.get("original_name") or "").strip()
        full_key = f"{role_id}_{new_name}" if role_id and new_name else (new_name or role_id)
        rec = {
            "role_id": role_id,
            "new_name": new_name,
            "original_name": orig_name,
            "full_key": full_key,
            "portrait_ref": _norm_slash(ch.get("portrait_ref") or ""),
            "subject_ref": _norm_slash(ch.get("subject_ref") or ""),
            "voice_ref_speech": _norm_slash(ch.get("voice_ref_speech") or ""),
            "voice_ref_inner": _norm_slash(ch.get("voice_ref_inner") or ""),
            "appearance_en": str(ch.get("appearance_lock_en") or ""),
            "appearance_zh": "",
        }
        for key in (full_key, role_id, new_name):
            if key:
                by_key[key] = rec
        if orig_name and new_name and orig_name != new_name:
            # Strip parenthetical notes like "红发少女（妹妹）" when mapping ASR names
            clean_orig = re.sub(r"[（(][^）)]*[）)]", "", orig_name).strip()
            if clean_orig:
                rename_map[clean_orig] = new_name
            rename_map[orig_name] = new_name

    sc_chars = style_cast.get("characters")
    if isinstance(sc_chars, dict):
        for full_key, info in sc_chars.items():
            if not isinstance(info, dict):
                continue
            target = by_key.get(full_key) or by_key.get(str(info.get("new_name") or ""))
            if target is not None:
                if info.get("appearance_zh"):
                    target["appearance_zh"] = str(info["appearance_zh"])
                if not target["portrait_ref"] and info.get("portrait_path"):
                    target["portrait_ref"] = _norm_slash(info["portrait_path"])
                if not target["subject_ref"] and info.get("subject_path"):
                    target["subject_ref"] = _norm_slash(info["subject_path"])
    return by_key, rename_map


_SCENE_PREFIX_RE = re.compile(r"^(?:场景|SC|S)[_-]?0*\d+[_-]", re.IGNORECASE)


def _build_scene_lookup(bible: dict[str, Any], style_cast: dict[str, Any]) -> dict[str, str]:
    lookup, ambiguous = build_scene_master_index(style_cast, bible)
    stripped_candidates: dict[str, set[str]] = {}
    for alias, master in list(lookup.items()):
        stripped = _SCENE_PREFIX_RE.sub("", alias).strip()
        if (
            stripped
            and stripped != alias
            and stripped not in lookup
            and stripped not in ambiguous
        ):
            stripped_candidates.setdefault(stripped, set()).add(master)
    for stripped, masters in stripped_candidates.items():
        if len(masters) == 1:
            lookup[stripped] = next(iter(masters))
    return lookup


def _unique_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        norm = _norm_slash(item).strip()
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _assemble_manifest(
    paths: EpisodePaths,
    bible: dict[str, Any],
    style_cast: dict[str, Any],
    stage_a: dict[str, Any],
    ordered_segments: list[tuple[dict[str, Any], dict[str, Any], str]],
    char_lookup: dict[str, dict[str, Any]],
    scene_lookup: dict[str, str],
) -> dict[str, Any]:
    ep = paths.episode
    target_ar = resolve_project_aspect_ratio(paths, bible=bible, style_cast=style_cast)
    wave1: list[dict[str, Any]] = []
    wave2: list[dict[str, Any]] = []
    for raw in stage_a.get("units") or []:
        uid = str(raw.get("unit_id") or raw.get("unit") or "").strip()
        utype = str(raw.get("type") or "")
        wave = raw.get("wave")
        if wave not in (1, 2):
            wave = 2 if utype == "character_subject" or uid.endswith("_主体") else 1
        refs = [_norm_slash(r) for r in (raw.get("image_refs") or [])]
        unit = {
            "unit_id": uid,
            "type": utype or ("character_subject" if wave == 2 else "scene"),
            "wave": int(wave),
            "wave_label": f"Wave {int(wave)}",
            "target_path": _norm_slash(raw.get("target_path") or f"分集/{ep}/人物/{uid}.png"),
            "aspect_ratio": str(raw.get("aspect_ratio") or target_ar),
            "exact_person_count": raw.get("exact_person_count", 0 if utype == "scene" else 1),
            "image_refs": refs,
            "visual_spec": raw.get("visual_spec") or {},
            "image_prompt": str(raw.get("image_prompt") or ""),
            "depends_on": list(refs) if wave == 2 else [],
        }
        (wave1 if wave == 1 else wave2).append(unit)

    # Load optional shots_manifest.json to enrich parent_shot_id / chain_from_prev when W3 omitted them
    shots_meta_by_id: dict[str, dict[str, Any]] = {}
    for cand in (paths.analysis_dir / "shots_manifest.json", paths.work_dir / "shots_manifest.json"):
        raw_sm = read_optional(cand)
        if isinstance(raw_sm, dict) and isinstance(raw_sm.get("shots"), list):
            for sh in raw_sm["shots"]:
                if isinstance(sh, dict) and sh.get("shot_id"):
                    shots_meta_by_id[str(sh["shot_id"])] = sh
            break

    def _resolve_seg_shot_chain(bseg: dict[str, Any], sdoc: dict[str, Any]) -> tuple[str, bool]:
        parent_id = str(sdoc.get("parent_shot_id") or bseg.get("parent_shot_id") or "").strip()
        chained = bool(sdoc.get("chain_from_prev") or bseg.get("chain_from_prev"))
        sids = list(sdoc.get("shot_ids") or bseg.get("shot_ids") or [])
        if sids and (not parent_id or not chained):
            sm = shots_meta_by_id.get(str(sids[0]))
            if isinstance(sm, dict):
                if not parent_id:
                    parent_id = str(sm.get("parent_shot_id") or "").strip()
                if not chained:
                    chained = bool(sm.get("chain_from_prev"))
        return parent_id, chained

    parent_shot_counts: dict[str, int] = {}
    for bseg, sdoc, _ in ordered_segments:
        pid, _ = _resolve_seg_shot_chain(bseg, sdoc)
        if pid:
            parent_shot_counts[pid] = parent_shot_counts.get(pid, 0) + 1

    wave3: list[dict[str, Any]] = []
    wave4: list[dict[str, Any]] = []
    anchor_by_parent_shot: dict[str, tuple[str, str]] = {}
    prev_tail_uid: str | None = None
    prev_tail_path: str | None = None
    for bible_seg, seg, ms_id in ordered_segments:
        uid = str(seg["first_frame_unit_id"])
        refs = [_norm_slash(r) for r in (seg.get("image_refs") or [])]
        source_clean = _norm_slash(seg.get("source_clean_ref") or (refs[0] if refs else ""))
        scene_name = str(seg.get("scene") or bible_seg.get("scene_name") or bible_seg.get("scene") or "")
        scene_ref = ""
        for cand_key in (
            scene_name,
            str(seg.get("scene_id") or ""),
            str(bible_seg.get("scene_id") or ""),
            str(bible_seg.get("scene_name") or ""),
            str(bible_seg.get("scene") or ""),
            _SCENE_PREFIX_RE.sub("", scene_name).strip(),
        ):
            if cand_key and cand_key in scene_lookup:
                scene_ref = scene_lookup[cand_key]
                break
        if not scene_ref:
            scene_ref = next((r for r in refs if "场景参考/" in r or r.endswith("_母图.png")), "")
        vis_chars = list(seg.get("characters_in_shot") or bible_seg.get("characters") or [])
        deps: list[str] = []
        if scene_ref:
            deps.append(scene_ref)
        has_collage = any("角色合集缓存/" in r or "合集_" in r for r in refs)
        if has_collage:
            for ch_key in vis_chars:
                info = char_lookup.get(str(ch_key))
                if info and info.get("portrait_ref"):
                    deps.append(info["portrait_ref"])
        for r in refs:
            if r != source_clean and "ref_clean_frames/" not in r:
                deps.append(r)
        first_target = _norm_slash(seg.get("first_frame_path") or f"分集/{ep}/首尾及关键帧/{uid}.png")

        parent_shot_id, chain_from_prev = _resolve_seg_shot_chain(bible_seg, seg)
        prompt_str = str(seg.get("image_prompt") or "")
        prompt_reuse = prompt_str.lstrip().startswith("REUSE_PREV_FINAL_LAST_FRAME")
        explicit_reuse = seg.get("reuse_prev_end")
        reuse_prev_end = (
            bool(explicit_reuse)
            if explicit_reuse is not None
            else bool((chain_from_prev or prompt_reuse) and prev_tail_uid and prev_tail_path)
        )

        # Resolve Star-Anchor (camera_anchor_unit_id / path) for multi-segment same-shot groups
        explicit_anchor_uid = str(
            seg.get("camera_anchor_unit_id") or bible_seg.get("camera_anchor_unit_id") or ""
        ).strip()
        explicit_anchor_path = _norm_slash(
            seg.get("camera_anchor_path") or bible_seg.get("camera_anchor_path") or ""
        ) if (seg.get("camera_anchor_path") or bible_seg.get("camera_anchor_path")) else ""
        if explicit_anchor_uid and not explicit_anchor_path:
            explicit_anchor_path = _norm_slash(f"分集/{ep}/首尾及关键帧/{explicit_anchor_uid}.png")

        anchor_uid = ""
        anchor_path = ""
        is_multi_seg_shot = bool(parent_shot_id and parent_shot_counts.get(parent_shot_id, 0) >= 2)
        if explicit_anchor_uid:
            anchor_uid, anchor_path = explicit_anchor_uid, explicit_anchor_path
            if parent_shot_id and parent_shot_id not in anchor_by_parent_shot:
                anchor_by_parent_shot[parent_shot_id] = (anchor_uid, anchor_path)
        elif is_multi_seg_shot:
            if parent_shot_id not in anchor_by_parent_shot:
                tail_doc = seg.get("tail_frame") if isinstance(seg.get("tail_frame"), dict) else None
                if seg.get("need_tail_frame") and tail_doc and tail_doc.get("is_camera_anchor"):
                    auid = str(tail_doc["unit_id"])
                    apath = _norm_slash(
                        tail_doc.get("target_path") or tail_doc.get("path") or f"分集/{ep}/首尾及关键帧/{auid}.png"
                    )
                    anchor_by_parent_shot[parent_shot_id] = (auid, apath)
                else:
                    anchor_by_parent_shot[parent_shot_id] = (uid, first_target)
            anchor_uid, anchor_path = anchor_by_parent_shot[parent_shot_id]

        if reuse_prev_end and prev_tail_path:
            deps.append(prev_tail_path)
        if anchor_path and anchor_uid and anchor_uid != uid:
            deps.append(anchor_path)

        w3_unit: dict[str, Any] = {
            "unit_id": uid,
            "type": "frame",
            "frame_type": "首帧",
            "wave": 3,
            "wave_label": "Wave 3",
            "target_path": first_target,
            "aspect_ratio": str(seg.get("aspect_ratio") or target_ar),
            "segment": str(seg["segment"]),
            "shot": str(seg.get("shot") or "镜头01"),
            "shot_ids": list(seg.get("shot_ids") or bible_seg.get("shot_ids") or []),
            "micro_scene_id": ms_id,
            "start_sec": seg.get("start_sec", bible_seg.get("start_sec", 0.0)),
            "end_sec": seg.get("end_sec", bible_seg.get("end_sec", 0.0)),
            "gen_duration_sec": seg.get("gen_duration_sec", bible_seg.get("gen_duration_sec", 5)),
            "scene": scene_name,
            "scene_state": str(seg.get("scene_state") or "normal"),
            "scene_ref": scene_ref,
            "source_clean_ref": source_clean,
            "visible_characters": vis_chars,
            "exact_person_count": seg.get("exact_person_count", len(vis_chars)),
            "need_tail_frame": bool(seg.get("need_tail_frame")),
            "image_prompt": prompt_str,
            "image_refs": refs,
            "visual_spec": seg.get("visual_spec") or {},
            "depends_on": _unique_preserve(deps),
            "video_model": str(seg.get("video_model") or bible_seg.get("video_model") or ""),
            "model_route": str(seg.get("model_route") or ""),
            "video_mode": str(seg.get("video_mode") or bible_seg.get("video_mode") or ""),
            "video_assets": seg.get("video_assets") or {},
        }
        if parent_shot_id:
            w3_unit["parent_shot_id"] = parent_shot_id
        if chain_from_prev:
            w3_unit["chain_from_prev"] = True
        if reuse_prev_end and prev_tail_uid and prev_tail_path:
            w3_unit["reuse_prev_end"] = True
            w3_unit["reuse_source_unit_id"] = prev_tail_uid
            w3_unit["reuse_source_path"] = prev_tail_path
        if anchor_uid and anchor_path:
            w3_unit["camera_anchor_unit_id"] = anchor_uid
            w3_unit["camera_anchor_path"] = anchor_path
        wave3.append(w3_unit)

        curr_tail_uid: str | None = None
        curr_tail_path: str | None = None
        if seg.get("need_tail_frame") and isinstance(seg.get("tail_frame"), dict):
            tail = seg["tail_frame"]
            tuid = str(tail["unit_id"])
            trefs = [_norm_slash(r) for r in (tail.get("image_refs") or [])]
            tsource = _norm_slash(tail.get("source_clean_ref") or (trefs[0] if trefs else ""))
            tail_target = _norm_slash(
                tail.get("target_path") or tail.get("path") or f"分集/{ep}/首尾及关键帧/{tuid}.png"
            )
            t_anchor_uid = str(tail.get("camera_anchor_unit_id") or anchor_uid or "").strip()
            t_anchor_path = _norm_slash(
                tail.get("camera_anchor_path")
                or (anchor_path if t_anchor_uid == anchor_uid else (f"分集/{ep}/首尾及关键帧/{t_anchor_uid}.png" if t_anchor_uid else ""))
            ) if (tail.get("camera_anchor_path") or t_anchor_uid) else ""
            tdeps = [first_target] + [r for r in trefs if r != tsource and "ref_clean_frames/" not in r]
            if t_anchor_path and t_anchor_uid and t_anchor_uid != tuid:
                tdeps.append(t_anchor_path)
            w4_unit: dict[str, Any] = {
                "unit_id": tuid,
                "type": "frame",
                "frame_type": "尾帧",
                "wave": 4,
                "wave_label": "Wave 4",
                "target_path": tail_target,
                "aspect_ratio": str(tail.get("aspect_ratio") or seg.get("aspect_ratio") or target_ar),
                "segment": str(seg["segment"]),
                "shot": str(tail.get("shot") or seg.get("shot") or "镜头01"),
                "shot_ids": list(seg.get("shot_ids") or bible_seg.get("shot_ids") or []),
                "micro_scene_id": ms_id,
                "start_sec": seg.get("start_sec", bible_seg.get("start_sec", 0.0)),
                "end_sec": seg.get("end_sec", bible_seg.get("end_sec", 0.0)),
                "gen_duration_sec": seg.get("gen_duration_sec", bible_seg.get("gen_duration_sec", 5)),
                "scene": scene_name,
                "scene_state": str(seg.get("scene_state") or "normal"),
                "scene_ref": scene_ref,
                "source_clean_ref": tsource,
                "visible_characters": vis_chars,
                "exact_person_count": tail.get("exact_person_count", seg.get("exact_person_count", 0)),
                "need_tail_frame": True,
                "image_prompt": str(tail.get("image_prompt") or ""),
                "image_refs": trefs,
                "visual_spec": tail.get("visual_spec") or {},
                "depends_on": _unique_preserve(tdeps),
            }
            if parent_shot_id:
                w4_unit["parent_shot_id"] = parent_shot_id
            if chain_from_prev:
                w4_unit["chain_from_prev"] = True
            if t_anchor_uid and t_anchor_path:
                w4_unit["camera_anchor_unit_id"] = t_anchor_uid
                w4_unit["camera_anchor_path"] = t_anchor_path
            wave4.append(w4_unit)
            curr_tail_uid = tuid
            curr_tail_path = tail_target

        prev_tail_uid = curr_tail_uid
        prev_tail_path = curr_tail_path

    all_units = [*wave1, *wave2, *wave3, *wave4]
    seen_unit_ids: set[str] = set()
    duplicate_ids: list[str] = []
    for unit in all_units:
        uid_val = str(unit.get("unit_id") or "").strip()
        if not uid_val:
            raise ValueError("待生图帧清单存在空 unit_id")
        if uid_val in seen_unit_ids:
            duplicate_ids.append(uid_val)
        else:
            seen_unit_ids.add(uid_val)
    if duplicate_ids:
        raise ValueError(f"待生图帧清单存在重复 unit_id：{sorted(set(duplicate_ids))}")

    style_const = bible.get("visual_style_constitution") or {}
    return {
        "schema_version": "4.9",
        "episode": ep,
        "episode_title": str(bible.get("episode_title") or ""),
        "style_id": str(style_cast.get("style_id") or style_const.get("style_id") or ""),
        "p4_profile": str(style_cast.get("p4_profile") or bible.get("p4_profile") or "anime_1k"),
        "flow_tier": str(bible.get("flow_tier") or "paid"),
        "aspect_ratio": target_ar,
        "units": all_units,
    }


def _render_video_prompts_md(
    paths: EpisodePaths,
    bible: dict[str, Any],
    style_cast: dict[str, Any],
    ordered_segments: list[tuple[dict[str, Any], dict[str, Any], str]],
) -> str:
    ep = paths.episode
    target_ar = resolve_project_aspect_ratio(paths, bible=bible, style_cast=style_cast)
    title = str(bible.get("episode_title") or ep)
    style_en = str(
        style_cast.get("visual_style_en")
        or (bible.get("visual_style_constitution") or {}).get("visual_style_en")
        or ""
    ).strip()
    total_start = min((float(seg.get("start_sec", b.get("start_sec", 0.0))) for b, seg, _ in ordered_segments), default=0.0)
    total_end = max((float(seg.get("end_sec", b.get("end_sec", 0.0))) for b, seg, _ in ordered_segments), default=0.0)
    models = _unique_preserve([str(seg.get("video_model") or b.get("video_model") or "") for b, seg, _ in ordered_segments])
    lines = [
        f"# {ep}《{title}》视频提示词",
        "",
        f"画幅 {target_ar}，共 {len(ordered_segments)} 段（正片 {total_start:.3f}–{total_end:.3f} 秒），视频模型：{' / '.join(models) or 'Omni Flash 1.2'}。按 `handles_trim_at_sec` 裁去生成余量。",
        "",
        "## 全集画风",
        "",
        style_en,
        "",
    ]
    for bible_seg, seg, _ in ordered_segments:
        sid = str(seg["segment"])
        shot = str(seg.get("shot") or "镜头01")
        route = str(seg.get("model_route") or f"{seg.get('video_model', '')} | {seg.get('video_mode', '')} | {seg.get('gen_duration_sec', '')}s")
        scene_short = str(seg.get("scene") or bible_seg.get("scene_name") or "").split("_")[0]
        start_s = float(seg.get("start_sec", bible_seg.get("start_sec", 0.0)))
        end_s = float(seg.get("end_sec", bible_seg.get("end_sec", 0.0)))
        gen_d = seg.get("gen_duration_sec", bible_seg.get("gen_duration_sec", 0))
        v_assets = seg.get("video_assets") or {}
        trim_s = v_assets.get("handles_trim_at_sec")
        trim_note = f"，段内裁切点 {float(trim_s):.3f} s" if trim_s is not None else ""
        track = str(seg.get("video_prompt_track") or "FLOW_EN_7_ELEMENTS")
        track_heading = "### 即梦中文提示词" if "JIMENG" in track.upper() else "### Flow 英文提示词"

        lines.extend([
            f"## {sid} {scene_short}｜{route}",
            "",
            f"{shot}：正片 {start_s:.3f}–{end_s:.3f} s，生成 {gen_d} s{trim_note}。",
            "",
            "```json",
            json.dumps({"video_assets": v_assets}, ensure_ascii=False, indent=2),
            "```",
            "",
            track_heading,
            "",
            "```text",
            str(seg.get("video_prompt") or "").strip(),
            "```",
            "",
        ])
    return "\n".join(lines).rstrip() + "\n"


def _render_director_script_md(
    paths: EpisodePaths,
    bible: dict[str, Any],
    style_cast: dict[str, Any],
    ordered_segments: list[tuple[dict[str, Any], dict[str, Any], str]],
    char_lookup: dict[str, dict[str, Any]],
) -> str:
    ep = paths.episode
    title = str(bible.get("episode_title") or ep)
    era = bible.get("era_and_setting") or {}
    syn = bible.get("story_synopsis_three_act") or {}
    style_const = bible.get("visual_style_constitution") or {}
    light = bible.get("lighting_and_color_bible") or {}
    total_start = min((float(seg.get("start_sec", b.get("start_sec", 0.0))) for b, seg, _ in ordered_segments), default=0.0)
    total_end = max((float(seg.get("end_sec", b.get("end_sec", 0.0))) for b, seg, _ in ordered_segments), default=0.0)
    fps = bible.get("target_fps", 24)

    lines = [
        f"# {ep}《{title}》剧本故事梗概与逐镜导演脚本",
        "",
        "## 故事梗概",
        "",
        f"{era.get('era', '')}，{era.get('time_of_day', '')}，{era.get('location', '')}。{era.get('atmosphere', '')}。正片 {total_start:.3f}–{total_end:.3f} 秒，目标 {fps} fps。",
        "",
    ]
    for idx, (label, key) in enumerate((("起势", "act1_setup"), ("转折", "act2_turn"), ("钩子", "act3_hook")), start=1):
        val = str(syn.get(key) or "").strip()
        if val:
            lines.append(f"{idx}. **{label}。** {val}")
    lines.extend(["", "## 人物与造型", ""])
    seen_roles: set[str] = set()
    char_rows: list[dict[str, Any]] = []
    for ch in bible.get("characters") or []:
        if not isinstance(ch, dict):
            continue
        rid = str(ch.get("role_id") or "")
        name = str(ch.get("new_name") or "")
        key = f"{rid}_{name}" if rid and name else name
        if key in seen_roles:
            continue
        seen_roles.add(key)
        info = char_lookup.get(key) or {}
        desc = info.get("appearance_zh") or info.get("appearance_en") or ""
        lines.append(f"- **{rid} {name}**（原称：{ch.get('original_name', '—')}）：{desc}")
        char_rows.append(info)
    if char_rows:
        lines.extend([
            "",
            "| 角色 | 肖像 | 主体 | 说话声线 | 心声声线 |",
            "| --- | --- | --- | --- | --- |",
        ])
        for info in char_rows:
            lines.append(
                f"| {info.get('new_name', '')} | `{info.get('portrait_ref', '')}` | `{info.get('subject_ref', '')}` "
                f"| `{info.get('voice_ref_speech', '')}` | `{info.get('voice_ref_inner', '')}` |"
            )

    lines.extend(["", "## 场景与光色", ""])
    for sc in bible.get("scenes") or []:
        if not isinstance(sc, dict):
            continue
        lines.append(
            f"- **{sc.get('scene_id', '')} · {sc.get('scene_name', '')}**（`{_norm_slash(sc.get('master_ref', ''))}`）："
            f"{sc.get('spatial_continuity_lock', '')}"
        )
    palette = "、".join(str(c) for c in (style_cast.get("palette") or light.get("color_anchors") or []))
    lines.extend([
        "",
        f"**{style_const.get('style_id', style_cast.get('style_id', ''))} 光色。** "
        f"{light.get('key_light', '')} {light.get('fill_and_shadow', '')} 色锚：{palette}。",
        "",
    ])

    for bible_seg, seg, _ in ordered_segments:
        sid = str(seg["segment"])
        shot = str(seg.get("shot") or "镜头01")
        shot_ids = ", ".join(str(s) for s in (seg.get("shot_ids") or bible_seg.get("shot_ids") or []))
        start_s = float(seg.get("start_sec", bible_seg.get("start_sec", 0.0)))
        end_s = float(seg.get("end_sec", bible_seg.get("end_sec", 0.0)))
        dur_s = float(seg.get("duration_sec", max(0.0, end_s - start_s)))
        gen_d = seg.get("gen_duration_sec", bible_seg.get("gen_duration_sec", 0))
        summary = str(bible_seg.get("beat_summary_zh") or bible_seg.get("summary") or "").strip()
        need_tail = bool(seg.get("need_tail_frame"))
        first_path = _norm_slash(seg.get("first_frame_path") or f"分集/{ep}/首尾及关键帧/{seg['first_frame_unit_id']}.png")
        refs = [_norm_slash(r) for r in (seg.get("image_refs") or [])]

        lines.extend([
            f"## {sid} {shot}",
            "",
            f"源镜 `{shot_ids}`，正片 {start_s:.3f}–{end_s:.3f} 秒，镜长 {dur_s:.3f} 秒，生成 {gen_d} 秒。",
            "",
            summary or "按已审分镜画面与动作提示词执行。",
            "",
        ])
        dlgs = seg.get("dialogue_lines") or []
        if dlgs:
            for d in dlgs:
                if isinstance(d, dict):
                    lines.append(
                        f"- **对白（{d.get('speaker', '')} / {d.get('voice_mode', '说话')} / {d.get('tts_routing', '')}）**："
                        f"「{d.get('text', '')}」（{float(d.get('start_sec', 0.0)):.2f}–{float(d.get('end_sec', 0.0)):.2f} s）"
                    )
            lines.append("")
        lines.append(
            f"**生图决策。** 首帧 `{first_path}`，`need_tail_frame={str(need_tail).lower()}`。"
        )
        for idx, ref in enumerate(refs, start=1):
            lines.append(f"- **Image {idx}** `{ref}`")
        lines.extend([
            "",
            "### 五维画面规格",
            "",
            "```json",
            json.dumps(seg.get("visual_spec") or {}, ensure_ascii=False, indent=2),
            "```",
            "",
            "### 五槽英文生图词",
            "",
            "```text",
            str(seg.get("image_prompt") or "").strip(),
            "```",
            "",
        ])
        if need_tail and isinstance(seg.get("tail_frame"), dict):
            tail = seg["tail_frame"]
            lines.extend([
                "### 尾帧五槽英文生图词",
                "",
                "```text",
                str(tail.get("image_prompt") or "").strip(),
                "```",
                "",
            ])
    return "\n".join(lines).rstrip() + "\n"


def _build_dialogue_rows(
    ordered_segments: list[tuple[dict[str, Any], dict[str, Any], str]],
    char_lookup: dict[str, dict[str, Any]],
    rename_map: dict[str, str] | None = None,
) -> list[list[str]]:
    rows: list[list[str]] = []
    rmap = rename_map or {}
    for _, seg, _ in ordered_segments:
        sid = str(seg["segment"])
        shot = str(seg.get("shot") or "镜头01")
        v_model = str(seg.get("video_model") or "Omni Flash 1.2")
        for idx, d in enumerate(seg.get("dialogue_lines") or [], start=1):
            if not isinstance(d, dict):
                continue
            speaker = str(d.get("speaker") or "").strip()
            role_id = str(d.get("role_id") or "").strip()
            info = (
                char_lookup.get(role_id)
                or char_lookup.get(speaker)
                or char_lookup.get(rmap.get(speaker, ""))
                or {}
            )
            role_label = info.get("full_key") or (f"{role_id}_{speaker}" if role_id and speaker else speaker)
            vmode = str(d.get("voice_mode") or "说话").strip()
            is_inner = any(tok in vmode for tok in ("心声", "OS", "内心"))
            voice_file = Path(
                info.get("voice_ref_inner" if is_inner else "voice_ref_speech") or ""
            ).name
            if not voice_file and role_label:
                voice_file = f"{role_label}_{'心声' if is_inner else '说话'}.wav"
            routing = str(d.get("tts_routing") or "SKIP_FLOW_OMNI_NATIVE").strip()
            if routing == "SKIP_FLOW_OMNI_NATIVE":
                if "画外" in vmode or "背影" in vmode:
                    strategy = f"Flow {v_model} 原生画外音"
                    vtype = "背影或画外音"
                else:
                    strategy = f"Flow {v_model} 原生开口"
                    vtype = vmode or "说话"
                out_audio = "SKIP_FLOW_OMNI_NATIVE"
            elif routing == "SKIP_JIMENG_NATIVE":
                strategy = "即梦原生音画直出"
                vtype = vmode or "说话"
                out_audio = "SKIP_JIMENG_NATIVE"
            else:
                strategy = "Colab IndexTTS-2.5 云端 48kHz 合成"
                vtype = vmode or ("心声OS" if is_inner else "旁白")
                line_id = str(d.get("line_id") or f"{sid}_{shot}_{idx:02d}")
                out_audio = line_id if line_id.lower().endswith(".wav") else f"{line_id}.wav"
            start_s = float(d.get("start_sec", 0.0))
            end_s = float(d.get("end_sec", start_s))
            if not math.isfinite(start_s) or not math.isfinite(end_s) or start_s < 0 or end_s < start_s:
                raise ValueError(f"{sid} 第 {idx} 条台词时间区间非法：start_sec={start_s}, end_sec={end_s}")
            dur = end_s - start_s
            timeline = f"{_fmt_mmss(start_s)} - {_fmt_mmss(end_s)} ({dur:.2f}s)"
            rows.append([
                f"{sid}_{shot}",
                role_label,
                voice_file,
                vtype,
                strategy,
                str(d.get("emotion") or "自然流畅").strip(),
                str(d.get("text") or "").strip(),
                timeline,
                out_audio,
            ])
    return rows


def _build_subtitle_rows(
    ordered_segments: list[tuple[dict[str, Any], dict[str, Any], str]],
    asr_doc: dict[str, Any] | None,
    rename_map: dict[str, str],
) -> list[dict[str, Any]]:
    # Prefer audited dialogue_lines if present; align ASR timestamps only when count matches and non-overlapping.
    audited: list[dict[str, Any]] = []
    for _, seg, _ in ordered_segments:
        sid = str(seg["segment"])
        shot = str(seg.get("shot") or "镜头01")
        for d in seg.get("dialogue_lines") or []:
            if not isinstance(d, dict) or not str(d.get("text") or "").strip():
                continue
            st_s = float(d.get("start_sec", 0.0))
            ed_s = float(d.get("end_sec", st_s))
            if not math.isfinite(st_s) or not math.isfinite(ed_s) or st_s < 0 or ed_s < st_s:
                raise ValueError(f"{sid} 字幕时间区间非法：start_sec={st_s}, end_sec={ed_s}")
            audited.append({
                "segment": sid,
                "shot": shot,
                "start_sec": st_s,
                "end_sec": ed_s,
                "内容": _sanitize_subtitle_text(str(d["text"]).strip()),
            })
    if audited:
        audited.sort(key=lambda item: (item["start_sec"], item["end_sec"]))
        return audited

    # Fallback to ASR segments with character rename mapping
    out: list[dict[str, Any]] = []
    segs = (asr_doc or {}).get("segments") if isinstance(asr_doc, dict) else None
    if isinstance(segs, list):
        for item in segs:
            if not isinstance(item, dict) or not str(item.get("text") or "").strip():
                continue
            start_s = float(item.get("start", 0.0))
            end_s = float(item.get("end", start_s))
            txt = str(item["text"]).strip()
            for old, new in sorted(rename_map.items(), key=lambda kv: -len(kv[0])):
                if old:
                    txt = txt.replace(old, new)
            matched_sid, matched_shot = "segment_01", "镜头01"
            for bseg, seg, _ in ordered_segments:
                s0 = float(seg.get("start_sec", bseg.get("start_sec", 0.0)))
                e0 = float(seg.get("end_sec", bseg.get("end_sec", 0.0)))
                if s0 - 0.05 <= start_s <= e0 + 0.05:
                    matched_sid = str(seg["segment"])
                    matched_shot = str(seg.get("shot") or "镜头01")
                    break
            out.append({
                "segment": matched_sid,
                "shot": matched_shot,
                "start_sec": start_s,
                "end_sec": end_s,
                "内容": _sanitize_subtitle_text(txt),
            })
    return out


def _sanitize_subtitle_text(text: str) -> str:
    """字幕极致零标点清洗（统一委托 tools.core.subtitle_contract，配音台词表不受影响）。"""
    from tools.core.subtitle_contract import assert_no_subtitle_punctuation, sanitize_subtitle_text

    cleaned = sanitize_subtitle_text(text)
    return assert_no_subtitle_punctuation(cleaned, context="p1_w4_subtitle")


def _render_csv_text(headers: list[str], rows: list[list[Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return "\ufeff" + buf.getvalue()


def _render_srt_text(sub_rows: list[dict[str, Any]]) -> str:
    blocks: list[str] = []
    for idx, row in enumerate(sub_rows, start=1):
        clean_body = _sanitize_subtitle_text(str(row["内容"]))
        blocks.append(
            f"{idx}\n"
            f"{_fmt_srt_time(row['start_sec'])} --> {_fmt_srt_time(row['end_sec'])}\n"
            f"{clean_body}\n"
        )
    return "\n".join(blocks).rstrip() + ("\n" if blocks else "")


def _build_storyboard_payload(
    paths: EpisodePaths,
    bible: dict[str, Any],
    ordered_segments: list[tuple[dict[str, Any], dict[str, Any], str]],
    cuts: list[dict[str, str]],
) -> dict[str, Any]:
    ep = paths.episode
    title = str(bible.get("episode_title") or ep)
    era = bible.get("era_and_setting") or {}
    cuts_by_seg: dict[str, list[dict[str, str]]] = {}
    for row in cuts:
        cuts_by_seg.setdefault(str(row["segment"]), []).append(row)

    rows: list[dict[str, Any]] = []
    for bible_seg, seg, _ in ordered_segments:
        sid = str(seg["segment"])
        seg_cuts = cuts_by_seg.get(sid) or []
        multi_shot = len(seg_cuts) > 1
        shot_label = str(seg.get("shot") or "镜头01")
        shot_code = f"{sid}/{shot_label}" if multi_shot else sid
        vspec = seg.get("visual_spec") or {}
        vprompt = str(seg.get("video_prompt") or "")
        cam_text = " ".join([
            str(vspec.get("camera_and_horizon") or ""),
            _extract_prompt_section(vprompt, 4),
        ])
        size = _infer_shot_size(cam_text)
        angle = _infer_angle(cam_text)
        move = _infer_camera_move(cam_text)

        summary = str(bible_seg.get("beat_summary_zh") or bible_seg.get("summary") or "").strip()
        if not summary and seg_cuts:
            summary = str(seg_cuts[0].get("summary") or "").strip()
        dlg_parts: list[str] = []
        for d in seg.get("dialogue_lines") or []:
            if isinstance(d, dict) and str(d.get("text") or "").strip():
                vm = str(d.get("voice_mode") or "")
                tag = "（画外）" if "画外" in vm else ("（心声）" if "心声" in vm else "")
                dlg_parts.append(f"{d.get('speaker', '')}{tag}「{d['text']}」")
        if not dlg_parts:
            dlg_parts.append("无台词")
        audio_sec = _extract_prompt_section(vprompt, 7)
        if audio_sec:
            dlg_parts.append("〔音效〕按视频提示词第7项物理环境音与原生音轨执行。")

        start_s = float(seg.get("start_sec", bible_seg.get("start_sec", 0.0)))
        end_s = float(seg.get("end_sec", bible_seg.get("end_sec", 0.0)))
        dur_s = round(float(seg.get("duration_sec", max(0.0, end_s - start_s))), 3)
        route = str(seg.get("model_route") or "")
        note = f"源片 {start_s:.3f}–{end_s:.3f} s；{route}".strip("；")
        rows.append({
            "shot_code": shot_code,
            "size": size,
            "angle": angle,
            "move": move,
            "content": summary or f"{sid} 画面动作见视频提示词",
            "dialogue_sfx": "\n".join(dlg_parts),
            "duration_sec": dur_s,
            "note": note,
        })

    scene_ids = _unique_preserve([str(sc.get("scene_id") or "") for sc in (bible.get("scenes") or []) if isinstance(sc, dict)])
    total_start = min((float(seg.get("start_sec", b.get("start_sec", 0.0))) for b, seg, _ in ordered_segments), default=0.0)
    total_end = max((float(seg.get("end_sec", b.get("end_sec", 0.0))) for b, seg, _ in ordered_segments), default=0.0)
    location = str(era.get("location") or "主场景")
    int_ext = "外景" if any(k in location for k in ("街", "山", "林", "庭院", "广场", "海", "野", "操场")) else "内景"
    return {
        "episode": ep,
        "episode_title": title,
        "scene_summary": "、".join(scene_ids) or "场景01",
        "int_ext": int_ext,
        "location": location,
        "time_of_day": str(era.get("time_of_day") or "日"),
        "total_start_sec": round(total_start, 3),
        "total_end_sec": round(total_end, 3),
        "rows": rows,
    }


def _estimate_row_height(texts: list[tuple[str, int]], min_height: float = 28.0) -> float:
    max_lines = 1
    for text, chars_per_line in texts:
        lines = 0
        for para in str(text or "").splitlines() or [""]:
            # Approximate CJK wide glyphs as 1.8 width units
            width = sum(1.8 if ord(ch) > 127 else 1.0 for ch in para)
            lines += max(1, math.ceil(width / max(8, chars_per_line)))
        max_lines = max(max_lines, lines)
    return max(min_height, max_lines * 16.5 + 10.0)


def _write_workbooks_in_process(
    storyboard_path: Path,
    dialogue_xlsx_path: Path,
    storyboard_payload: dict[str, Any],
    dialogue_rows: list[list[str]],
) -> dict[str, Any]:
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    # 1. Storyboard workbook cloned from canonical template
    if STORYBOARD_TEMPLATE.is_file():
        wb = openpyxl.load_workbook(STORYBOARD_TEMPLATE)
        ws = wb["分镜脚本"] if "分镜脚本" in wb.sheetnames else wb.active
        # Capture template row 5 styles & total row 17 styles before mutating
        data_styles = [
            (copy(ws.cell(5, c).font), copy(ws.cell(5, c).border), copy(ws.cell(5, c).fill),
             copy(ws.cell(5, c).alignment), ws.cell(5, c).number_format)
            for c in range(1, 9)
        ]
        total_styles = [
            (copy(ws.cell(17, c).font), copy(ws.cell(17, c).border), copy(ws.cell(17, c).fill),
             copy(ws.cell(17, c).alignment), ws.cell(17, c).number_format)
            for c in range(1, 9)
        ]
        # Remove merge on A17:F17 before adjusting row count
        for mrange in list(ws.merged_cells.ranges):
            if mrange.min_row == 17:
                ws.unmerge_cells(str(mrange))
        # Clear existing template rows 5..17
        ws.delete_rows(5, 13)
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "分镜脚本"
        ws.merge_cells("A1:H1")
        ws.merge_cells("A2:H2")
        ws.merge_cells("A3:H3")
        for c, h in enumerate(["镜号", "景别", "角度", "摄法", "画面内容", "对白 / 音效", "时长(s)", "备注"], start=1):
            ws.cell(4, c, h)
        data_styles = None
        total_styles = None

    ws["A1"] = (
        f"片名：《{storyboard_payload['episode_title']}》     "
        f"{storyboard_payload['episode']}     {storyboard_payload['scene_summary']}     1 / 1"
    )
    ws["A2"] = (
        f"{storyboard_payload['int_ext']}     "
        f"{storyboard_payload['location']}     {storyboard_payload['time_of_day']}"
    )
    ws["A3"] = (
        f"源片时长口径     正片 {float(storyboard_payload.get('total_start_sec', 0.0)):.3f}–"
        f"{storyboard_payload['total_end_sec']:.3f} s"
    )

    sb_rows = storyboard_payload["rows"]
    start_row = 5
    for idx, row in enumerate(sb_rows):
        r = start_row + idx
        vals = [
            row["shot_code"],
            row["size"],
            row["angle"],
            row["move"],
            row["content"],
            row["dialogue_sfx"],
            float(row["duration_sec"]),
            row["note"],
        ]
        for c, val in enumerate(vals, start=1):
            cell = ws.cell(r, c, val)
            if data_styles is not None:
                font, border, fill, align, num_fmt = data_styles[c - 1]
                cell.font = copy(font)
                cell.border = copy(border)
                cell.fill = copy(fill)
                cell.alignment = Alignment(
                    horizontal=align.horizontal or ("center" if c in (1, 2, 3, 4, 7) else "left"),
                    vertical="center",
                    wrap_text=True,
                )
                cell.number_format = "0.00" if c == 7 else num_fmt
            else:
                cell.alignment = Alignment(
                    horizontal="center" if c in (1, 2, 3, 4, 7) else "left",
                    vertical="center",
                    wrap_text=True,
                )
                if c == 7:
                    cell.number_format = "0.00"
        ws.row_dimensions[r].height = _estimate_row_height([
            (row["content"], 34),
            (row["dialogue_sfx"], 28),
            (row["note"], 24),
        ], min_height=34.0)

    last_data_row = max(start_row, start_row + len(sb_rows) - 1)
    total_row = last_data_row + 1
    ws.merge_cells(start_row=total_row, start_column=1, end_row=total_row, end_column=6)
    ws.cell(total_row, 1, "本场合计")
    formula = f"=SUM(G{start_row}:G{last_data_row})" if sb_rows else 0
    ws.cell(total_row, 7, formula)
    ws.cell(total_row, 8, "")
    if total_styles is not None:
        for c in range(1, 9):
            cell = ws.cell(total_row, c)
            font, border, fill, align, num_fmt = total_styles[c - 1]
            cell.font = copy(font)
            cell.border = copy(border)
            cell.fill = copy(fill)
            cell.alignment = copy(align)
            cell.number_format = "0.00" if c == 7 else num_fmt
    ws.row_dimensions[total_row].height = 24.0

    # Update dropdown validation ranges to exact data span
    for dv in ws.data_validations.dataValidation:
        sq = str(dv.sqref)
        if sq.startswith("B"):
            dv.sqref = f"B{start_row}:B{last_data_row}"
        elif sq.startswith("C"):
            dv.sqref = f"C{start_row}:C{last_data_row}"
        elif sq.startswith("D"):
            dv.sqref = f"D{start_row}:D{last_data_row}"

    ws.print_area = f"A1:H{total_row}"
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0

    sb_buf = io.BytesIO()
    wb.save(sb_buf)
    _atomic_write_bytes(storyboard_path, sb_buf.getvalue())

    # 2. Dialogue 9-column workbook
    dwb = openpyxl.Workbook()
    dws = dwb.active
    dws.title = "台词生成表"
    thin = Side(border_style="thin", color="CFD8DC")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_fill = PatternFill("solid", fgColor="184C52")
    header_font = Font(name="Microsoft YaHei UI", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei UI", size=10, color="162B35")

    col_widths = [18, 16, 24, 14, 24, 28, 30, 24, 24]
    for c, (header, width) in enumerate(zip(DIALOGUE_HEADERS, col_widths), start=1):
        cell = dws.cell(1, c, header)
        cell.font = header_font
        cell.fill = header_fill
        cell.border = border
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        dws.column_dimensions[get_column_letter(c)].width = width
    dws.row_dimensions[1].height = 26.0

    for r_idx, row in enumerate(dialogue_rows, start=2):
        for c_idx, val in enumerate(row, start=1):
            cell = dws.cell(r_idx, c_idx, val)
            cell.font = body_font
            cell.border = border
            cell.alignment = Alignment(
                horizontal="center" if c_idx in (1, 2, 4, 8, 9) else "left",
                vertical="center",
                wrap_text=True,
            )
        dws.row_dimensions[r_idx].height = _estimate_row_height([
            (row[5], 24),
            (row[6], 26),
        ], min_height=26.0)

    dws.freeze_panes = "A2"
    dws.page_setup.orientation = dws.ORIENTATION_LANDSCAPE
    dws.page_setup.paperSize = dws.PAPERSIZE_A4
    dws.sheet_properties.pageSetUpPr.fitToPage = True
    dws.page_setup.fitToWidth = 1
    dws.page_setup.fitToHeight = 0

    dlg_buf = io.BytesIO()
    dwb.save(dlg_buf)
    _atomic_write_bytes(dialogue_xlsx_path, dlg_buf.getvalue())

    return {
        "storyboard_rows": len(sb_rows),
        "storyboard_total_formula": formula,
        "storyboard_total_sec": round(sum(float(r["duration_sec"]) for r in sb_rows), 3),
        "dialogue_rows": len(dialogue_rows),
    }


def _write_workbooks(
    storyboard_path: Path,
    dialogue_xlsx_path: Path,
    storyboard_payload: dict[str, Any],
    dialogue_rows: list[list[str]],
) -> dict[str, Any]:
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        py = _main_python()
        if Path(py).resolve() == Path(sys.executable).resolve():
            raise RuntimeError("缺少 openpyxl，无法生成分镜头脚本与台词生成表 .xlsx")
        payload = {
            "storyboard_path": str(storyboard_path),
            "dialogue_xlsx_path": str(dialogue_xlsx_path),
            "storyboard_payload": storyboard_payload,
            "dialogue_rows": dialogue_rows,
        }
        proc = subprocess.run(
            [py, "-X", "utf8", str(Path(__file__).resolve()), "--xlsx-stdin"],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"子进程生成 Excel 失败（exit={proc.returncode}）：{proc.stderr.strip() or proc.stdout.strip()}")
        return json.loads(proc.stdout)
    return _write_workbooks_in_process(storyboard_path, dialogue_xlsx_path, storyboard_payload, dialogue_rows)


def build_p1_w4(
    paths: EpisodePaths,
    *,
    force: bool = False,
    run_verify_cuts: bool = True,
    runner: Any = None,
) -> dict[str, Any]:
    """Deterministically build all P1-W4 deliverables and self-check record."""
    _check_writable(paths)
    ep = paths.episode
    bible_path = paths.work_dir / "episode_director_bible.json"
    style_path = paths.work_dir / "style_and_cast.json"
    stage_a_path = paths.work_dir / "stage_a_prompts.json"
    audit_path = paths.work_dir / "prompt_visual_audit.json"

    for req_path, label in (
        (bible_path, "episode_director_bible.json"),
        (style_path, "style_and_cast.json"),
        (stage_a_path, "stage_a_prompts.json"),
    ):
        if not req_path.is_file():
            raise ValueError(f"缺少 W2 产物 {label}：{req_path}")

    bible = read_optional(bible_path)
    style_cast = read_optional(style_path)
    stage_a = read_optional(stage_a_path)
    if not isinstance(bible, dict) or not isinstance(style_cast, dict) or not isinstance(stage_a, dict):
        raise ValueError("W2 JSON 文件损坏或格式错误")

    c_path = cuts_path(paths)
    if c_path is None:
        raise ValueError(f"缺少 cuts.csv：{paths.analysis_dir / 'cuts.csv'}")
    cuts = cut_rows(c_path)
    bible_segments = bible.get("segments") or []
    if not isinstance(bible_segments, list) or not bible_segments:
        raise ValueError("episode_director_bible.json 缺少 segments")
    check_cut_alignment(cuts, bible_segments)

    seg_map, ms_map = _load_scene_prompt_docs(paths)
    ordered_segments: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    for bseg in bible_segments:
        sid = str(bseg["segment"])
        if sid not in seg_map:
            raise ValueError(f"W3 提示词缺失段 {sid}")
        ordered_segments.append((bseg, seg_map[sid], ms_map[sid]))

    # Target paths (checked upfront so --force protects all W4 deliverables consistently)
    manifest_path = paths.work_dir / "待生图帧清单.json"
    director_script_path = paths.delivery_dir / f"{ep}_剧本故事梗概与逐镜导演脚本.md"
    video_prompt_path = paths.delivery_dir / f"{ep}_视频提示词.md"
    master_prompt_path = paths.project_dir / "中间文件" / "提示词维护" / "视频提示词" / ep / "当前主稿.md"
    storyboard_path = paths.delivery_dir / f"{ep}_分镜头脚本.xlsx"
    dialogue_xlsx_path = paths.delivery_dir / f"{ep}_台词生成表.xlsx"
    dialogue_csv_path = paths.delivery_dir / f"{ep}_台词生成表.csv"
    subtitle_csv_path = paths.delivery_dir / f"{ep}_字幕时间轴.csv"
    subtitle_srt_path = paths.delivery_dir / f"{ep}_字幕.srt"
    self_check_path = paths.project_dir / "中间文件" / "索引与制作记录" / "脚本自查" / ep / "P1-W4.json"
    all_output_paths = [
        manifest_path,
        director_script_path,
        video_prompt_path,
        master_prompt_path,
        storyboard_path,
        dialogue_xlsx_path,
        dialogue_csv_path,
        subtitle_csv_path,
        subtitle_srt_path,
        self_check_path,
    ]
    existing_outputs = [p for p in all_output_paths if p.is_file()]
    if existing_outputs and not force:
        names = ", ".join(p.name for p in existing_outputs[:5])
        suffix = f" 等 {len(existing_outputs)} 个文件" if len(existing_outputs) > 5 else ""
        raise ValueError(f"W4 交付物已存在（如需覆盖请传 --force）：{names}{suffix}")

    char_lookup, rename_map = _build_character_lookup(bible, style_cast)
    scene_lookup = _build_scene_lookup(bible, style_cast)
    manifest = _assemble_manifest(paths, bible, style_cast, stage_a, ordered_segments, char_lookup, scene_lookup)

    # Guard against divergence from already-merged visual audit if present
    audit_doc = read_optional(audit_path)
    if isinstance(audit_doc, dict) and isinstance(audit_doc.get("units"), dict) and audit_doc.get("passed") is True:
        manifest_ids = {u["unit_id"] for u in manifest["units"]}
        audit_ids = set(audit_doc["units"].keys())
        if manifest_ids != audit_ids:
            raise ValueError(
                f"待生图帧清单单元集合与 prompt_visual_audit.json 不一致："
                f"缺失={sorted(audit_ids - manifest_ids)}，多余={sorted(manifest_ids - audit_ids)}"
            )

    asr_path = _find_asr(paths)
    asr_doc = read_optional(asr_path) if asr_path else None

    video_prompts_md = _render_video_prompts_md(paths, bible, style_cast, ordered_segments)
    director_script_md = _render_director_script_md(paths, bible, style_cast, ordered_segments, char_lookup)
    dialogue_rows = _build_dialogue_rows(ordered_segments, char_lookup, rename_map=rename_map)
    subtitle_rows = _build_subtitle_rows(ordered_segments, asr_doc, rename_map)
    storyboard_payload = _build_storyboard_payload(paths, bible, ordered_segments, cuts)

    write_json_atomic(manifest_path, manifest)
    write_text_atomic(director_script_path, director_script_md)
    write_text_atomic(video_prompt_path, video_prompts_md)
    write_text_atomic(master_prompt_path, video_prompts_md)
    write_text_atomic(dialogue_csv_path, _render_csv_text(DIALOGUE_HEADERS, dialogue_rows))
    write_text_atomic(
        subtitle_csv_path,
        _render_csv_text(
            SUBTITLE_HEADERS,
            [[r["segment"], r["shot"], f"{r['start_sec']:.3f}", f"{r['end_sec']:.3f}", r["内容"]] for r in subtitle_rows],
        ),
    )
    write_text_atomic(subtitle_srt_path, _render_srt_text(subtitle_rows))
    wb_meta = _write_workbooks(storyboard_path, dialogue_xlsx_path, storyboard_payload, dialogue_rows)

    vp_sha = sha256_file(video_prompt_path)
    master_sha = sha256_file(master_prompt_path)
    if vp_sha != master_sha:
        raise RuntimeError("视频提示词与当前主稿.md SHA-256 同步校验失败")

    verify_cuts_result: dict[str, Any] = {"skipped": True}
    if run_verify_cuts:
        shots_json = paths.analysis_dir / "物理切点清单.json"
        if not shots_json.is_file():
            raise ValueError(f"缺少 verify-cuts 必需输入（如需跳过请显式传 --skip-verify-cuts）：{shots_json}")
        if not BATCH_OPS.is_file():
            raise ValueError(f"缺少 verify-cuts 校验脚本：{BATCH_OPS}")
        if True:
            cmd = [
                _main_python(), "-X", "utf8", str(BATCH_OPS), "verify-cuts",
                "--cuts-csv", str(c_path), "--shots-json", str(shots_json),
            ]
            cfr = paths.analysis_dir / "正片母本_CFR.mp4"
            if cfr.is_file():
                cmd += ["--video", str(cfr)]
            raw_shots_w4 = read_optional(shots_json)
            if raw_shots_w4:
                try:
                    norm_shots_w4 = normalize_shots_list(raw_shots_w4)
                except ValueError:
                    norm_shots_w4 = []
                if norm_shots_w4 and float(norm_shots_w4[0]["start_sec"]) > 0.5:
                    cmd += [
                        "--expected-start-sec", f"{float(norm_shots_w4[0]['start_sec']):.3f}",
                        "--expected-end-sec", f"{max(float(s['end_sec']) for s in norm_shots_w4):.3f}",
                    ]
            if bible.get("flow_tier") in ("paid", "free"):
                cmd += ["--flow-tier", str(bible["flow_tier"])]
            exec_fn = runner or (
                lambda argv: subprocess.run(
                    [str(a) for a in argv], cwd=ROOT, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", shell=False,
                )
            )
            proc = exec_fn(cmd)
            if proc.returncode != 0:
                raise RuntimeError(f"verify-cuts 失败（exit={proc.returncode}）：{proc.stderr or proc.stdout}")
            verify_cuts_result = {"skipped": False, "exit_code": 0}

    wave_counts: dict[str, int] = {}
    for u in manifest["units"]:
        key = f"Wave {u['wave']}"
        wave_counts[key] = wave_counts.get(key, 0) + 1

    deliverables = {
        "manifest": str(manifest_path),
        "director_script_md": str(director_script_path),
        "video_prompt_md": str(video_prompt_path),
        "master_prompt_md": str(master_prompt_path),
        "storyboard_xlsx": str(storyboard_path),
        "dialogue_xlsx": str(dialogue_xlsx_path),
        "dialogue_csv": str(dialogue_csv_path),
        "subtitle_csv": str(subtitle_csv_path),
        "subtitle_srt": str(subtitle_srt_path),
    }
    hashes = {name: sha256_file(Path(p)) for name, p in deliverables.items()}
    report = {
        "passed": True,
        "status": "P1_W4_BUILT",
        "episode": ep,
        "generated_at": utc_now_iso(),
        "generator": "ext_collab.p1_w4",
        "unit_count": len(manifest["units"]),
        "wave_counts": wave_counts,
        "master_prompt_sha256": master_sha,
        "master_prompt_sha256_match": vp_sha == master_sha,
        "workbook_check": wb_meta,
        "verify_cuts": verify_cuts_result,
        "deliverables": deliverables,
        "sha256": hashes,
        "self_check_json": str(self_check_path),
    }
    write_json_atomic(self_check_path, report)
    return report


def _cmd_build_w4(args: argparse.Namespace) -> int:
    try:
        paths = resolve_episode_paths(
            episode_dir=args.episode_dir,
            project_dir=args.project_dir,
            episode=args.episode,
            out_dir=args.out_dir,
        )
        _check_writable(paths)
        with episode_locks(paths.work_dir, paths.handoff_dir):
            result = build_p1_w4(
                paths,
                force=bool(args.force),
                run_verify_cuts=not bool(args.skip_verify_cuts),
            )
    except Exception as exc:
        payload = {"passed": False, "code": type(exc).__name__, "reason": str(exc)}
        print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else payload)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    return 0


def register_subcommands(subparsers: argparse._SubParsersAction) -> None:
    from ext_collab.ext_bridge import _add_episode_args

    parser = subparsers.add_parser("build-w4", help="本地零额度确定性生成 P1-W4 全套清单、文稿与三表")
    _add_episode_args(parser)
    parser.add_argument("--force", action="store_true", help="允许覆盖已存在的待生图帧清单与 W4 三表")
    parser.add_argument("--skip-verify-cuts", action="store_true", help="跳过 batch_ops.py verify-cuts 复检")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    parser.set_defaults(func=_cmd_build_w4)


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "--xlsx-stdin":
        raw = json.loads(sys.stdin.read())
        res = _write_workbooks_in_process(
            Path(raw["storyboard_path"]),
            Path(raw["dialogue_xlsx_path"]),
            raw["storyboard_payload"],
            raw["dialogue_rows"],
        )
        print(json.dumps(res, ensure_ascii=False))
        raise SystemExit(0)
    raise SystemExit(2)
