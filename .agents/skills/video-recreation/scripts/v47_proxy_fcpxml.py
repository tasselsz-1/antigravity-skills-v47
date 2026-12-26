#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V4.7 通用 720p/1080p 代理时间线（FCPXML 1.9）生成与严格质检模块
- 纯本地只读既有素材，默认输出至 <work_dir>/720p代理时间线/，与正式 P4A 时间线物理隔离
- 自动扫描 <work_dir>/原始生成视频/segment_XX.mp4：存在则用实拍 MP4（保留 Handles），缺失则按 cuts.csv 用首帧 PNG 占位
- 严禁任何路径引用 原视频段落/
- 自动探测 48kHz 台词 WAV 与配乐 WAV（冷却期未生成完仅记 warnings 不阻断）；音频 duration 严格使用 ROUND_FLOOR 防超限
- 严格遵循 Apple FCPXML 1.9 DTD：<spine> 直接子节点 0 处带 lane；附属音轨严格嵌套在覆盖其入点的父主轨片段内
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import v42_fcpxml_and_master_qc as v42  # noqa: E402

TARGET_FPS = 24
DEN = TARGET_FPS * 100  # 2400


def normalize_episode_name(ep: str) -> str:
    raw = str(ep or "").strip()
    m = re.search(r"(\d+)", raw)
    if not m:
        return raw or "第01集"
    return f"第{int(m.group(1)):02d}集"


def resolve_timeline_dimensions(timeline_res: str, aspect_ratio: str) -> tuple[int, int]:
    res_norm = str(timeline_res or "720p").strip().lower()
    ar = v42.normalize_aspect_ratio(aspect_ratio)
    if res_norm == "1080p":
        return (1080, 1920) if ar == "9:16" else (1920, 1080)
    if res_norm == "720p":
        return (720, 1280) if ar == "9:16" else (1280, 720)
    raise ValueError(f"Unsupported timeline_res={timeline_res!r}; expected '720p' or '1080p'")


