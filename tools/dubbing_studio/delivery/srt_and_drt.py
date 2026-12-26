"""视觉口型同步 SRT / ASS 字幕生成、解法 4 L-Cut/反打标记输出与 DaVinci Resolve DRT 核验。"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

from ..core.constants import DEFAULT_FPS
from tools.core.subtitle_contract import (
    assert_no_subtitle_punctuation,
    sanitize_subtitle_text,
)


def _fmt_srt_time(sec: float) -> str:
    ms_total = max(0, int(round(float(sec) * 1000.0)))
    h = ms_total // 3600000
    m = (ms_total % 3600000) // 60000
    s = (ms_total % 60000) // 1000
    ms = ms_total % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_synced_srt(
    cues: list[dict[str, Any]],
    output_srt: Path | str,
    min_gap_sec: float = 0.02,
    *,
    compact_cjk: bool = False,
) -> dict[str, Any]:
    """根据口型对齐后的起止时间写出零重叠、极致零标点标准 UTF-8 SRT 字幕。"""
    ordered = sorted(cues, key=lambda c: (float(c["start_sec"]), float(c["end_sec"])))
    blocks: list[str] = []
    prev_end = 0.0
    overlaps_fixed = 0
    sanitized_cues = 0
    for idx, c in enumerate(ordered, 1):
        s = max(0.0, float(c["start_sec"]))
        e = max(s + 0.10, float(c["end_sec"]))
        if idx > 1 and s < prev_end + min_gap_sec:
            s = prev_end + min_gap_sec
            if e <= s + 0.08:
                e = s + 0.12
            overlaps_fixed += 1
        prev_end = e
        raw_text = str(c.get("text") or "").strip()
        text = sanitize_subtitle_text(raw_text, compact_cjk=compact_cjk)
        assert_no_subtitle_punctuation(text, context=f"write_synced_srt#{idx}")
        if text != raw_text:
            sanitized_cues += 1
        blocks.append(f"{idx}\n{_fmt_srt_time(s)} --> {_fmt_srt_time(e)}\n{text}\n")

    out = Path(output_srt)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(blocks), encoding="utf-8")
    return {
        "srt_path": str(out),
        "cue_count": len(blocks),
        "overlaps_fixed": overlaps_fixed,
        "sanitized_cues": sanitized_cues,
        "zero_punctuation_verified": True,
    }


def inspect_drt_archive(drt_path: Path | str) -> dict[str, Any]:
    """离线校验 DaVinci Resolve .drt（ZIP XML 容器）基础完整性。"""
    p = Path(drt_path)
    if not p.is_file():
        return {"valid": False, "reason": "FILE_NOT_FOUND", "entries": []}
    if not zipfile.is_zipfile(p):
        return {"valid": False, "reason": "NOT_A_VALID_ZIP_DRT", "entries": []}
    with zipfile.ZipFile(p, "r") as zf:
        names = zf.namelist()
        has_xml = any(n.lower().endswith(".xml") for n in names)
    return {
        "valid": has_xml and len(names) > 0,
        "reason": "OK" if has_xml else "MISSING_XML_INSIDE_DRT",
        "entries": names[:20],
        "entry_count": len(names),
    }


def _fmt_timecode(sec: float, fps: int = DEFAULT_FPS, hour_offset: int = 1) -> str:
    total_frames = max(0, int(round(float(sec) * fps)))
    ff = total_frames % fps
    total_sec = total_frames // fps
    ss = total_sec % 60
    mm = (total_sec // 60) % 60
    hh = hour_offset + (total_sec // 3600)
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def build_cutaway_markers(
    cutaway_windows: list[dict[str, Any]],
    fps: int = DEFAULT_FPS,
    timeline_start_hour: int = 1,
) -> list[dict[str, Any]]:
    """将解法 4 cutaway_windows 转换为标准交付清单与 DaVinci Resolve L-Cut/反打标记条目。"""
    markers: list[dict[str, Any]] = []
    for idx, cw in enumerate(cutaway_windows, 1):
        start_sec = float(cw.get("gap_start_sec", 0.0))
        cutback_sec = float(cw.get("cutback_sec", max(start_sec + 0.5, float(cw.get("gap_end_sec", start_sec + 0.5)))))
        dur_sec = max(1.0 / float(fps), cutback_sec - start_sec)
        start_frame = int(round(start_sec * fps))
        cutback_frame = int(cw.get("cutback_frame", int(round(cutback_sec * fps))))
        dur_frames = max(1, cutback_frame - start_frame)
        b_char = str(cw.get("bilabial_anchor_char") or "").strip()
        line_id = str(cw.get("line_id") or cw.get("segment_id") or f"CW{idx:02d}")
        role = str(cw.get("role") or "")
        suggested_clip = str(cw.get("suggested_cutaway_clip") or "")
        note_parts = [
            f"line={line_id}",
            f"role={role}" if role else "",
            f"vis_gap={float(cw.get('visual_gap_sec', 0.0)):.2f}s",
            f"audio_pause={float(cw.get('audio_gap_sec', 0.55)):.2f}s",
            f"cutback_f={cutback_frame}",
            f"bilabial={b_char}" if b_char else "bilabial=onset",
            f"clip={suggested_clip}" if suggested_clip else "same_scene_avoid_10s_repeat",
        ]
        markers.append(
            {
                "marker_index": idx,
                "name": f"CUTAWAY / L-CUT ({line_id})",
                "color": "ResolveColorCyan",
                "start_sec": round(start_sec, 4),
                "cutback_sec": round(cutback_sec, 4),
                "start_frame": start_frame,
                "cutback_frame": cutback_frame,
                "duration_frames": dur_frames,
                "start_tc": _fmt_timecode(start_sec, fps=fps, hour_offset=timeline_start_hour),
                "end_tc": _fmt_timecode(start_sec + dur_sec, fps=fps, hour_offset=timeline_start_hour),
                "bilabial_anchor_char": b_char,
                "suggested_cutaway_clip": suggested_clip,
                "note": " | ".join(p for p in note_parts if p),
            }
        )
    return markers


def write_davinci_edl_markers(
    markers: list[dict[str, Any]],
    output_edl: Path | str,
    fps: int = DEFAULT_FPS,
    title: str = "DUBBING_LCUT_CUTAWAY_MARKERS",
) -> dict[str, Any]:
    """输出 DaVinci Resolve 可直接导入的 CMX3600 Marker EDL（L-Cut 反打与闭唇音回切帧）。"""
    lines = [f"TITLE: {title}", "FCM: NON-DROP FRAME", ""]
    for idx, m in enumerate(markers, 1):
        tc_in = str(m.get("start_tc") or _fmt_timecode(float(m.get("start_sec", 0.0)), fps=fps))
        tc_out = str(m.get("end_tc") or _fmt_timecode(float(m.get("cutback_sec", 0.0)), fps=fps))
        dur_f = max(1, int(m.get("duration_frames", 1)))
        color = str(m.get("color") or "ResolveColorCyan")
        name = str(m.get("name") or f"CUTAWAY_{idx:02d}").replace("|", "/")
        note = str(m.get("note") or "").replace("|", "/")
        lines.append(f"{idx:03d}  001      V     C        {tc_in} {tc_out} {tc_in} {tc_out}")
        lines.append(f" {note} |C:{color} |M:{name} |D:{dur_f}")
        lines.append("")
    out = Path(output_edl)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    return {"edl_path": str(out), "marker_count": len(markers)}


def write_cutaway_delivery_manifest(
    markers: list[dict[str, Any]],
    output_json: Path | str,
) -> dict[str, Any]:
    """落盘解法 4 L-Cut/反打与闭唇音回切交付清单 JSON。"""
    out = Path(output_json)
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": 1,
        "marker_count": len(markers),
        "markers": markers,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"manifest_path": str(out), "marker_count": len(markers)}