def sec_to_frames(sec: float | Decimal | str) -> int:
    s_dec = max(Decimal("0"), Decimal(str(sec or 0)))
    return int((s_dec * Decimal(TARGET_FPS)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def sec_to_frames_floor(sec: float | Decimal | str) -> int:
    s_dec = max(Decimal("0"), Decimal(str(sec or 0)))
    return int((s_dec * Decimal(TARGET_FPS)).quantize(Decimal("1"), rounding=ROUND_FLOOR))


def frames_to_rat(frames: int) -> str:
    return "0s" if frames == 0 else f"{frames * 100}/{DEN}s"


def frames_to_rat_nonzero(frames: int) -> str:
    return f"{frames * 100}/{DEN}s"


def frames_to_tc(frames: int) -> str:
    total_s, ff = divmod(max(0, frames), TARGET_FPS)
    mm, ss = divmod(total_s, 60)
    return f"{mm:02d}:{ss:02d}.{ff:02d}"


def to_fcpxml_file_uri(path: Path, raw_utf8: bool = False) -> str:
    resolved = path.resolve()
    if raw_utf8:
        norm = str(resolved).replace("\\", "/")
        if not norm.startswith("/"):
            norm = "/" + norm
        return "file://localhost" + norm
    uri = resolved.as_uri()
    if uri.startswith("file:///"):
        return "file://localhost/" + uri[len("file:///"):]
    return uri


def decode_file_uri(uri: str) -> Path:
    parsed = urllib.parse.urlparse(uri)
    raw = urllib.parse.unquote(parsed.path)
    if len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
        raw = raw[1:]
    return Path(raw)


def ffprobe_media(path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries",
        "format=duration:stream=index,codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,duration,nb_frames,sample_rate,channels",
        "-of", "json", str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
    data = json.loads(res.stdout or "{}")
    streams = data.get("streams") or []
    vs = next((s for s in streams if s.get("codec_type") == "video"), None)
    aus = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt_dur = float((data.get("format") or {}).get("duration") or 0.0)
    v_dur = float(vs.get("duration") or fmt_dur) if vs else 0.0
    v_frames = int(vs.get("nb_frames") or 0) if (vs and str(vs.get("nb_frames") or "").isdigit()) else 0
    if vs and v_frames <= 0 and v_dur > 0:
        v_frames = sec_to_frames(v_dur)
    a_dur = float(aus.get("duration") or fmt_dur) if aus else 0.0
    return {
        "has_video": vs is not None,
        "has_audio": aus is not None,
        "width": int(vs.get("width") or 0) if vs else 0,
        "height": int(vs.get("height") or 0) if vs else 0,
        "video_dur": v_dur,
        "video_frames": v_frames,
        "audio_dur": a_dur,
        "format_dur": fmt_dur,
        "sample_rate": int(aus.get("sample_rate") or 0) if aus else 0,
        "channels": int(aus.get("channels") or 0) if aus else 0,
        "audio_codec": aus.get("codec_name") if aus else None,
    }


def _find_cuts_csv(project_root: Path, work_dir: Path, ep_dir: Path, ep: str) -> Path:
    cands = (
        work_dir / "cuts.csv",
        project_root / "中间文件" / "原片分析" / ep / "cuts.csv",
        ep_dir / "cuts.csv",
    )
    for c in cands:
        if c.is_file() and c.stat().st_size > 0:
            return c
    raise FileNotFoundError(f"未找到有效 cuts.csv（已搜索: {', '.join(str(x) for x in cands)}）")


def load_cuts_data(
    cuts_csv: Path,
    selected_segments: set[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], dict[str, Any], dict[str, Any]]:
    rows = list(csv.DictReader(cuts_csv.open("r", encoding="utf-8-sig")))
    seg_groups: dict[str, list[dict[str, Any]]] = {}
    shot_pairs: list[tuple[str, float]] = []
    for r in rows:
        sg = str(r.get("segment") or "").strip()
        sh = str(r.get("shot") or "").strip() or "镜头01"
        if not sg:
            continue
        if selected_segments is not None and sg not in selected_segments:
            continue
        dur = float(r.get("duration_sec") or 0.0)
        if dur <= 0:
            dur = max(0.04, float(r.get("end_sec") or 0.0) - float(r.get("start_sec") or 0.0))
        seg_groups.setdefault(sg, []).append({
            "segment": sg,
            "shot": sh,
            "start_sec": float(r.get("start_sec") or 0.0),
            "end_sec": float(r.get("end_sec") or 0.0),
            "duration_sec": dur,
            "scene": str(r.get("scene") or "").strip(),
        })
        shot_pairs.append((f"{sg}_{sh}", dur))
    if not seg_groups:
        raise RuntimeError(f"cuts.csv 未解析到任何有效分段: {cuts_csv}")
    seg_pairs = [(sg, sum(x["duration_sec"] for x in items)) for sg, items in seg_groups.items()]
    seg_tbl = v42.build_timeline_cutpoint_table_v42(seg_pairs, target_fps=TARGET_FPS)
    shot_tbl = v42.build_timeline_cutpoint_table_v42(shot_pairs, target_fps=TARGET_FPS)
    return rows, seg_groups, seg_tbl, shot_tbl


def _seg_num(sg: str) -> int:
    m = re.search(r"(\d+)", str(sg or ""))
    return int(m.group(1)) if m else 0


def _resolve_first_frame_png(kf_dir: Path, sg: str, sh: str) -> Path:
    direct = kf_dir / f"{sg}_{sh}_首帧.png"
    if direct.is_file() and direct.stat().st_size > 0:
        return direct
    for cand in sorted(kf_dir.glob(f"{sg}_{sh}*首帧*.png")):
        if cand.is_file() and cand.stat().st_size > 0:
            return cand
    if sh == "镜头01":
        for cand in sorted(kf_dir.glob(f"{sg}_*首帧*.png")):
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
    raise FileNotFoundError(f"缺失静态分镜图: {direct}")


def _lane_free(intervals: list[tuple[int, int]], start_f: int, end_f: int) -> bool:
    return all(end_f <= s or start_f >= e for s, e in intervals)


def _discover_audio_sources(
    ep: str,
    ep_dir: Path,
    work_dir: Path,
    seg_tbl: dict[str, Any],
    timeline_total_frames: int,
    find_parent_item: Any,
    warnings: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    # 1. 字幕时间轴（可选元数据补充）
    subtitle_rows: list[dict[str, Any]] = []
    sub_csv = next(
        (p for p in (ep_dir / f"{ep}_字幕时间轴.csv", work_dir / f"{ep}_字幕时间轴.csv") if p.is_file() and p.stat().st_size > 0),
        None,
    )
    if sub_csv is not None:
        try:
            subtitle_rows = list(csv.DictReader(sub_csv.open("r", encoding="utf-8-sig")))
        except Exception as exc:
            warnings.append(f"字幕时间轴读取失败（已忽略，不影响代理时间线）: {sub_csv.name} ({exc})")
    else:
        warnings.append(f"未找到 {ep}_字幕时间轴.csv（若处于冷却期可忽略，台词轨仍正常挂载）")

    # 2. 台词 WAV 探测与挂载
    dialogue_mounts: list[dict[str, Any]] = []
    dlg_dir = next((d for d in (ep_dir / "台词音频", work_dir / "台词音频") if d.is_dir()), ep_dir / "台词音频")
    dlg_manifest = dlg_dir / "台词音频清单.json"
    dlg_lane_intervals: dict[str, list[tuple[int, int]]] = {}
    if not dlg_manifest.is_file() or dlg_manifest.stat().st_size == 0:
        warnings.append("台词音频清单.json 尚未生成（冷却期未完成），本次代理时间线跳过台词轨挂载")
    else:
        try:
            dlg_doc = json.loads(dlg_manifest.read_text(encoding="utf-8-sig"))
            dlg_records = dlg_doc.get("dialogue_records") or dlg_doc.get("records") or []
        except Exception as exc:
            warnings.append(f"台词音频清单.json 解析失败（已跳过台词轨）: {exc}")
            dlg_records = []

        for idx, rec in enumerate(dlg_records, 1):
            sg = str(rec.get("segment") or "").strip()
            fn = str(rec.get("file_name") or "").strip()
            strat = str(rec.get("channel_strategy") or rec.get("strategy") or "").strip().lower()
            if (
                not sg
                or not fn
                or fn.upper() in ("SKIP_JIMENG_NATIVE", "SKIP_FLOW_OMNI_NATIVE")
                or rec.get("skip_native_audio")
                or rec.get("skip_jimeng")
                or rec.get("skip_omni_native")
                or any(k in strat for k in ("即梦原生直出", "skip_flow_omni_native", "omni原生直出", "flow_omni原生直出"))
            ):
                continue
            if sg not in seg_tbl["by_segment"]:
                continue
            wav_path = dlg_dir / fn
            if not wav_path.is_file() or wav_path.stat().st_size == 0:
                raw_wp = str(rec.get("wav_path") or "").strip()
                if raw_wp and Path(raw_wp).is_file() and Path(raw_wp).stat().st_size > 0:
                    wav_path = Path(raw_wp)
                else:
                    warnings.append(f"台词音频尚未就绪，已跳过: {fn}")
                    continue
            wmeta = ffprobe_media(wav_path)
            wav_dur_sec = float(wmeta["audio_dur"] or rec.get("actual_duration_sec") or 0.0)
            if wav_dur_sec <= 0:
                warnings.append(f"台词音频时长无效，已跳过: {wav_path.name}")
                continue
            if wmeta["sample_rate"] and wmeta["sample_rate"] != 48000:
                warnings.append(f"台词音频非 48kHz ({wmeta['sample_rate']}Hz): {wav_path.name}")

            seg_info = seg_tbl["by_segment"][sg]
            abs_start_f = int(seg_info["start_frame"]) + sec_to_frames(float(rec.get("start_in_seg_sec") or 0.0))
            if abs_start_f < 0 or abs_start_f >= timeline_total_frames:
                warnings.append(f"台词入点帧越界，已跳过: {wav_path.name} ({abs_start_f}f)")
                continue
            max_wav_frames = max(1, sec_to_frames_floor(wav_dur_sec))
            dur_f = min(max_wav_frames, max(1, timeline_total_frames - abs_start_f))
            if dur_f / float(TARGET_FPS) > wav_dur_sec + 1e-9:
                raise AssertionError(f"台词 {wav_path.name} 帧时长 {dur_f / TARGET_FPS:.6f}s 超出实测 {wav_dur_sec:.6f}s")

            parent_it = find_parent_item(abs_start_f)
            local_f = abs_start_f - parent_it["start_frame"]
            lane_str = "1"
            if not _lane_free(dlg_lane_intervals.get("1", []), abs_start_f, abs_start_f + dur_f):
                lane_str = "2"
                warnings.append(f"台词 {wav_path.name} 与 lane=1 时窗重叠，已自动分流至 lane=2")
            dlg_lane_intervals.setdefault(lane_str, []).append((abs_start_f, abs_start_f + dur_f))

            abs_start_sec = abs_start_f / float(TARGET_FPS)
            sub_match = next(
                (sr for sr in subtitle_rows if str(sr.get("segment") or "").strip() == sg and abs(float(sr.get("start_sec") or -999) - abs_start_sec) < 0.15),
                None,
            )
            is_os = "_心声" in wav_path.stem or "心声" in str(rec.get("voice_mode") or "")
            mount_info = {
                "kind": "dialogue",
                "res_id": f"r_dlg_{idx:02d}",
                "name": wav_path.stem,
                "segment": sg,
                "speaker": str(rec.get("speaker") or ""),
                "lane": lane_str,
                "audioRole": "dialogue.OS_Track" if is_os else "dialogue.Dialogue_Track",
                "parent_name": parent_it["name"],
                "parent_kind": parent_it["kind"],
                "parent_abs_start_frame": parent_it["start_frame"],
                "parent_duration_frames": parent_it["duration_frames"],
                "child_local_offset_frames": local_f,
                "abs_start_frame": abs_start_f,
                "duration_frames": dur_f,
                "abs_end_frame": abs_start_f + dur_f,
                "asset_frames": max_wav_frames,
                "abs_start_sec": round(abs_start_sec, 4),
                "wav_dur_sec": round(wav_dur_sec, 6),
                "clip_dur_sec": round(dur_f / float(TARGET_FPS), 6),
                "channels": max(1, wmeta["channels"] or 1),
                "sample_rate": wmeta["sample_rate"] or 48000,
                "sub_text": str(sub_match.get("内容") or "") if sub_match else "",
                "file": str(wav_path),
                "wav_path": wav_path,
            }
            parent_it["children"].append(mount_info)
            dialogue_mounts.append(mount_info)

    # 3. 配乐 WAV 探测与挂载（有清单按真实 Cue 起始段交替 -1/-2；无清单时温和回退）
    music_mounts: list[dict[str, Any]] = []
    mus_dir = next((d for d in (ep_dir / "配乐", work_dir / "配乐") if d.is_dir()), ep_dir / "配乐")
    mus_manifest = mus_dir / "配乐清单.json"
    mus_lane_intervals: dict[str, list[tuple[int, int]]] = {}

    def _pick_music_lane(idx_one: int, st_f: int, ed_f: int) -> str:
        pref = "-1" if (idx_one % 2 == 1) else "-2"
        alt = "-2" if pref == "-1" else "-1"
        for cand_lane in (pref, alt, "-3", "-4"):
            if _lane_free(mus_lane_intervals.get(cand_lane, []), st_f, ed_f):
                mus_lane_intervals.setdefault(cand_lane, []).append((st_f, ed_f))
                return cand_lane
        mus_lane_intervals.setdefault(pref, []).append((st_f, ed_f))
        return pref

    if mus_manifest.is_file() and mus_manifest.stat().st_size > 0:
        try:
            mus_doc = json.loads(mus_manifest.read_text(encoding="utf-8-sig"))
            tracks = mus_doc.get("tracks") or []
        except Exception as exc:
            warnings.append(f"配乐清单.json 解析失败（已回退探测目录 WAV）: {exc}")
            tracks = []
        for idx, tr in enumerate(tracks, 1):
            segs_raw = str(tr.get("segments") or tr.get("start_segment") or "").strip()
            m_seg = re.search(r"(segment_\d+)", segs_raw)
            first_seg = m_seg.group(1) if m_seg else segs_raw.split("-")[0].strip()
            if first_seg not in seg_tbl["by_segment"]:
                continue
            wav_path = mus_dir / str(tr.get("filename") or "")
            if not wav_path.is_file() or wav_path.stat().st_size == 0:
                warnings.append(f"配乐文件尚未就绪，已跳过: {tr.get('filename')}")
                continue
            mmeta = ffprobe_media(wav_path)
            wav_dur_sec = float(mmeta["audio_dur"] or tr.get("duration_sec") or 0.0)
            if wav_dur_sec <= 0:
                warnings.append(f"配乐时长无效，已跳过: {wav_path.name}")
                continue
            abs_start_f = int(seg_tbl["by_segment"][first_seg]["start_frame"])
            raw_wav_f = max(1, sec_to_frames_floor(wav_dur_sec))
            mount_dur_f = min(raw_wav_f, timeline_total_frames - abs_start_f)
            if mount_dur_f <= 0:
                continue
            if mount_dur_f / float(TARGET_FPS) > wav_dur_sec + 1e-9:
                raise AssertionError(f"配乐 {wav_path.name} 帧时长 {mount_dur_f / TARGET_FPS:.6f}s 超出实测 {wav_dur_sec:.6f}s")
            parent_it = find_parent_item(abs_start_f)
            local_f = abs_start_f - parent_it["start_frame"]
            lane_str = _pick_music_lane(idx, abs_start_f, abs_start_f + mount_dur_f)
            mount_info = {
                "kind": "music",
                "cue_id": str(tr.get("cue_id") or f"Cue{idx}"),
                "res_id": f"r_bgm_{idx:02d}",
                "name": wav_path.stem,
                "start_segment": first_seg,
                "segments": segs_raw,
                "lane": lane_str,
                "audioRole": "music.MusicFX_Track",
                "parent_name": parent_it["name"],
                "parent_kind": parent_it["kind"],
                "parent_abs_start_frame": parent_it["start_frame"],
                "parent_duration_frames": parent_it["duration_frames"],
                "child_local_offset_frames": local_f,
                "abs_start_frame": abs_start_f,
                "duration_frames": mount_dur_f,
                "abs_end_frame": abs_start_f + mount_dur_f,
                "asset_frames": raw_wav_f,
                "wav_dur_sec": round(wav_dur_sec, 6),
                "clip_dur_sec": round(mount_dur_f / float(TARGET_FPS), 6),
                "channels": max(1, mmeta["channels"] or 2),
                "sample_rate": mmeta["sample_rate"] or 48000,
                "trimmed_to_timeline_end": mount_dur_f < raw_wav_f,
                "file": str(wav_path),
                "wav_path": wav_path,
            }
            parent_it["children"].append(mount_info)
            music_mounts.append(mount_info)
    else:
        fallback_wavs = sorted(p for p in mus_dir.glob("*.wav") if p.is_file() and p.stat().st_size > 0) if mus_dir.is_dir() else []
        if not fallback_wavs:
            warnings.append("配乐清单.json 与配乐 WAV 均尚未生成（冷却期未完成），本次代理时间线跳过配乐轨挂载")
        else:
            warnings.append("未找到 配乐清单.json，已温和回退按文件名顺序依次挂载现有配乐 WAV")
            cursor_f = 0
            for idx, wav_path in enumerate(fallback_wavs, 1):
                if cursor_f >= timeline_total_frames:
                    break
                mmeta = ffprobe_media(wav_path)
                wav_dur_sec = float(mmeta["audio_dur"] or 0.0)
                if wav_dur_sec <= 0:
                    continue
                raw_wav_f = max(1, sec_to_frames_floor(wav_dur_sec))
                mount_dur_f = min(raw_wav_f, timeline_total_frames - cursor_f)
                if mount_dur_f <= 0:
                    break
                parent_it = find_parent_item(cursor_f)
                local_f = cursor_f - parent_it["start_frame"]
                lane_str = _pick_music_lane(idx, cursor_f, cursor_f + mount_dur_f)
                mount_info = {
                    "kind": "music",
                    "cue_id": f"FallbackCue{idx}",
                    "res_id": f"r_bgm_{idx:02d}",
                    "name": wav_path.stem,
                    "start_segment": parent_it["segment"],
                    "segments": parent_it["segment"],
                    "lane": lane_str,
                    "audioRole": "music.MusicFX_Track",
                    "parent_name": parent_it["name"],
                    "parent_kind": parent_it["kind"],
                    "parent_abs_start_frame": parent_it["start_frame"],
                    "parent_duration_frames": parent_it["duration_frames"],
                    "child_local_offset_frames": local_f,
                    "abs_start_frame": cursor_f,
                    "duration_frames": mount_dur_f,
                    "abs_end_frame": cursor_f + mount_dur_f,
                    "asset_frames": raw_wav_f,
                    "wav_dur_sec": round(wav_dur_sec, 6),
                    "clip_dur_sec": round(mount_dur_f / float(TARGET_FPS), 6),
                    "channels": max(1, mmeta["channels"] or 2),
                    "sample_rate": mmeta["sample_rate"] or 48000,
                    "trimmed_to_timeline_end": mount_dur_f < raw_wav_f,
                    "file": str(wav_path),
                    "wav_path": wav_path,
                }
                parent_it["children"].append(mount_info)
                music_mounts.append(mount_info)
                cursor_f += mount_dur_f

    return dialogue_mounts, music_mounts


def build_single_proxy_fcpxml(
    out_path: Path,
    project_root: Path,
    ep: str,
    ep_dir: Path,
    work_dir: Path,
    timeline_name: str,
    timeline_width: int,
    timeline_height: int,
    seg_groups: dict[str, list[dict[str, Any]]],
    seg_tbl: dict[str, Any],
    shot_tbl: dict[str, Any],
    warnings: list[str],
    raw_utf8_uri: bool = False,
) -> dict[str, Any]:
    raw_vid_dir = work_dir / "原始生成视频"
    kf_dir = ep_dir / "首尾及关键帧"

    fcpxml = ET.Element("fcpxml", version="1.9")
    resources = ET.SubElement(fcpxml, "resources")
    ET.SubElement(
        resources, "format",
        id="r1",
        name=f"FFVideoFormat{timeline_width}x{timeline_height}p{TARGET_FPS}",
        frameDuration=f"100/{DEN}s",
        width=str(timeline_width),
        height=str(timeline_height),
    )

    still_formats_undef: dict[tuple[int, int], str] = {}
    still_formats_24p: dict[tuple[int, int], str] = {}

    def get_still_format_undef(w: int, h: int) -> str:
        key = (w, h)
        if key not in still_formats_undef:
            fid = f"r_still_{w}x{h}"
            still_formats_undef[key] = fid
            ET.SubElement(
                resources, "format",
                id=fid,
                name="FFVideoFormatRateUndefined",
                width=str(w),
                height=str(h),
            )
        return still_formats_undef[key]

    def get_still_format_24p(w: int, h: int) -> str:
        key = (w, h)
        if key not in still_formats_24p:
            fid = f"r_still_{w}x{h}_24p"
            still_formats_24p[key] = fid
            ET.SubElement(
                resources, "format",
                id=fid,
                name=f"FFVideoFormat{w}x{h}p{TARGET_FPS}",
                frameDuration=f"100/{DEN}s",
                width=str(w),
                height=str(h),
            )
        return still_formats_24p[key]

    primary_items: list[dict[str, Any]] = []
    timeline_total_frames = 0

    for idx_sg, (sg, shots) in enumerate(seg_groups.items(), 1):
        seg_n = _seg_num(sg) or idx_sg
        seg_cut = seg_tbl["by_segment"][sg]
        seg_start_f = int(seg_cut["start_frame"])
        seg_end_f = int(seg_cut["end_frame"])
        seg_dur_f = int(seg_cut["duration_frames"])
        timeline_total_frames = max(timeline_total_frames, seg_end_f)

        mp4_path = raw_vid_dir / f"{sg}.mp4"
        if mp4_path.is_file() and mp4_path.stat().st_size > 0:
            meta = ffprobe_media(mp4_path)
            if not meta["has_video"] or meta["video_frames"] < seg_dur_f:
                raise RuntimeError(f"{mp4_path} 视频流帧数不足: {meta['video_frames']} < {seg_dur_f}")
            primary_items.append({
                "kind": "mp4",
                "segment": sg,
                "seg_num": seg_n,
                "name": sg,
                "res_id": f"r_seg_{seg_n:02d}",
                "start_frame": seg_start_f,
                "duration_frames": seg_dur_f,
                "end_frame": seg_end_f,
                "asset_frames": max(meta["video_frames"], seg_dur_f),
                "has_audio": meta["has_audio"],
                "channels": max(1, meta["channels"] or 2),
                "sample_rate": meta["sample_rate"] or 48000,
                "file": mp4_path,
                "children": [],
            })
        else:
            for sh_info in shots:
                sh = sh_info["shot"]
                shot_key = f"{sg}_{sh}"
                sh_cut = shot_tbl["by_segment"][shot_key]
                sh_start_f = int(sh_cut["start_frame"])
                sh_dur_f = int(sh_cut["duration_frames"])
                sh_end_f = int(sh_cut["end_frame"])
                png_path = _resolve_first_frame_png(kf_dir, sg, sh)
                with Image.open(png_path) as im:
                    pw, ph = im.size
                sh_tag = re.sub(r"[^A-Za-z0-9_]", "", sh.replace("镜头", "")) or "01"
                primary_items.append({
                    "kind": "png",
                    "segment": sg,
                    "shot": sh,
                    "seg_num": seg_n,
                    "name": shot_key,
                    "res_id": f"r_img_{seg_n:02d}_{sh_tag}",
                    "start_frame": sh_start_f,
                    "duration_frames": sh_dur_f,
                    "end_frame": sh_end_f,
                    "width": pw,
                    "height": ph,
                    "has_audio": False,
                    "file": png_path,
                    "children": [],
                })

    def find_parent_item(abs_f: int) -> dict[str, Any]:
        for it in primary_items:
            if it["start_frame"] <= abs_f < it["end_frame"]:
                return it
        raise RuntimeError(f"找不到覆盖帧 {abs_f} 的主轨父片段")

    dialogue_mounts, music_mounts = _discover_audio_sources(
        ep=ep,
        ep_dir=ep_dir,
        work_dir=work_dir,
        seg_tbl=seg_tbl,
        timeline_total_frames=timeline_total_frames,
        find_parent_item=find_parent_item,
        warnings=warnings,
    )

    mp4_count = 0
    png_video_count = 0
    png_host_assetclip_count = 0

    for item in primary_items:
        if "原视频段落" in str(item["file"]):
            raise AssertionError(f"硬拦截：禁止代理时间线引用 原视频段落 路径 -> {item['file']}")
        if item["kind"] == "mp4":
            attrs: dict[str, str] = {
                "id": item["res_id"],
                "name": item["name"],
                "start": "0s",
                "duration": frames_to_rat_nonzero(item["asset_frames"]),
                "hasVideo": "1",
                "format": "r1",
            }
            if item["has_audio"]:
                attrs.update({
                    "hasAudio": "1",
                    "audioSources": "1",
                    "audioChannels": str(item["channels"]),
                    "audioRate": str(item["sample_rate"]),
                })
            asset_el = ET.SubElement(resources, "asset", **attrs)
            ET.SubElement(asset_el, "media-rep", kind="original-media", src=to_fcpxml_file_uri(item["file"], raw_utf8_uri))
            mp4_count += 1
        else:
            if item["children"]:
                fmt_id = get_still_format_24p(item["width"], item["height"])
                item["still_format_id"] = fmt_id
                asset_el = ET.SubElement(
                    resources, "asset",
                    id=item["res_id"],
                    name=item["file"].stem,
                    start="0s",
                    duration=frames_to_rat_nonzero(item["duration_frames"]),
                    hasVideo="1",
                    hasAudio="0",
                    format=fmt_id,
                )
                ET.SubElement(asset_el, "media-rep", kind="original-media", src=to_fcpxml_file_uri(item["file"], raw_utf8_uri))
                png_host_assetclip_count += 1
            else:
                fmt_id = get_still_format_undef(item["width"], item["height"])
                item["still_format_id"] = fmt_id
                asset_el = ET.SubElement(
                    resources, "asset",
                    id=item["res_id"],
                    name=item["file"].stem,
                    start="0s",
                    duration="0s",
                    hasVideo="1",
                    format=fmt_id,
                )
                ET.SubElement(asset_el, "media-rep", kind="original-media", src=to_fcpxml_file_uri(item["file"], raw_utf8_uri))
                png_video_count += 1

    for dm in dialogue_mounts:
        asset_el = ET.SubElement(
            resources, "asset",
            id=dm["res_id"],
            name=dm["name"],
            start="0s",
            duration=frames_to_rat_nonzero(dm["asset_frames"]),
            hasVideo="0",
            hasAudio="1",
            audioSources="1",
            audioChannels=str(dm["channels"]),
            audioRate=str(dm["sample_rate"]),
        )
        ET.SubElement(asset_el, "media-rep", kind="original-media", src=to_fcpxml_file_uri(dm["wav_path"], raw_utf8_uri))

    for mm in music_mounts:
        asset_el = ET.SubElement(
            resources, "asset",
            id=mm["res_id"],
            name=mm["name"],
            start="0s",
            duration=frames_to_rat_nonzero(mm["asset_frames"]),
            hasVideo="0",
            hasAudio="1",
            audioSources="1",
            audioChannels=str(mm["channels"]),
            audioRate=str(mm["sample_rate"]),
        )
        ET.SubElement(asset_el, "media-rep", kind="original-media", src=to_fcpxml_file_uri(mm["wav_path"], raw_utf8_uri))

    library = ET.SubElement(fcpxml, "library")
    event = ET.SubElement(library, "event", name=f"{project_root.name}_{ep}_代理时间线")
    proj = ET.SubElement(event, "project", name=timeline_name)
    seq = ET.SubElement(
        proj, "sequence",
        format="r1",
        duration=frames_to_rat_nonzero(timeline_total_frames),
        tcStart="0s",
        tcFormat="NDF",
        audioLayout="stereo",
        audioRate="48k",
    )
    spine = ET.SubElement(seq, "spine")

    for item in primary_items:
        off_rat = frames_to_rat_nonzero(item["start_frame"])
        dur_rat = frames_to_rat_nonzero(item["duration_frames"])
        if item["kind"] == "mp4":
            parent_el = ET.SubElement(
                spine, "asset-clip",
                name=item["name"],
                ref=item["res_id"],
                offset=off_rat,
                duration=dur_rat,
                start="0s",
                format="r1",
            )
        elif item["children"]:
            parent_el = ET.SubElement(
                spine, "asset-clip",
                name=item["name"],
                ref=item["res_id"],
                offset=off_rat,
                duration=dur_rat,
                start="0s",
                format=item["still_format_id"],
                srcEnable="video",
            )
        else:
            parent_el = ET.SubElement(
                spine, "video",
                ref=item["res_id"],
                offset=off_rat,
                name=item["name"],
                start="0s",
                duration=dur_rat,
            )

        for ch in item["children"]:
            ET.SubElement(
                parent_el, "asset-clip",
                name=ch["name"],
                ref=ch["res_id"],
                lane=ch["lane"],
                offset=frames_to_rat(ch["child_local_offset_frames"]),
                duration=frames_to_rat_nonzero(ch["duration_frames"]),
                start="0s",
                audioRole=ch["audioRole"],
            )

    ET.indent(fcpxml, space="  ")
    xml_bytes = b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + ET.tostring(fcpxml, encoding="utf-8")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(xml_bytes)

    for d in dialogue_mounts:
        d.pop("wav_path", None)
    for m in music_mounts:
        m.pop("wav_path", None)

    return {
        "fcpxml_path": str(out_path),
        "timeline_name": timeline_name,
        "timeline_width": timeline_width,
        "timeline_height": timeline_height,
        "total_frames": timeline_total_frames,
        "total_duration_sec": round(timeline_total_frames / float(TARGET_FPS), 6),
        "total_timecode": frames_to_tc(timeline_total_frames),
        "mp4_clips": mp4_count,
        "png_still_video_clips": png_video_count,
        "png_still_host_assetclips": png_host_assetclip_count,
        "dialogue_mounts": dialogue_mounts,
        "music_mounts": music_mounts,
    }


def validate_fcpxml_file(fcpxml_path: Path, expected_total_frames: int) -> dict[str, Any]:
    raw_text = fcpxml_path.read_text(encoding="utf-8")
    raw_bytes = fcpxml_path.read_bytes()

    banned_hits = raw_text.count("原视频段落")
    dtd_res = v42.validate_fcpxml_1_9_dtd(raw_bytes)

    root = ET.fromstring(raw_bytes)
    assert root.tag == "fcpxml" and root.get("version") == "1.9"
    resources = root.find("resources")
    seq = root.find("./library/event/project/sequence")
    spine = seq.find("spine") if seq is not None else None
    assert resources is not None and seq is not None and spine is not None

    res_ids: set[str] = set()
    asset_map: dict[str, ET.Element] = {}
    uri_checks: list[dict[str, Any]] = []
    missing_files: list[str] = []
    for el in resources:
        eid = el.get("id")
        if eid:
            if eid in res_ids:
                raise AssertionError(f"Duplicate resource id: {eid}")
            res_ids.add(eid)
            if el.tag == "asset":
                asset_map[eid] = el
        for mrep in el.findall("media-rep"):
            src = mrep.get("src") or ""
            if not src.startswith("file://"):
                raise AssertionError(f"Non-file URI: {src}")
            p = decode_file_uri(src)
            exists = p.is_file()
            size = p.stat().st_size if exists else 0
            if not exists or size <= 0:
                missing_files.append(str(p))
            uri_checks.append({"src": src, "path": str(p), "exists": exists, "size": size})

    def parse_frames_exact(rat: str | None) -> int:
        s = str(rat or "").strip()
        if s == "0s":
            return 0
        if not s.endswith(f"/{DEN}s"):
            raise AssertionError(f"非 24fps 标准有理数: {s}")
        num = int(s[:-len(f"/{DEN}s")])
        if num % 100 != 0:
            raise AssertionError(f"非整帧 (100/{DEN}s 倍数): {s}")
        return num // 100

    spine_direct_lane_children = 0
    cursor = 0
    primary_count = 0
    lanes: dict[str, list[tuple[int, int, str]]] = {}
    nested_audio_records: list[dict[str, Any]] = []
    local_offset_errors: list[str] = []
    media_extent_errors: list[str] = []

    for ch in list(spine):
        ref = ch.get("ref")
        if ref and ref not in res_ids:
            raise AssertionError(f"Dangling ref={ref}")
        if ch.get("lane") is not None:
            spine_direct_lane_children += 1
        off_f = parse_frames_exact(ch.get("offset"))
        st_f = parse_frames_exact(ch.get("start") or "0s")
        dur_f = parse_frames_exact(ch.get("duration"))
        if dur_f <= 0:
            raise AssertionError(f"Zero/negative duration on {ch.tag} {ch.get('name')}")
        if off_f != cursor:
            raise AssertionError(f"Spine 间隙或重叠于 {ch.get('name')}: expected offset={cursor}f, got {off_f}f")
        cursor += dur_f
        primary_count += 1

        for sub in list(ch):
            sub_ref = sub.get("ref")
            if sub_ref and sub_ref not in res_ids:
                raise AssertionError(f"Dangling nested ref={sub_ref}")
            sub_lane = sub.get("lane")
            if sub_lane is None:
                local_offset_errors.append(f"Nested child {sub.get('name')} under {ch.get('name')} missing lane")
                continue
            sub_local_f = parse_frames_exact(sub.get("offset"))
            sub_dur_f = parse_frames_exact(sub.get("duration"))
            if sub_dur_f <= 0:
                raise AssertionError(f"Zero/negative nested duration on {sub.get('name')}")
            rel_local = sub_local_f - st_f
            if not (0 <= rel_local < dur_f):
                local_offset_errors.append(
                    f"{sub.get('name')} under {ch.get('name')}: rel_local={rel_local}f out of [0, {dur_f})"
                )
            abs_start_f = off_f + rel_local
            abs_end_f = abs_start_f + sub_dur_f
            lanes.setdefault(sub_lane, []).append((abs_start_f, abs_end_f, str(sub.get("name"))))

            a_el = asset_map.get(sub_ref or "")
            if a_el is not None:
                a_dur_f = parse_frames_exact(a_el.get("duration"))
                if sub_dur_f > a_dur_f:
                    media_extent_errors.append(f"{sub.get('name')}: clip_frames {sub_dur_f} > asset_frames {a_dur_f}")
                mrep = a_el.find("media-rep")
                if mrep is not None:
                    wav_p = decode_file_uri(mrep.get("src") or "")
                    wmeta = ffprobe_media(wav_p)
                    clip_sec = sub_dur_f / float(TARGET_FPS)
                    if clip_sec > wmeta["audio_dur"] + 1e-9:
                        media_extent_errors.append(
                            f"{sub.get('name')}: clip_sec={clip_sec:.6f}s > ffprobe_audio_dur={wmeta['audio_dur']:.6f}s"
                        )

            nested_audio_records.append({
                "name": str(sub.get("name")),
                "lane": sub_lane,
                "audioRole": str(sub.get("audioRole") or ""),
                "parent_name": str(ch.get("name")),
                "parent_tag": ch.tag,
                "parent_abs_start_f": off_f,
                "parent_dur_f": dur_f,
                "child_local_offset_f": rel_local,
                "computed_abs_start_f": abs_start_f,
                "duration_f": sub_dur_f,
                "computed_abs_end_f": abs_end_f,
            })

    if cursor != expected_total_frames:
        raise AssertionError(f"Spine 总帧数不匹配: {cursor} != {expected_total_frames}")

    lane_overlaps: list[str] = []
    for lane_k, intervals in lanes.items():
        intervals_sorted = sorted(intervals, key=lambda x: (x[0], x[1]))
        for i in range(1, len(intervals_sorted)):
            prev_s, prev_e, prev_n = intervals_sorted[i - 1]
            cur_s, cur_e, cur_n = intervals_sorted[i]
            if cur_s < prev_e:
                lane_overlaps.append(f"lane={lane_k}: {prev_n} [{prev_s}..{prev_e}] overlaps {cur_n} [{cur_s}..{cur_e}]")

    still_errors: list[str] = []
    for a in resources.findall("asset"):
        if a.get("hasVideo") == "1" and a.get("format", "").startswith("r_still"):
            if a.get("hasAudio") == "1" or a.get("audioSources"):
                still_errors.append(f"Still asset {a.get('id')} has audio attributes")
    for el in list(spine):
        if el.get("format", "").startswith("r_still") and el.get("audioRole"):
            still_errors.append(f"Still clip {el.get('name')} has audioRole")

    return {
        "fcpxml": str(fcpxml_path),
        "dtd_ok": bool(dtd_res.get("ok")),
        "dtd_errors": dtd_res.get("errors", []),
        "banned_original_segment_hits": banned_hits,
        "spine_direct_lane_children": spine_direct_lane_children,
        "all_uris_count": len(uri_checks),
        "missing_or_empty_files": missing_files,
        "primary_clips_count": primary_count,
        "spine_continuous_frames": cursor,
        "nested_audio_count": len(nested_audio_records),
        "local_offset_errors": local_offset_errors,
        "media_extent_errors": media_extent_errors,
        "lane_counts": {k: len(v) for k, v in sorted(lanes.items())},
        "lane_overlaps": lane_overlaps,
        "still_errors": still_errors,
        "all_passed": (
            bool(dtd_res.get("ok"))
            and banned_hits == 0
            and spine_direct_lane_children == 0
            and len(missing_files) == 0
            and cursor == expected_total_frames
            and len(local_offset_errors) == 0
            and len(media_extent_errors) == 0
            and len(lane_overlaps) == 0
            and len(still_errors) == 0
        ),
    }


def _render_guide_md(
    ep: str,
    timeline_res: str,
    aspect_ratio: str,
    summary: dict[str, Any],
    qc: dict[str, Any],
    warnings: list[str],
    ep_dir: Path,
    work_dir: Path,
) -> str:
    w, h = summary["timeline_width"], summary["timeline_height"]
    fcpxml_p = Path(summary["fcpxml_path"])
    sub_srt = ep_dir / f"{ep}_字幕.srt"
    up_w, up_h = (1080, 1920) if aspect_ratio == "9:16" else (1920, 1080)
    lines = [
        f"# {ep} {timeline_res} 代理时间线 · DaVinci Resolve 21 导入与 Relink 指引",
        "",
        f"- **时间线文件**：`{fcpxml_p.name}`",
        f"- **时间线规格**：`{w}×{h}`（{aspect_ratio}）@ `{TARGET_FPS}fps`（`100/{DEN}s`），`48kHz` 立体声总线（`NDF`）",
        f"- **主轨构成**：实拍 MP4 `{summary['mp4_clips']}` 段 ｜ 首帧 PNG 占位 `{summary['png_still_video_clips'] + summary['png_still_host_assetclips']}` 镜 ｜ 总帧数 `{summary['total_frames']}` 帧（`{summary['total_timecode']}`）",
        f"- **附属音轨**：台词 `{len(summary['dialogue_mounts'])}` 条 ｜ 配乐 `{len(summary['music_mounts'])}` 条 ｜ DTD 校验 `{'PASS' if qc['dtd_ok'] else 'FAIL'}`",
        "",
        "## 一、DaVinci Resolve 21 导入步骤",
        f"1. 新建工程确认基准帧率为 `{TARGET_FPS} fps`、分辨率 `{w}×{h}`（或导入时沿用时间线设置）。",
        f"2. 执行 **`文件 (File)` → `导入 (Import)` → `时间线 (Timeline)...`**，选择 `{fcpxml_p.name}`。",
        f"3. 如有中文字幕 `{sub_srt.name}`，拖入媒体池并放到时间线上方字幕轨 `ST1` 的 `00:00:00:00` 起始位置核对声画同步。",
        "",
        "## 二、定稿后 1K 替换与 Relink 无痛升格路线",
        f"1. 在代理时间线中审片定稿，确认无需重抽的片段编号列表（如 `segment_01,segment_02,...`）。",
        f"2. 运行 `flow_runner.py upscale --scale 1080p --segments <定稿列表>` 执行 Flow 0 积分原生 1K（`{up_w}×{up_h}`）下载替换（脚本会自动留存 720p 原片备份至 `原始生成视频_720p备份/`）。",
        f"3. 在达芬奇媒体池对已替换片段执行 **`Relink Selected Clips...`**，并将时间线分辨率改设（或通过正式 P4A `build-fcpxml` 输出正式时间线）为 `{up_w}×{up_h}`，即可无损升格进 `P4B`。",
        "",
    ]
    if warnings:
        lines.extend(["## 三、本次构建提示（Warnings）", ""])
        for w_msg in warnings:
            lines.append(f"- {w_msg}")
        lines.append("")
    return "\n".join(lines)


def run_build_proxy_fcpxml(
    project_root: Path,
    episode: str = "第01集",
    timeline_res: str = "720p",
    aspect_ratio: str | None = None,
    live_only: bool = False,
    out_dir: str | Path | None = None,
    raw_uri: bool = False,
) -> dict[str, Any]:
    proj_root = Path(project_root).resolve()
    ep = normalize_episode_name(episode)
    res_norm = str(timeline_res or "720p").strip().lower()
    ep_dir = proj_root / "分集" / ep
    work_dir = proj_root / "中间文件" / "在制工作区" / ep
    locked_spec = v42.resolve_locked_master_spec_v46(
        proj_root, ep, explicit_aspect_ratio=aspect_ratio, emit_fps_warning=False,
    )
    resolved_ar = locked_spec.aspect_ratio
    tl_w, tl_h = resolve_timeline_dimensions(res_norm, resolved_ar)

    target_out_dir = Path(out_dir).resolve() if (out_dir is not None and str(out_dir).strip()) else (work_dir / "720p代理时间线")
    target_out_dir.mkdir(parents=True, exist_ok=True)

    cuts_csv = _find_cuts_csv(proj_root, work_dir, ep_dir, ep)
    raw_vid_dir = work_dir / "原始生成视频"

    selected_segs: set[str] | None = None
    if live_only:
        all_rows, all_groups, _, _ = load_cuts_data(cuts_csv)
        live_list = [sg for sg in all_groups if (raw_vid_dir / f"{sg}.mp4").is_file() and (raw_vid_dir / f"{sg}.mp4").stat().st_size > 0]
        if not live_list:
            raise RuntimeError(f"未找到任何已生成实拍 MP4，无法生成 --live-only 时间线: {raw_vid_dir}")
        selected_segs = set(live_list)

    _, seg_groups, seg_tbl, shot_tbl = load_cuts_data(cuts_csv, selected_segments=selected_segs)
    warnings: list[str] = []

    mode_tag = "已拍片段" if live_only else "全集"
    fcpxml_name = f"{ep}_{res_norm}代理时间线_{mode_tag}.fcpxml"
    fcpxml_out = target_out_dir / fcpxml_name
    tl_name = f"{ep}_{res_norm}{TARGET_FPS}fps_代理_{mode_tag}"

    summary = build_single_proxy_fcpxml(
        out_path=fcpxml_out,
        project_root=proj_root,
        ep=ep,
        ep_dir=ep_dir,
        work_dir=work_dir,
        timeline_name=tl_name,
        timeline_width=tl_w,
        timeline_height=tl_h,
        seg_groups=seg_groups,
        seg_tbl=seg_tbl,
        shot_tbl=shot_tbl,
        warnings=warnings,
        raw_utf8_uri=raw_uri,
    )
    qc = validate_fcpxml_file(fcpxml_out, summary["total_frames"])

    guide_name = f"{ep}_720p代理时间线_导入与Relink指引.md" if res_norm == "720p" else f"{ep}_{res_norm}代理时间线_导入与Relink指引.md"
    guide_path = target_out_dir / guide_name
    guide_path.write_text(_render_guide_md(ep, res_norm, resolved_ar, summary, qc, warnings, ep_dir, work_dir), encoding="utf-8")

    record_path = target_out_dir / "代理时间线核验记录.json"
    result = {
        "status": "PROXY_FCPXML_OK" if qc["all_passed"] else "PROXY_FCPXML_FAILED",
        "episode": ep,
        "timeline_res": res_norm,
        "aspect_ratio": resolved_ar,
        "live_only": bool(live_only),
        "out_dir": str(target_out_dir).replace("\\", "/"),
        "fcpxml_path": str(fcpxml_out).replace("\\", "/"),
        "guide_path": str(guide_path).replace("\\", "/"),
        "record_path": str(record_path).replace("\\", "/"),
        "warnings": warnings,
        "summary": summary,
        "qc": qc,
    }
    record_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="V4.7 通用 720p/1080p 代理时间线 (FCPXML 1.9) 生成与质检工具")
    parser.add_argument("--project-root", "--project-dir", dest="project_root", required=True, help="项目根目录")
    parser.add_argument("--episode", "--ep", dest="episode", default="第01集", help="集数名称，如 第01集")
    parser.add_argument("--timeline-res", choices=["720p", "1080p"], default="720p", help="时间线分辨率：默认 720p，可选 1080p")
    parser.add_argument("--aspect-ratio", choices=["16:9", "9:16"], default=None, help="可选覆盖画幅比例")
    parser.add_argument("--live-only", action="store_true", help="仅输出已生成实拍 MP4 片段的时间线")
    parser.add_argument("--out-dir", default="", help="输出目录（默认 <work_dir>/720p代理时间线/）")
    parser.add_argument("--raw-uri", action="store_true", help="使用非百分号编码 UTF-8 file://localhost URI")
    args = parser.parse_args(argv)

    res = run_build_proxy_fcpxml(
        project_root=Path(args.project_root),
        episode=args.episode,
        timeline_res=args.timeline_res,
        aspect_ratio=args.aspect_ratio,
        live_only=bool(args.live_only),
        out_dir=(args.out_dir or None),
        raw_uri=bool(args.raw_uri),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["qc"]["all_passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
