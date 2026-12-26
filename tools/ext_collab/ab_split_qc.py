#!/usr/bin/env python3
"""Phase 2 AB split-screen builder & two-tier QC engine (`--profile historical_9x16`).

Implements:
1. Zero-crop, aspect-ratio-preserving equal-height side-by-side AB split-screen video builder
   (16:9 original left + 9:16 generated right + original audio retention + timecode/label overlay).
2. Static multi-image keyframe QC & L4-1 keyframe comparison QC via workspace GPT API visual channel
   (`api_vision` / `openai_api` · `gpt-6.3-astra` guarded by `tools/openai_api_guard`; `gemini-relay`
   is DEPRECATED and strictly forbidden).
3. L4-2 dynamic split-screen QC via official pure Gemini 4 `VideoEyeClient.analyze_temp_video`
   (`gemini-4-hydrogen`, mandatory `resolution="high"` + `thinking_level="medium"`, `finally` cleanup).
4. Unified `qc_report.json` & batch JSONL checkpoint ledger.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from tools.core.aspect_contract import (
        infer_canonical_aspect as _core_infer_canonical_aspect,
        normalize_aspect_ratio as _core_normalize_aspect_ratio,
        ratio_to_float as _core_ratio_to_float,
    )
except ModuleNotFoundError:
    from core.aspect_contract import (
        infer_canonical_aspect as _core_infer_canonical_aspect,
        normalize_aspect_ratio as _core_normalize_aspect_ratio,
        ratio_to_float as _core_ratio_to_float,
    )

from ext_collab.adapters.base import AdapterRequest, AdapterStopError, SessionHandle
from ext_collab.adapters.openai_api_adapter import (
    DEFAULT_OPENAI_MODEL,
    DEFAULT_OPENAI_REASONING_EFFORT,
    OpenAIApiAdapter,
)
from ext_collab.historical_9x16 import load_prompt_sections, probe_video
from ext_collab.historical_9x16_v2 import (
    DEFAULT_CODEX_SOL_MODEL,
    run_codex_sol_structured_vision,
)
from ext_collab.historical_profiles import (
    DEFAULT_VIDEO_FPS,
    VALID_HISTORICAL_PROFILES,
    resolve_historical_profile,
)
from ext_collab.video_eye import (
    DEFAULT_L3_L4_MODEL,
    DEFAULT_THINKING_BY_STAGE,
    VideoEyeClient,
    VideoEyeGuardrailError,
    normalize_model,
    parse_json_response,
    summarize_usage_log,
)

DEFAULT_GPT_VISION_MODEL = DEFAULT_OPENAI_MODEL  # gpt-6.3-astra
DEFAULT_GPT_VISION_REASONING_EFFORT = DEFAULT_OPENAI_REASONING_EFFORT
DEFAULT_STATIC_QC_CHANNEL = "api_vision"
_GPT_REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
STATIC_KEYFRAME_QC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["shot_id", "overall_pass", "verdict", "scores", "defects", "summary_zh"],
    "properties": {
        "shot_id": {"type": "string"},
        "overall_pass": {"type": "boolean"},
        "verdict": {
            "type": "string",
            "enum": ["PASS", "REDO_FIRST_FRAME", "REDO_LAST_FRAME", "REDO_BOTH_FRAMES"],
        },
        "scores": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "anti_sticker_relighting",
                "no_crop_and_vertical_expansion",
                "identity_and_era_fidelity",
                "first_to_last_continuity",
                "scene_anchor_consistency",
                "narrative_meaning_fidelity",
                "cleanliness_no_watermark_or_text",
            ],
            "properties": {
                "anti_sticker_relighting": {"type": "integer", "minimum": 1, "maximum": 5},
                "no_crop_and_vertical_expansion": {"type": "integer", "minimum": 1, "maximum": 5},
                "identity_and_era_fidelity": {"type": "integer", "minimum": 1, "maximum": 5},
                "first_to_last_continuity": {
                    "anyOf": [{"type": "integer", "minimum": 1, "maximum": 5}, {"type": "null"}]
                },
                "scene_anchor_consistency": {
                    "anyOf": [{"type": "integer", "minimum": 1, "maximum": 5}, {"type": "null"}]
                },
                "narrative_meaning_fidelity": {"type": "integer", "minimum": 1, "maximum": 5},
                "cleanliness_no_watermark_or_text": {"type": "integer", "minimum": 1, "maximum": 5},
            },
        },
        "defects": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["target_frame", "severity", "category", "detail", "fix_prompt_patch_en"],
                "properties": {
                    "target_frame": {"type": "string", "enum": ["first_frame", "last_frame", "both"]},
                    "severity": {"type": "string", "enum": ["P0_BLOCK", "P1_WARN"]},
                    "category": {"type": "string"},
                    "detail": {"type": "string"},
                    "fix_prompt_patch_en": {"type": "string"},
                },
            },
        },
        "summary_zh": {"type": "string"},
    },
}
DEFAULT_SPLIT_HEIGHT = 720
DEFAULT_AI_QC_SPLIT_CRF = 23
DEFAULT_DIVIDER_PX = 4
DEFAULT_L4_2_FPS = 3.0
DEFAULT_L4_2_HIGH_MOTION_FPS = 4.5
DEFAULT_L4_1_SAMPLE_RATIOS = (0.06, 0.35, 0.65, 0.94)
DEFAULT_QC_WORKERS = 3
_HIGH_RISK_SCALE_RE = re.compile(r"(?:extreme[_\s-]*close[_\s-]*up|close[_\s-]*up|\b(?:ecu|cu)\b|特写)", re.IGNORECASE)

_VALID_KEYFRAME_VERDICTS = frozenset({"PASS", "REDO_FIRST_FRAME", "REDO_LAST_FRAME", "REDO_BOTH_FRAMES"})
_VALID_VIDEO_VERDICTS = frozenset({"PASS", "RETRY_VIDEO", "REDO_FRAMES"})
_REDO_FRAME_CATEGORIES = frozenset({
    "face_drift",
    "sticker_lighting",
    "crop_loss",
    "expansion_collapse",
    "expansion_seam",
    "identity_drift",
    "first_last_jump",
    "scene_drift",
})
_SEMANTIC_MISMATCH_CATEGORIES = frozenset({
    "semantic_mismatch",
    "narrative_mismatch",
})
_SEMANTIC_HIGH_RISK_BOOL_KEYS = (
    "is_semantic_high_risk",
    "has_causal_action",
    "has_emotional_turn",
    "has_complex_trajectory",
    "is_cross_space_transition",
)
_SEMANTIC_HIGH_RISK_LEVELS = frozenset({
    "high",
    "critical",
    "causal",
    "emotional_turn",
    "trajectory",
    "cross_space",
})


def _log(msg: str) -> None:
    sys.stderr.write(f"[ab_split_qc] {msg}\n")
    sys.stderr.flush()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _resolve_drawtext_font() -> str | None:
    """Locate a reliable monospace/sans font file for ffmpeg drawtext."""
    candidates = [
        Path("C:/Windows/Fonts/consola.ttf"),
        Path("C:/Windows/Fonts/arial.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/System/Library/Fonts/Menlo.ttc"),
    ]
    for p in candidates:
        if p.is_file():
            return p.as_posix()
    return None


def _escape_drawtext_fontfile(font_posix: str) -> str:
    """Escape Windows drive colon for ffmpeg drawtext fontfile option."""
    return font_posix.replace("\\", "/").replace(":", "\\:")


def _escape_drawtext_text(text: str) -> str:
    """Escape literal text for ffmpeg drawtext text='...'."""
    out = str(text)
    out = out.replace("\\", "\\\\")
    out = out.replace("'", "\\'")
    out = out.replace(":", "\\:")
    out = out.replace("%", "\\%")
    return out


def enforce_qc_gate(
    payload: dict[str, Any],
    *,
    stage_kind: str,
    shot_id: str | None = None,
) -> dict[str, Any]:
    """Hard Python post-validation preventing soft/lenient LLM passes.

    Any applicable score <= 3 OR any defect with severity == 'P0_BLOCK' forces
    `overall_pass = False` and overrides a contradictory `PASS` verdict.
    """
    result = dict(payload or {})
    if shot_id and not result.get("shot_id"):
        result["shot_id"] = shot_id

    scores_raw = result.get("scores")
    scores = scores_raw if isinstance(scores_raw, dict) else {}
    defects_raw = result.get("defects")
    defects = [d for d in defects_raw if isinstance(d, dict)] if isinstance(defects_raw, list) else []

    low_scores: list[tuple[str, float]] = []
    for key, val in scores.items():
        if val is None:
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            continue
        if num <= 3.0:
            low_scores.append((str(key), num))

    p0_defects = [d for d in defects if str(d.get("severity") or "").strip().upper() == "P0_BLOCK"]
    p1_defects = [d for d in defects if str(d.get("severity") or "").strip().upper() == "P1_WARN"]
    semantic_defects = [
        d for d in defects
        if str(d.get("category") or "").strip().lower() in _SEMANTIC_MISMATCH_CATEGORIES
        and str(d.get("severity") or "").strip().upper() != "INFO"
    ]

    model_pass = bool(result.get("overall_pass", False))
    raw_verdict = str(result.get("verdict") or "").strip().upper()

    hard_fail_reasons: list[str] = []
    if low_scores:
        hard_fail_reasons.append(
            "存在 <=3 分维度：" + ", ".join(f"{k}={v:g}" for k, v in low_scores)
        )
    if p0_defects:
        hard_fail_reasons.append(f"存在 {len(p0_defects)} 项 P0_BLOCK 阻断缺陷")
    if semantic_defects:
        hard_fail_reasons.append(f"存在 {len(semantic_defects)} 项 SEMANTIC_MISMATCH 叙事表意错位一票否决")
    if not scores:
        hard_fail_reasons.append("缺少有效 scores 评分字典")

    final_pass = model_pass and (not hard_fail_reasons) and (raw_verdict == "PASS")
    overridden = False
    override_reason = ""

    if stage_kind == "static_keyframe":
        valid_verdicts = _VALID_KEYFRAME_VERDICTS
        if final_pass:
            final_verdict = "PASS"
        else:
            if raw_verdict in valid_verdicts and raw_verdict != "PASS":
                final_verdict = raw_verdict
            else:
                targets = {str(d.get("target_frame") or "").strip().lower() for d in (p0_defects or semantic_defects or defects)}
                if targets == {"first_frame"}:
                    final_verdict = "REDO_FIRST_FRAME"
                elif targets == {"last_frame"}:
                    final_verdict = "REDO_LAST_FRAME"
                else:
                    final_verdict = "REDO_BOTH_FRAMES"
    else:
        valid_verdicts = _VALID_VIDEO_VERDICTS
        if final_pass:
            final_verdict = "PASS"
        else:
            if raw_verdict in valid_verdicts and raw_verdict != "PASS":
                final_verdict = raw_verdict
            else:
                active_defects = p0_defects or semantic_defects or defects
                cats = {str(d.get("category") or "").strip().lower() for d in active_defects}
                wants_redo_frames = any(
                    "REDO_FRAMES" in str(d.get("fix_action") or "").upper()
                    for d in semantic_defects
                )
                if (cats & _REDO_FRAME_CATEGORIES) or wants_redo_frames:
                    final_verdict = "REDO_FRAMES"
                else:
                    final_verdict = "RETRY_VIDEO"

    if model_pass and not final_pass:
        overridden = True
        override_reason = "；".join(hard_fail_reasons) or f"模型 verdict={raw_verdict!r} 非 PASS"
    elif (not model_pass) and raw_verdict == "PASS":
        overridden = True
        override_reason = "模型 overall_pass=false 但 verdict='PASS'，已按硬门禁自动修正"

    result["overall_pass"] = final_pass
    result["verdict"] = final_verdict
    result["p0_block_count"] = len(p0_defects)
    result["p1_warn_count"] = len(p1_defects)
    result["semantic_mismatch_count"] = len(semantic_defects)
    result["low_score_dimensions"] = [k for k, _ in low_scores]
    result["gate_overridden"] = overridden
    if override_reason:
        result["gate_override_reason"] = override_reason
    return result


def build_ab_split_filter_complex(
    *,
    shot_id: str,
    target_height: int,
    target_fps: float,
    orig_start: float,
    orig_end: float,
    gen_start: float,
    gen_end: float,
    aligned_duration: float,
    pad_gen_sec: float = 0.0,
    divider_px: int = DEFAULT_DIVIDER_PX,
    include_audio: bool = True,
    audio_input_idx: int = 0,
    audio_start: float = 0.0,
    audio_end: float = 0.0,
    font_posix: str | None = None,
    overlay_labels: bool = True,
    orig_aspect_label: str = "16:9",
    gen_aspect_label: str = "9:16",
    layout: str = "hstack",
) -> str:
    """Build deterministic ffmpeg filter_complex for zero-crop AB split (`hstack` equal-height or `vstack` equal-width)."""
    h = int(target_height)
    if h < 180 or h % 2 != 0:
        raise ValueError(f"target_height 必须为 >=180 的偶数，收到 {h}")
    if layout not in ("hstack", "vstack"):
        raise ValueError(f"不支持的分屏布局 layout={layout!r}（仅支持 hstack / vstack）")
    div = max(2, int(divider_px))
    if div % 2 != 0:
        div += 1

    font_opt = f"fontfile='{_escape_drawtext_fontfile(font_posix)}':" if font_posix else ""
    font_sz = max(18, round(h * 0.032))
    tc_sz = max(20, round(h * 0.036))

    if layout == "vstack":
        w = max(320, int(round((h * 16.0 / 9.0) / 2.0) * 2))
        scale_filter = f"scale={w}:-2:flags=lanczos"
        pad_filter = f"pad=iw:ih+{div}:0:0:color=0x38bdf8"
        stack_op = "vstack=inputs=2"
    else:
        scale_filter = f"scale=-2:{h}:flags=lanczos"
        pad_filter = f"pad=iw+{div}:ih:0:0:color=0x38bdf8"
        stack_op = "hstack=inputs=2"

    left_chain = [
        f"trim=start={orig_start:.4f}:end={orig_end:.4f}",
        "setpts=PTS-STARTPTS",
        f"fps={target_fps:.4f}",
        scale_filter,
        "setsar=1",
    ]
    if overlay_labels:
        orig_lbl = _core_normalize_aspect_ratio(orig_aspect_label, allow_auto=False) or str(orig_aspect_label or "16:9")
        lbl_a = _escape_drawtext_text(f"A ORIG {orig_lbl} | {shot_id}")
        left_chain.append(
            f"drawtext={font_opt}text='{lbl_a}':x=16:y=14:fontsize={font_sz}:"
            f"fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=6"
        )
    left_chain.append(pad_filter)

    right_chain = [
        f"trim=start={gen_start:.4f}:end={gen_end:.4f}",
        "setpts=PTS-STARTPTS",
        f"fps={target_fps:.4f}",
    ]
    if pad_gen_sec > 0.02:
        right_chain.append(f"tpad=stop_mode=clone:stop_duration={pad_gen_sec:.4f}")
        right_chain.append(f"trim=start=0:end={aligned_duration:.4f}")
        right_chain.append("setpts=PTS-STARTPTS")
    right_chain.extend([
        scale_filter,
        "setsar=1",
    ])
    if overlay_labels:
        gen_lbl = _core_normalize_aspect_ratio(gen_aspect_label, allow_auto=False) or str(gen_aspect_label or "9:16")
        lbl_b = _escape_drawtext_text(f"B GEN {gen_lbl} | {shot_id}")
        right_chain.append(
            f"drawtext={font_opt}text='{lbl_b}':x=12:y=14:fontsize={font_sz}:"
            f"fontcolor=0xfde047:box=1:boxcolor=black@0.65:boxborderw=6"
        )

    parts = [
        f"[0:v]{','.join(left_chain)}[vleft]",
        f"[1:v]{','.join(right_chain)}[vright]",
    ]
    if overlay_labels:
        parts.append(
            f"[vleft][vright]{stack_op},"
            f"drawtext={font_opt}text='T=%{{pts\\:hms}}  F=%{{n}}':"
            f"x=(w-text_w)/2:y=h-text_h-14:fontsize={tc_sz}:"
            f"fontcolor=white:box=1:boxcolor=black@0.72:boxborderw=7,"
            f"format=yuv420p[vout]"
        )
    else:
        parts.append(f"[vleft][vright]{stack_op},format=yuv420p[vout]")

    if include_audio and audio_end > audio_start:
        parts.append(
            f"[{audio_input_idx}:a]atrim=start={audio_start:.4f}:end={audio_end:.4f},"
            f"asetpts=PTS-STARTPTS[aout]"
        )
    return ";".join(parts)


def build_ab_split_video(
    orig_video: str | Path,
    gen_video: str | Path,
    out_video: str | Path,
    *,
    shot_id: str,
    orig_start_sec: float | None = None,
    orig_end_sec: float | None = None,
    gen_start_sec: float | None = None,
    gen_end_sec: float | None = None,
    trim_handle_sec: float = 0.0,
    target_height: int = DEFAULT_SPLIT_HEIGHT,
    target_fps: float | None = None,
    align_mode: str = "orig",
    audio_source: str = "orig",
    overlay_labels: bool = True,
    crf: int = 18,
    orig_aspect_label: str = "16:9",
    gen_aspect_label: str = "9:16",
    layout: str = "hstack",
) -> dict[str, Any]:
    """Render an equal-height, zero-crop, zero-distortion AB split-screen MP4 with audio & timecode."""
    orig_p = Path(orig_video).resolve()
    gen_p = Path(gen_video).resolve()
    out_p = Path(out_video).resolve()
    if not orig_p.is_file():
        raise FileNotFoundError(f"原片视频不存在：{orig_p}")
    if not gen_p.is_file():
        raise FileNotFoundError(f"生成视频不存在：{gen_p}")
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("系统未安装 ffmpeg")

    orig_info = probe_video(orig_p)
    gen_info = probe_video(gen_p)

    o_start = max(0.0, float(orig_start_sec or 0.0))
    o_end = float(orig_end_sec) if orig_end_sec is not None else float(orig_info["duration_sec"])
    o_end = min(o_end, float(orig_info["duration_sec"]))
    o_dur = round(o_end - o_start, 4)
    if o_dur <= 0.05:
        raise ValueError(f"原片有效区间过短：{o_start}s–{o_end}s")

    g_start = max(0.0, float(gen_start_sec or 0.0))
    g_raw_end = float(gen_end_sec) if gen_end_sec is not None else float(gen_info["duration_sec"])
    g_raw_end = min(g_raw_end, float(gen_info["duration_sec"]))
    if trim_handle_sec and trim_handle_sec > 0:
        g_raw_end = max(g_start + 0.1, g_raw_end - float(trim_handle_sec))
    g_avail = round(g_raw_end - g_start, 4)
    if g_avail <= 0.05:
        raise ValueError(f"生成片有效区间过短：{g_start}s–{g_raw_end}s")

    mode = (align_mode or "orig").strip().lower()
    if mode not in ("orig", "shortest"):
        raise ValueError(f"align_mode 仅支持 'orig' 或 'shortest'，收到 {align_mode!r}")

    if mode == "shortest":
        aligned_dur = round(min(o_dur, g_avail), 4)
        o_use_end = round(o_start + aligned_dur, 4)
        g_use_end = round(g_start + aligned_dur, 4)
        pad_gen_sec = 0.0
    else:
        aligned_dur = o_dur
        o_use_end = o_end
        if g_avail >= aligned_dur:
            g_use_end = round(g_start + aligned_dur, 4)
            pad_gen_sec = 0.0
        else:
            g_use_end = g_raw_end
            pad_gen_sec = round(aligned_dur - g_avail, 4)

    fps = float(target_fps or orig_info.get("fps") or 25.0)
    if not math.isfinite(fps) or fps <= 0:
        fps = 25.0

    aud_pref = (audio_source or "orig").strip().lower()
    if aud_pref not in ("orig", "gen", "none"):
        raise ValueError(f"audio_source 仅支持 'orig' / 'gen' / 'none'，收到 {audio_source!r}")

    include_audio = False
    audio_idx = 0
    audio_start = o_start
    audio_end = o_use_end
    audio_source_used = "none"
    if aud_pref == "orig" and orig_info.get("has_audio"):
        include_audio = True
        audio_idx = 0
        audio_start = o_start
        audio_end = o_use_end
        audio_source_used = "orig"
    elif aud_pref == "gen" and gen_info.get("has_audio"):
        include_audio = True
        audio_idx = 1
        audio_start = g_start
        audio_end = g_use_end
        audio_source_used = "gen"

    font_posix = _resolve_drawtext_font() if overlay_labels else None
    filter_complex = build_ab_split_filter_complex(
        shot_id=shot_id,
        target_height=target_height,
        target_fps=fps,
        orig_start=o_start,
        orig_end=o_use_end,
        gen_start=g_start,
        gen_end=g_use_end,
        aligned_duration=aligned_dur,
        pad_gen_sec=pad_gen_sec,
        divider_px=DEFAULT_DIVIDER_PX,
        include_audio=include_audio,
        audio_input_idx=audio_idx,
        audio_start=audio_start,
        audio_end=audio_end,
        font_posix=font_posix,
        overlay_labels=overlay_labels,
        orig_aspect_label=orig_aspect_label,
        gen_aspect_label=gen_aspect_label,
        layout=layout,
    )

    out_p.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(orig_p),
        "-i", str(gen_p),
        "-filter_complex", filter_complex,
        "-map", "[vout]",
    ]
    if include_audio:
        cmd.extend(["-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"])
    else:
        cmd.append("-an")
    cmd.extend([
        "-c:v", "libx264",
        "-crf", str(int(crf)),
        "-preset", "veryfast",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        str(out_p),
    ])

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if proc.returncode != 0 or not out_p.is_file() or out_p.stat().st_size == 0:
        raise RuntimeError(f"AB 分屏压片失败（exit={proc.returncode}）：{proc.stderr.strip()}")

    out_info = probe_video(out_p)
    if layout == "vstack":
        expected_w = max(320, int(round((target_height * 16.0 / 9.0) / 2.0) * 2))
        orig_scaled_h = round((orig_info["height"] / max(1, orig_info["width"])) * expected_w)
        gen_scaled_h = round((gen_info["height"] / max(1, gen_info["width"])) * expected_w)
        expected_h = orig_scaled_h + gen_scaled_h + DEFAULT_DIVIDER_PX
        ar_ok = abs(int(out_info["width"]) - expected_w) <= 6 and abs(int(out_info["height"]) - expected_h) <= 6
    else:
        orig_scaled_w = round((orig_info["width"] / max(1, orig_info["height"])) * target_height)
        gen_scaled_w = round((gen_info["width"] / max(1, gen_info["height"])) * target_height)
        expected_w = orig_scaled_w + gen_scaled_w + DEFAULT_DIVIDER_PX
        ar_ok = abs(int(out_info["width"]) - expected_w) <= 6 and int(out_info["height"]) == int(target_height)

    return {
        "shot_id": shot_id,
        "layout": layout,
        "path": str(out_p),
        "size_mb": round(out_p.stat().st_size / (1024 * 1024), 3),
        "width": out_info["width"],
        "height": out_info["height"],
        "fps": out_info["fps"],
        "duration_sec": out_info["duration_sec"],
        "aligned_target_duration_sec": round(aligned_dur, 4),
        "orig_source": {
            "path": str(orig_p),
            "width": orig_info["width"],
            "height": orig_info["height"],
            "window_sec": [round(o_start, 4), round(o_use_end, 4)],
        },
        "gen_source": {
            "path": str(gen_p),
            "width": gen_info["width"],
            "height": gen_info["height"],
            "window_sec": [round(g_start, 4), round(g_use_end, 4)],
            "trimmed_from_sec": round(g_avail, 4),
            "padded_tail_sec": round(pad_gen_sec, 4),
        },
        "aspect_ratio_preserved": ar_ok,
        "audio_retained": bool(out_info.get("has_audio")),
        "audio_source": audio_source_used,
        "timecode_overlay": bool(overlay_labels),
        "font_used": font_posix,
    }


def extract_ab_comparison_boards(
    ab_split_video: str | Path,
    out_dir: str | Path,
    *,
    shot_id: str,
    sample_ratios: tuple[float, ...] = DEFAULT_L4_1_SAMPLE_RATIOS,
    rows_per_board: int = 2,
) -> dict[str, Any]:
    """Extract evenly spaced frames from an AB split-screen MP4 and stack into lossless PNG boards.

    Each frame already contains equal-height zero-crop A ORIG (16:9) | B GEN (9:16) with burned-in
    timecode, so stacking 2 rows per board yields 2 crisp high-res PNGs covering start/early/late/end.
    """
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    vid_p = Path(ab_split_video).resolve()
    if not vid_p.is_file():
        raise FileNotFoundError(f"分屏视频不存在：{vid_p}")
    out_root = Path(out_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    info = probe_video(vid_p)
    duration = float(info["duration_sec"])
    fps = float(info["fps"] or 25.0)

    cap = cv2.VideoCapture(str(vid_p))
    if not cap.isOpened():
        raise RuntimeError(f"OpenCV 无法打开分屏视频：{vid_p}")

    frames: list[tuple[float, Any]] = []
    frame_paths: list[str] = []
    try:
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or round(duration * fps))
        max_idx = max(0, total_frames - 1)
        for idx, ratio in enumerate(sample_ratios, start=1):
            r = min(0.98, max(0.02, float(ratio)))
            target_sec = round(duration * r, 3)
            frame_idx = min(max_idx, max(0, int(round(r * max_idx))))
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
            ok, img = cap.read()
            if not ok or img is None:
                continue
            single_path = out_root / f"{shot_id}_l4_1_t{idx}_{target_sec:.2f}s.png"
            ok_enc, buf = cv2.imencode(".png", img)
            if ok_enc:
                single_path.write_bytes(buf.tobytes())
                frame_paths.append(str(single_path))
            frames.append((target_sec, img))
    finally:
        cap.release()

    if not frames:
        raise RuntimeError(f"无法从分屏视频抽取出任何有效帧：{vid_p}")

    rpb = max(1, int(rows_per_board))
    board_paths: list[str] = []
    board_specs: list[dict[str, Any]] = []
    for b_idx in range(0, len(frames), rpb):
        chunk = frames[b_idx:b_idx + rpb]
        if len(chunk) == 1:
            stacked = chunk[0][1]
        else:
            sep = np.full((8, chunk[0][1].shape[1], 3), (32, 32, 32), dtype=chunk[0][1].dtype)
            pieces: list[Any] = []
            for j, (_, im) in enumerate(chunk):
                if j > 0:
                    pieces.append(sep)
                pieces.append(im)
            stacked = np.vstack(pieces)
        board_num = (b_idx // rpb) + 1
        board_path = out_root / f"{shot_id}_l4_1_board_{board_num:02d}.png"
        ok_enc, buf = cv2.imencode(".png", stacked)
        if not ok_enc:
            raise RuntimeError(f"PNG 编码失败：{board_path}")
        board_path.write_bytes(buf.tobytes())
        board_paths.append(str(board_path))
        board_specs.append({
            "board_index": board_num,
            "path": str(board_path),
            "timestamps_sec": [t for t, _ in chunk],
            "width": int(stacked.shape[1]),
            "height": int(stacked.shape[0]),
        })

    return {
        "shot_id": shot_id,
        "ab_split_video": str(vid_p),
        "sample_timestamps_sec": [t for t, _ in frames],
        "frame_paths": frame_paths,
        "board_paths": board_paths,
        "boards": board_specs,
    }


def _sanitize_for_json(obj: Any) -> Any:
    """Recursively strip non-JSON runtime handles (such as SessionHandle) before persisting."""
    if isinstance(obj, dict):
        return {k: _sanitize_for_json(v) for k, v in obj.items() if k != "_session_handle"}
    if isinstance(obj, list):
        return [_sanitize_for_json(v) for v in obj]
    if isinstance(obj, Path):
        return str(obj)
    return obj


def _load_optional_json(path: str | Path | None) -> Any:
    if not path:
        return None
    p = Path(path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"指定的参考 JSON 不存在：{p}")
    return json.loads(p.read_text(encoding="utf-8"))


def _compact_context_block(
    *,
    shot_id: str,
    lighting_bible: dict[str, Any] | None = None,
    shot_production: dict[str, Any] | None = None,
) -> str:
    parts: list[str] = [f"【当前审核镜头】shot_id = {shot_id}"]
    if isinstance(lighting_bible, dict) and lighting_bible:
        lb = lighting_bible.get("lighting_bible") if "lighting_bible" in lighting_bible else lighting_bible
        vb = lighting_bible.get("vertical_expansion_bible") if "vertical_expansion_bible" in lighting_bible else None
        ctx = {"lighting_bible": lb}
        if vb:
            ctx["vertical_expansion_bible"] = vb
        parts.append("【本场 L2 光场与上下扩画圣经】\n" + json.dumps(ctx, ensure_ascii=False, indent=2))
    if isinstance(shot_production, dict) and shot_production:
        keep_keys = (
            "shot_id", "duration_sec", "chain_from_prev", "recommended_engine",
            "narrative_intent_zh", "narrative_intent", "causal_context_zh", "narration_cue",
            "is_semantic_high_risk", "semantic_high_risk_reason",
            "must_keep_elements", "recomposition_strategy", "recomposition_layout_zh",
            "tail_anchor_mode", "video_prompt_en", "audio_and_dialogue_cue", "omni_ref_bindings",
        )
        slim = {k: shot_production[k] for k in keep_keys if k in shot_production}
        if slim:
            parts.append("【本镜 L3 生产指令与必保留元素】\n" + json.dumps(slim, ensure_ascii=False, indent=2))
    return "\n\n".join(parts)


def _run_gpt_vision_json(
    adapter: OpenAIApiAdapter,
    req: AdapterRequest,
    *,
    session: SessionHandle | None = None,
) -> tuple[dict[str, Any], Any]:
    """Run GPT API vision request with 1-shot in-session JSON repair if extra prose surrounds JSON."""
    try:
        resp = adapter.run(req, session=session)
    except AdapterStopError as exc:
        if exc.code.value == "JSON_EXTRACT_FAILED" and exc.session is not None and exc.session.corrections == 0:
            _log(f"GPT 视觉回包 JSON 块格式不严格，触发会话内一次性纯 JSON 纠偏 ({req.task_id})...")
            resp = adapter.follow_up(
                exc.session,
                "你刚才的回复在 JSON 代码块外夹带了额外文字或格式不规范。请严格重新输出仅包含一个合法 ```json``` 代码块的完整审核结果，不要附加任何多余文字。",
                req,
            )
        else:
            raise

    parsed: dict[str, Any] | None = None
    if resp.json_blocks and isinstance(resp.json_blocks[0], dict):
        parsed = resp.json_blocks[0]
    else:
        fallback = parse_json_response(resp.raw_text)
        if isinstance(fallback, dict):
            parsed = fallback
    if not isinstance(parsed, dict):
        raise RuntimeError(f"GPT 视觉审图回包未能解析为合法 JSON 对象 ({req.task_id})")
    return parsed, resp


def review_static_keyframes_gpt(
    *,
    shot_id: str,
    orig_first_16x9: str | Path,
    gen_first_9x16: str | Path,
    orig_last_16x9: str | Path | None = None,
    gen_last_9x16: str | Path | None = None,
    portrait_refs: list[str | Path] | None = None,
    scene_anchor_9x16: str | Path | None = None,
    lighting_bible: dict[str, Any] | None = None,
    shot_production: dict[str, Any] | None = None,
    model: str = DEFAULT_GPT_VISION_MODEL,
    codex_model: str = DEFAULT_CODEX_SOL_MODEL,
    reasoning_effort: str | None = DEFAULT_GPT_VISION_REASONING_EFFORT,
    qc_channel: str | None = None,
    adapter: OpenAIApiAdapter | None = None,
    codex_runner: Any = None,
    session: SessionHandle | None = None,
    out_json: str | Path | None = None,
    timeout_sec: float = 240.0,
    profile: str | None = None,
    expected_aspect_ratio: str | None = None,
) -> dict[str, Any]:
    """Static multi-image keyframe QC via `api_vision` (default) or explicit `codex_sol_bridge`.

    Supports both `historical_9x16` (16:9->9:16) and `historical_16x9` (16:9->16:9) profiles.
    """
    profile_spec = resolve_historical_profile(
        profile,
        target_aspect_ratio=expected_aspect_ratio,
        manifest=shot_production if isinstance(shot_production, dict) else None,
    )
    target_ar = profile_spec.target_aspect_ratio
    target_tag = profile_spec.target_tag
    resolved_channel = DEFAULT_STATIC_QC_CHANNEL if qc_channel is None else qc_channel
    if resolved_channel not in {"codex_sol_bridge", "api_vision"}:
        raise ValueError(f"不支持的静态审图通道：{resolved_channel!r}（可选 codex_sol_bridge / api_vision）")

    attachments: list[Path] = []
    manifest_rows: list[dict[str, str]] = []

    def _add(role: str, desc: str, p_val: str | Path | None, required: bool = False) -> None:
        if not p_val:
            if required:
                raise FileNotFoundError(f"缺少必填图像 ({role})")
            return
        p = Path(p_val).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"图像不存在 ({role})：{p}")
        attachments.append(p)
        manifest_rows.append({"index": str(len(attachments)), "role": role, "desc": desc, "file": p.name, "path": str(p)})

    _add("orig_first_16x9", "16:9 原片首帧参考（黄金基准，不可裁切丢人）", orig_first_16x9, required=True)
    _add("orig_last_16x9", "16:9 原片尾帧参考", orig_last_16x9, required=False)
    for idx, p_ref in enumerate((portrait_refs or [])[:3], start=1):
        _add(f"portrait_ref_{idx}", f"历史人物参考肖像 #{idx}（注意：其原始棚拍平光必须被洗掉）", p_ref, required=False)
    _add(f"scene_anchor_{target_tag}", f"本场已定稿 {target_ar} 单场视觉基准帧", scene_anchor_9x16, required=False)
    _add(f"gen_first_{target_tag}", f"【待审核】{target_ar} 重绘首帧", gen_first_9x16, required=True)
    _add(f"gen_last_{target_tag}", f"【待审核】{target_ar} 重绘尾帧（须与 {target_ar} 首帧无缝连续）", gen_last_9x16, required=False)

    prompts = load_prompt_sections(profile=profile_spec.profile_id)
    img_desc_lines = [
        f"- Image {row['index']} [{row['role']}] ({row['file']}): {row['desc']}"
        for row in manifest_rows
    ]
    full_prompt = (
        f"{prompts['STATIC_KEYFRAME_QC_PROMPT']}\n\n"
        f"{_compact_context_block(shot_id=shot_id, lighting_bible=lighting_bible, shot_production=shot_production)}\n\n"
        f"【本次提交的多图顺序与角色清单（共 {len(attachments)} 张）】\n"
        + "\n".join(img_desc_lines)
        + "\n\n请严格对照上述角色清单逐项核查，并仅输出一个合法的 ```json``` 代码块。"
    )

    t0 = time.monotonic()
    resp: Any = None
    if resolved_channel == "codex_sol_bridge":
        eff = reasoning_effort if reasoning_effort in {"low", "medium", "high", "xhigh"} else "high"
        parsed = run_codex_sol_structured_vision(
            prompt=full_prompt,
            images=attachments,
            output_schema=STATIC_KEYFRAME_QC_SCHEMA,
            work_root=Path(gen_first_9x16).resolve().parent,
            model=codex_model,
            reasoning_effort=eff,
            runner=codex_runner,
        )
        used_model = codex_model
        used_backend = "codex_sol_bridge"
    else:
        own_adapter = adapter is None
        client = adapter or OpenAIApiAdapter(model_hint=model, reasoning_effort=reasoning_effort)
        try:
            req = AdapterRequest(
                task_id=f"hist_kf_{shot_id}",
                stage="p2_qc",
                prompt_text=full_prompt,
                attachments=attachments,
                expected_json_blocks=1,
                model_hint=model,
                timeout_sec=timeout_sec,
                metadata={"profile": profile_spec.profile_id, "target_aspect_ratio": target_ar, "shot_id": shot_id, "qc_layer": "static_keyframe"},
            )
            parsed, resp = _run_gpt_vision_json(client, req, session=session)
        finally:
            if own_adapter:
                client.close()
        used_model = resp.model or model
        used_backend = "openai_api"

    gated = enforce_qc_gate(parsed, stage_kind="static_keyframe", shot_id=shot_id)
    out_payload: dict[str, Any] = {
        **gated,
        "profile": profile_spec.profile_id,
        "target_aspect_ratio": target_ar,
        "qc_layer": "static_keyframe",
        "channel": resolved_channel,
        "backend": used_backend,
        "model": used_model,
        "reasoning_effort": reasoning_effort,
        "run_id": resp.run_id if resp is not None else None,
        "session_url": resp.session.url if (resp is not None and resp.session) else None,
        "elapsed_sec": round(time.monotonic() - t0, 2),
        "checked_at": _utc_now(),
        "attachments_manifest": manifest_rows,
        "has_last_frame": bool(gen_last_9x16),
        "has_scene_anchor": bool(scene_anchor_9x16),
        "_session_handle": resp.session if resp is not None else None,
    }
    if out_json:
        _write_json_atomic(Path(out_json).resolve(), _sanitize_for_json(out_payload))
    return out_payload


review_static_keyframes = review_static_keyframes_gpt


def run_l4_1_static_frame_qc_gpt(
    *,
    shot_id: str,
    ab_split_video: str | Path,
    work_dir: str | Path,
    portrait_refs: list[str | Path] | None = None,
    lighting_bible: dict[str, Any] | None = None,
    shot_production: dict[str, Any] | None = None,
    sample_ratios: tuple[float, ...] = DEFAULT_L4_1_SAMPLE_RATIOS,
    rows_per_board: int = 2,
    model: str = DEFAULT_GPT_VISION_MODEL,
    reasoning_effort: str | None = DEFAULT_GPT_VISION_REASONING_EFFORT,
    adapter: OpenAIApiAdapter | None = None,
    session: SessionHandle | None = None,
    out_json: str | Path | None = None,
    timeout_sec: float = 240.0,
    profile: str | None = None,
    expected_aspect_ratio: str | None = None,
) -> dict[str, Any]:
    """L4-1 static keyframe QC via GPT API (`api_vision` / `gpt-6.3-astra`) on AB comparison boards."""
    profile_spec = resolve_historical_profile(
        profile,
        target_aspect_ratio=expected_aspect_ratio,
        manifest=shot_production if isinstance(shot_production, dict) else None,
    )
    target_ar = profile_spec.target_aspect_ratio
    boards_dir = Path(work_dir).resolve() / f"{shot_id}_l4_1_boards"
    extracted = extract_ab_comparison_boards(
        ab_split_video,
        boards_dir,
        shot_id=shot_id,
        sample_ratios=sample_ratios,
        rows_per_board=rows_per_board,
    )

    attachments: list[Path] = []
    manifest_rows: list[dict[str, str]] = []
    for spec in extracted["boards"]:
        p = Path(spec["path"]).resolve()
        attachments.append(p)
        ts_label = ", ".join(f"{t:.2f}s" for t in spec["timestamps_sec"])
        manifest_rows.append({
            "index": str(len(attachments)),
            "role": f"ab_board_{spec['board_index']:02d}",
            "desc": f"AB 对比图板 #{spec['board_index']}（A ORIG 16:9 vs B GEN {target_ar}；采样时间点：{ts_label}）",
            "file": p.name,
            "path": str(p),
        })
    for idx, p_ref in enumerate((portrait_refs or [])[:2], start=1):
        p = Path(p_ref).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"历史肖像参考不存在：{p}")
        attachments.append(p)
        manifest_rows.append({
            "index": str(len(attachments)),
            "role": f"portrait_ref_{idx}",
            "desc": f"历史人物参考肖像 #{idx}（核对骨相一致，严禁棚拍平光贴纸感）",
            "file": p.name,
            "path": str(p),
        })

    prompts = load_prompt_sections(profile=profile_spec.profile_id)
    img_desc_lines = [
        f"- Image {row['index']} [{row['role']}] ({row['file']}): {row['desc']}"
        for row in manifest_rows
    ]
    full_prompt = (
        f"{prompts['L4_1_STATIC_QC_PROMPT']}\n\n"
        f"{_compact_context_block(shot_id=shot_id, lighting_bible=lighting_bible, shot_production=shot_production)}\n\n"
        f"【本次提交的 L4-1 静态对照图板清单（共 {len(attachments)} 张）】\n"
        + "\n".join(img_desc_lines)
        + "\n\n请逐时间点核查，并仅输出一个合法的 ```json``` 代码块。"
    )

    own_adapter = adapter is None
    client = adapter or OpenAIApiAdapter(model_hint=model, reasoning_effort=reasoning_effort)
    t0 = time.monotonic()
    try:
        req = AdapterRequest(
            task_id=f"hist_l4_1_{shot_id}",
            stage="p4_l4_1_qc",
            prompt_text=full_prompt,
            attachments=attachments,
            expected_json_blocks=1,
            model_hint=model,
            timeout_sec=timeout_sec,
            metadata={"profile": profile_spec.profile_id, "target_aspect_ratio": target_ar, "shot_id": shot_id, "qc_layer": "L4-1"},
        )
        parsed, resp = _run_gpt_vision_json(client, req, session=session)
    finally:
        if own_adapter:
            client.close()

    gated = enforce_qc_gate(parsed, stage_kind="l4_1", shot_id=shot_id)
    out_payload: dict[str, Any] = {
        **gated,
        "profile": profile_spec.profile_id,
        "target_aspect_ratio": target_ar,
        "qc_layer": "L4-1",
        "channel": "api_vision",
        "backend": "openai_api",
        "model": resp.model or model,
        "reasoning_effort": reasoning_effort,
        "run_id": resp.run_id,
        "session_url": resp.session.url if resp.session else None,
        "elapsed_sec": round(time.monotonic() - t0, 2),
        "checked_at": _utc_now(),
        "sample_timestamps_sec": extracted["sample_timestamps_sec"],
        "board_paths": extracted["board_paths"],
        "attachments_manifest": manifest_rows,
        "_session_handle": resp.session,
    }
    if out_json:
        _write_json_atomic(Path(out_json).resolve(), _sanitize_for_json(out_payload))
    return out_payload


def _is_high_risk_shot(
    shot_manifest_entry: dict[str, Any] | None,
    shot_production: dict[str, Any] | None,
) -> bool:
    """Return True if the shot requires mandatory L4-2 dynamic QC (high motion, dialogue, close-up, or core semantic/causal/trajectory risk)."""
    manifest = shot_manifest_entry if isinstance(shot_manifest_entry, dict) else {}
    prod = shot_production if isinstance(shot_production, dict) else {}
    if manifest.get("is_high_risk") is True or prod.get("is_high_risk") is True:
        return True
    for src in (manifest, prod):
        if any(src.get(k) is True for k in _SEMANTIC_HIGH_RISK_BOOL_KEYS):
            return True
        if str(src.get("narrative_risk") or "").strip().lower() in _SEMANTIC_HIGH_RISK_LEVELS:
            return True
    if manifest.get("has_dialogue") is True or prod.get("has_dialogue") is True:
        return True
    ma = manifest.get("motion_analysis") if isinstance(manifest.get("motion_analysis"), dict) else {}
    if (
        ma.get("is_high_motion_or_flicker")
        or str(ma.get("motion_tier") or "").strip().lower() == "high_motion_or_flicker"
        or float(ma.get("recommended_l3_fps") or manifest.get("recommended_l3_fps") or 0.0) >= 5.0
    ):
        return True
    for src in (manifest, prod):
        for key in ("shot_scale", "framing", "camera_shot_size", "shot_type"):
            val = src.get(key)
            if isinstance(val, str) and _HIGH_RISK_SCALE_RE.search(val):
                return True
    return False


def _should_bypass_l4_2(
    l4_1_res: dict[str, Any] | None,
    shot_manifest_entry: dict[str, Any] | None,
    shot_production: dict[str, Any] | None,
) -> bool:
    """L4-1 high-score non-high-risk bypass valve: skip L4-2 when L4-1 is clean (>=4 all dims, 0 P0/P1)."""
    if not isinstance(l4_1_res, dict) or not l4_1_res.get("overall_pass"):
        return False
    if int(l4_1_res.get("p0_block_count", 0)) > 0 or int(l4_1_res.get("p1_warn_count", 0)) > 0 or int(l4_1_res.get("semantic_mismatch_count", 0)) > 0:
        return False
    scores = l4_1_res.get("scores")
    if not isinstance(scores, dict):
        return False
    numeric_scores = [v for v in scores.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not numeric_scores or any(v < 4 for v in numeric_scores):
        return False
    return not _is_high_risk_shot(shot_manifest_entry, shot_production)


def run_l4_2_dynamic_qc(
    *,
    shot_id: str,
    ab_split_video: str | Path,
    lighting_bible: dict[str, Any] | None = None,
    shot_production: dict[str, Any] | None = None,
    shot_manifest_entry: dict[str, Any] | None = None,
    fps: float | None = None,
    keep_audio: bool = False,
    allow_audio_for_lipsync: bool = False,
    model: str = DEFAULT_L3_L4_MODEL,
    thinking_level: str = DEFAULT_THINKING_BY_STAGE["L4-2"],
    resolution: str = "high",
    service_tier: str = "flex",
    allow_standard_fallback: bool = False,
    episode: str = "",
    eye: VideoEyeClient | None = None,
    usage_log_path: str | Path | None = None,
    out_json: str | Path | None = None,
    profile: str | None = None,
    expected_aspect_ratio: str | None = None,
) -> dict[str, Any]:
    """L4-2 dynamic split-screen QC via official pure Gemini 4 `analyze_temp_video`.

    Hard-enforces:
    - model: `gemini-4-hydrogen` (pure Gemini 4; deprecated 2.5/3.8 blocked)
    - resolution: MUST be `high` (280 tok/frame)
    - thinking_level: `medium` only
    - audio stripped by default (`["frames"]`); only kept when `allow_audio_for_lipsync=True`
    - finally block deletes temporary uploaded clip from Gemini Files API
    """
    if keep_audio and not allow_audio_for_lipsync:
        raise VideoEyeGuardrailError("L4-2 动态分屏精检默认强制去音频；仅查口型同步时显式传 --keep-audio-for-lipsync")
    effective_keep_audio = bool(keep_audio or allow_audio_for_lipsync)
    if service_tier not in ("flex", "standard"):
        raise ValueError(f"不支持的 L4-2 服务档位：{service_tier!r}")
    if thinking_level != "medium":
        raise VideoEyeGuardrailError("L4-2 动态分屏精检的思考深度必须为 medium")
    if normalize_model(model, stage="L4-2") != DEFAULT_L3_L4_MODEL:
        raise VideoEyeGuardrailError(f"L4-2 动态分屏精检必须使用 {DEFAULT_L3_L4_MODEL}")
    if resolution != "high":
        raise VideoEyeGuardrailError(
            f"L4-2 动态分屏精检强制要求 resolution='high'，禁止传入 {resolution!r}"
        )

    ma = shot_manifest_entry.get("motion_analysis") if isinstance(shot_manifest_entry, dict) else None
    is_high_motion = bool(
        isinstance(ma, dict)
        and (
            ma.get("is_high_motion_or_flicker")
            or str(ma.get("motion_tier") or "").strip().lower() == "high_motion_or_flicker"
            or float(ma.get("recommended_l3_fps") or 0.0) >= 5.0
        )
    )
    resolved_fps = float(fps) if fps is not None else (
        DEFAULT_L4_2_HIGH_MOTION_FPS if is_high_motion else DEFAULT_L4_2_FPS
    )

    profile_spec = resolve_historical_profile(
        profile,
        target_aspect_ratio=expected_aspect_ratio,
        manifest=shot_production if isinstance(shot_production, dict) else None,
    )
    prompts = load_prompt_sections(profile=profile_spec.profile_id)
    sys_inst = prompts["SYSTEM_INSTRUCTION"]
    l4_prompt = (
        f"{prompts['L4_2_QC_PROMPT']}\n\n"
        f"{_compact_context_block(shot_id=shot_id, lighting_bible=lighting_bible, shot_production=shot_production)}\n\n"
        f"注：视频底部实时叠加有精确时间码 `T=HH:MM:SS.mmm` 与帧号 `F=`，请在 `defects[].timestamp_sec` 中直接引用该时间码范围。"
    )

    own_eye = eye is None
    client = eye or VideoEyeClient(usage_log_path=usage_log_path)
    try:
        res = client.analyze_temp_video(
            ab_split_video,
            l4_prompt,
            fps=resolved_fps,
            keep_audio=effective_keep_audio,
            allow_audio_for_lipsync=allow_audio_for_lipsync,
            model=model,
            thinking_level=thinking_level,
            json_mode=True,
            system_instruction=sys_inst,
            resolution="high",
            service_tier=service_tier,
            allow_standard_fallback=allow_standard_fallback,
            episode=episode,
            tag=f"L4-2_{shot_id}_{model}",
        )
    finally:
        if own_eye:
            client.close()

    parsed = res.get("parsed_json")
    if not isinstance(parsed, dict):
        if out_json:
            Path(out_json).with_suffix(".raw.txt").write_text(str(res.get("text") or ""), encoding="utf-8")
        raise RuntimeError(f"L4-2 动态精检返回内容未能解析为合法 JSON 对象 ({shot_id})")

    gated = enforce_qc_gate(parsed, stage_kind="l4_2", shot_id=shot_id)
    out_payload: dict[str, Any] = {
        **gated,
        "profile": profile_spec.profile_id,
        "target_aspect_ratio": profile_spec.target_aspect_ratio,
        "qc_layer": "L4-2",
        "channel": "gemini_official_video",
        "model": res["model"],
        "resolution": res["resolution"],
        "thinking_level": res["thinking_level"],
        "service_tier": res.get("service_tier", service_tier),
        "fps": res["fps"],
        "content_layers": res["content_layers"],
        "elapsed_sec": res["elapsed_sec"],
        "temp_file_name": res.get("temp_file_name"),
        "temp_file_deleted": bool(res.get("temp_file_deleted", False)),
        "usage": res.get("usage"),
        "checked_at": _utc_now(),
    }
    if out_json:
        _write_json_atomic(Path(out_json).resolve(), _sanitize_for_json(out_payload))
    return out_payload


def _aggregate_shot_verdict(
    *,
    static_kf: dict[str, Any] | None,
    l4_1: dict[str, Any] | None,
    l4_2: dict[str, Any] | None,
) -> tuple[bool, str, list[dict[str, Any]]]:
    layers = [
        ("static_keyframe", static_kf),
        ("L4-1", l4_1),
        ("L4-2", l4_2),
    ]
    executed = [(name, item) for name, item in layers if isinstance(item, dict)]
    if not executed:
        raise ValueError("至少需要执行一层质检（static_keyframe / L4-1 / L4-2）")

    all_pass = all(bool(item.get("overall_pass")) for _, item in executed)
    fixes: list[dict[str, Any]] = []
    need_redo_frames = False
    for name, item in executed:
        v = str(item.get("verdict") or "").upper()
        if v in ("REDO_FRAMES", "REDO_FIRST_FRAME", "REDO_LAST_FRAME", "REDO_BOTH_FRAMES"):
            need_redo_frames = True
        for d in (item.get("defects") or []):
            if isinstance(d, dict):
                fixes.append({"source_layer": name, **d})

    if all_pass:
        return True, "PASS", fixes
    return False, ("REDO_FRAMES" if need_redo_frames else "RETRY_VIDEO"), fixes


def run_l4_0_local_preflight(
    gen_video: str | Path,
    *,
    orig_video: str | Path | None = None,
    orig_start_sec: float | None = None,
    orig_end_sec: float | None = None,
    expected_duration_sec: float | None = None,
    duration_tol_sec: float = 0.5,
    expected_aspect_ratio: str = "9:16",
    aspect_tolerance: float = 0.03,
    effective_keep_window_sec: float | None = None,
    start_frame_ref: str | Path | None = None,
) -> dict[str, Any]:
    """Reject unreadable, wrong-aspect, black, frozen, handles-inverted, or f000-overwritten candidate videos (0 API cost)."""
    import cv2
    import numpy as np

    norm_expected_ar = _core_normalize_aspect_ratio(expected_aspect_ratio, allow_auto=False)
    exp_ratio_val = _core_ratio_to_float(norm_expected_ar)
    if norm_expected_ar is None or exp_ratio_val is None:
        raise ValueError(f"无效目标画幅比例 expected_aspect_ratio={expected_aspect_ratio!r}")

    reasons: list[str] = []
    inferred_keep_window = float(effective_keep_window_sec) if effective_keep_window_sec is not None else None
    report: dict[str, Any] = {
        "width": None,
        "height": None,
        "fps": None,
        "duration_sec": None,
        "aspect_ratio": None,
        "expected_aspect_ratio": norm_expected_ar,
        "inferred_aspect_ratio": None,
        "sampled_frames": 0,
        "black_frame_ratio": None,
        "max_adjacent_frame_diff": None,
        "mean_adjacent_frame_diff": None,
        "effective_keep_window_sec": inferred_keep_window,
        "keep_window_max_diff": None,
        "tail_handle_max_diff": None,
        "handles_motion_inversion": False,
        "start_frame_ncc": None,
        "start_frame_mae": None,
        "start_frame_hist_dist": None,
        "start_frame_overwrite": False,
        "hard_fail_reasons": reasons,
    }
    dur = 0.0
    fps = 0.0
    try:
        info = probe_video(gen_video)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        reasons.append(f"ffprobe 无法读取生成视频：{exc}")
    else:
        width, height = info["width"], info["height"]
        fps, dur = info["fps"], info["duration_sec"]
        ratio = width / height if height > 0 else None
        inferred_ar = _core_infer_canonical_aspect(width, height) if width > 0 and height > 0 else "unknown"
        report.update(width=width, height=height, aspect_ratio=ratio, inferred_aspect_ratio=inferred_ar)
        report.update(
            fps=fps if math.isfinite(fps) else None,
            duration_sec=dur if math.isfinite(dur) else None,
        )
        if not math.isfinite(fps) or fps <= 0:
            reasons.append(f"无效视频帧率：{fps}")
        orientation_bad = (
            (exp_ratio_val < 1.0 and height <= width)
            or (exp_ratio_val > 1.0 and width <= height)
        )
        if ratio is None or orientation_bad or abs(ratio - exp_ratio_val) > aspect_tolerance or min(width, height) < 720:
            if norm_expected_ar == "9:16":
                reasons.append(f"生成视频须为 9:16 竖屏且短边至少 720px，实测 {width}×{height}")
            else:
                orient_label = "横屏" if exp_ratio_val > 1.0 else ("竖屏" if exp_ratio_val < 1.0 else "方屏")
                reasons.append(f"生成视频须为 {norm_expected_ar} {orient_label}且短边至少 720px，实测 {width}×{height}")
        if not math.isfinite(dur) or not 0.3 < dur <= 30.0:
            reasons.append(f"生成视频时长须大于 0.3s 且不超过 30s，实测 {dur}s")
        elif expected_duration_sec is not None:
            if abs(dur - expected_duration_sec) > duration_tol_sec:
                reasons.append(f"生成视频 {dur:g}s 偏离显式目标 {expected_duration_sec:g}s（容差 {duration_tol_sec:g}s）")
        elif orig_video is not None:
            orig_dur = probe_video(orig_video)["duration_sec"]
            start = max(0.0, orig_start_sec or 0.0)
            end = orig_dur if orig_end_sec is None else min(orig_end_sec, orig_dur)
            orig_dur = end - start
            if orig_dur <= 0:
                raise ValueError("原片质检区间的结束时间必须晚于开始时间")
            if inferred_keep_window is None and dur > orig_dur + 0.6:
                inferred_keep_window = round(orig_dur, 3)
                report["effective_keep_window_sec"] = inferred_keep_window
            if dur < max(0.3, orig_dur - 0.5) or dur > max(16.0, orig_dur * 3.0 + 4.0):
                reasons.append(f"生成视频 {dur:g}s 相对原片区间 {orig_dur:g}s 过短或严重超长")

    if not reasons:
        cap = cv2.VideoCapture(str(Path(gen_video).resolve()))
        black_count = 0
        sampled_frames = 0
        differences: list[float] = []
        previous = None
        first_frame_bgr = None
        try:
            if cap.isOpened():
                frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or max(1, round(dur * fps))
                sample_count = min(8, frame_count)
                last_index = frame_count - 1
                for sample in range(sample_count):
                    index = round(sample * last_index / max(1, sample_count - 1))
                    cap.set(cv2.CAP_PROP_POS_FRAMES, index)
                    ok, frame = cap.read()
                    if not ok:
                        continue
                    if first_frame_bgr is None and sample == 0:
                        first_frame_bgr = frame.copy()
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    mean, deviation = cv2.meanStdDev(gray)
                    black_count += int(mean.item() < 3.0 and deviation.item() < 2.0)
                    sampled_frames += 1
                    if previous is not None:
                        differences.append(cv2.mean(cv2.absdiff(gray, previous))[0])
                    previous = gray

                # V2 Check A: Effective keep-window [0, keep_win] motion check (catches seg68 frozen handles inversion)
                if inferred_keep_window is not None and 0.35 <= inferred_keep_window < dur - 0.55 and frame_count >= 6:
                    keep_end_idx = max(2, min(frame_count - 2, int(round(inferred_keep_window * fps))))
                    kw_diffs: list[float] = []
                    prev_kw = None
                    kw_samples = min(5, keep_end_idx + 1)
                    for k in range(kw_samples):
                        idx_k = round(k * keep_end_idx / max(1, kw_samples - 1))
                        cap.set(cv2.CAP_PROP_POS_FRAMES, idx_k)
                        ok_k, fr_k = cap.read()
                        if not ok_k:
                            continue
                        g_k = cv2.cvtColor(fr_k, cv2.COLOR_BGR2GRAY)
                        if prev_kw is not None:
                            kw_diffs.append(cv2.mean(cv2.absdiff(g_k, prev_kw))[0])
                        prev_kw = g_k

                    tail_diffs: list[float] = []
                    prev_tail = None
                    tail_span = max(1, (frame_count - 1) - keep_end_idx)
                    tail_samples = min(5, tail_span + 1)
                    for t in range(tail_samples):
                        idx_t = min(frame_count - 1, keep_end_idx + round(t * tail_span / max(1, tail_samples - 1)))
                        cap.set(cv2.CAP_PROP_POS_FRAMES, idx_t)
                        ok_t, fr_t = cap.read()
                        if not ok_t:
                            continue
                        g_t = cv2.cvtColor(fr_t, cv2.COLOR_BGR2GRAY)
                        if prev_tail is not None:
                            tail_diffs.append(cv2.mean(cv2.absdiff(g_t, prev_tail))[0])
                        prev_tail = g_t

                    kw_max = max(kw_diffs, default=None)
                    tail_max = max(tail_diffs, default=None)
                    report["keep_window_max_diff"] = round(kw_max, 4) if kw_max is not None else None
                    report["tail_handle_max_diff"] = round(tail_max, 4) if tail_max is not None else None
                    if kw_max is not None and (
                        kw_max < 0.08
                        or (tail_max is not None and kw_max < 0.35 and tail_max >= max(1.5, kw_max * 4.0))
                    ):
                        report["handles_motion_inversion"] = True
                        reasons.append(
                            f"有效保留窗 handles 动量倒挂：前 {inferred_keep_window:.2f}s 有效窗最大帧差仅 "
                            f"{kw_max:.4f}（像静止雕像），而尾部被裁段帧差达 {tail_max or 0.0:.4f}"
                        )
        except cv2.error as exc:
            reasons.append(f"OpenCV 无法解码生成视频：{exc}")
        finally:
            cap.release()

        # V2 Check B: Start-frame (f000) fidelity against finalized 9:16 start_frame_ref (catches seg70 r2v overwrite)
        if start_frame_ref and first_frame_bgr is not None:
            ref_path = Path(start_frame_ref).resolve()
            if not ref_path.is_file():
                reasons.append(f"指定的定稿首帧参考图不存在：{ref_path}")
            else:
                ref_bgr = cv2.imdecode(np.fromfile(str(ref_path), dtype=np.uint8), cv2.IMREAD_COLOR)
                if ref_bgr is None:
                    reasons.append(f"无法读取定稿首帧参考图：{ref_path}")
                else:
                    target_sz = (160, 284) if exp_ratio_val < 1.0 else (284, 160)
                    f0_small = cv2.resize(first_frame_bgr, target_sz, interpolation=cv2.INTER_AREA)
                    ref_small = cv2.resize(ref_bgr, target_sz, interpolation=cv2.INTER_AREA)
                    f0_gray = cv2.cvtColor(f0_small, cv2.COLOR_BGR2GRAY)
                    ref_gray = cv2.cvtColor(ref_small, cv2.COLOR_BGR2GRAY)
                    mae = float(np.mean(cv2.absdiff(f0_gray, ref_gray)))
                    ncc = float(cv2.matchTemplate(f0_gray, ref_gray, cv2.TM_CCOEFF_NORMED)[0][0])
                    f0_hsv = cv2.cvtColor(f0_small, cv2.COLOR_BGR2HSV)
                    ref_hsv = cv2.cvtColor(ref_small, cv2.COLOR_BGR2HSV)
                    h0 = cv2.calcHist([f0_hsv], [0, 1], None, [24, 16], [0, 180, 0, 256])
                    hr = cv2.calcHist([ref_hsv], [0, 1], None, [24, 16], [0, 180, 0, 256])
                    cv2.normalize(h0, h0, 0.0, 1.0, cv2.NORM_MINMAX)
                    cv2.normalize(hr, hr, 0.0, 1.0, cv2.NORM_MINMAX)
                    h_dist = float(cv2.compareHist(h0, hr, cv2.HISTCMP_BHATTACHARYYA))
                    report["start_frame_ncc"] = round(ncc, 4)
                    report["start_frame_mae"] = round(mae, 3)
                    report["start_frame_hist_dist"] = round(h_dist, 4)
                    if (ncc < 0.55 and mae > 28.0) or (h_dist > 0.45 and mae > 28.0):
                        report["start_frame_overwrite"] = True
                        reasons.append(
                            f"生成视频首帧(f000)偏离定稿首帧参考（疑似 r2v 覆写首帧）："
                            f"NCC={ncc:.3f}, MAE={mae:.1f}, hist_dist={h_dist:.3f}"
                        )

        black_ratio = black_count / sampled_frames if sampled_frames else None
        max_diff = max(differences, default=None)
        report.update(
            sampled_frames=sampled_frames,
            black_frame_ratio=black_ratio,
            max_adjacent_frame_diff=max_diff,
            mean_adjacent_frame_diff=sum(differences) / len(differences) if differences else None,
        )
        if not sampled_frames:
            reasons.append("OpenCV 未能抽取任何生成视频帧")
        if black_ratio is not None and black_ratio > 0.9:
            reasons.append(f"全黑场：{black_ratio:.1%} 抽样帧同时低于亮度与标准差阈值")
        if sampled_frames >= 3 and max_diff is not None and max_diff < 0.05:
            reasons.append(f"静帧死画面：相邻抽样帧最大灰度差为 {max_diff:.4f}")

    return {**report, "passed": not reasons, "verdict": "RETRY_VIDEO" if reasons else "PASS"}


def run_shot_full_qc(
    *,
    shot_id: str,
    orig_video: str | Path,
    gen_video: str | Path,
    out_dir: str | Path,
    orig_start_sec: float | None = None,
    orig_end_sec: float | None = None,
    gen_start_sec: float | None = None,
    gen_end_sec: float | None = None,
    trim_handle_sec: float = 0.0,
    target_height: int = DEFAULT_SPLIT_HEIGHT,
    target_fps: float | None = None,
    align_mode: str = "orig",
    audio_source: str = "orig",
    portrait_refs: list[str | Path] | None = None,
    lighting_bible: dict[str, Any] | None = None,
    shot_production: dict[str, Any] | None = None,
    shot_manifest_entry: dict[str, Any] | None = None,
    orig_first_16x9: str | Path | None = None,
    gen_first_9x16: str | Path | None = None,
    orig_last_16x9: str | Path | None = None,
    gen_last_9x16: str | Path | None = None,
    scene_anchor_9x16: str | Path | None = None,
    run_static_keyframes: bool = False,
    skip_l4_0: bool = False,
    expected_duration_sec: float | None = None,
    duration_tol_sec: float = 0.5,
    expected_aspect_ratio: str | None = None,
    orig_aspect_label: str = "16:9",
    profile: str | None = None,
    layout: str = "hstack",
    run_l4_1: bool = True,
    run_l4_2: bool = True,
    stop_on_l4_1_fail: bool = False,
    l4_2_bypass_on_high_l4_1: bool = True,
    l4_2_fps: float | None = None,
    l4_2_keep_audio: bool = False,
    l4_2_allow_audio_for_lipsync: bool = False,
    l4_2_model: str = DEFAULT_L3_L4_MODEL,
    l4_2_thinking_level: str = DEFAULT_THINKING_BY_STAGE["L4-2"],
    l4_2_service_tier: str = "flex",
    l4_2_allow_standard_fallback: bool = False,
    episode: str = "",
    lightweight_ai_split: bool = True,
    write_canonical_pointer: bool = True,
    gpt_model: str = DEFAULT_GPT_VISION_MODEL,
    gpt_reasoning_effort: str | None = DEFAULT_GPT_VISION_REASONING_EFFORT,
    gpt_adapter: OpenAIApiAdapter | None = None,
    eye: VideoEyeClient | None = None,
    usage_log_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run L4-0, then AB split and visual QC, and write the shot report."""
    profile_spec = resolve_historical_profile(
        profile,
        target_aspect_ratio=expected_aspect_ratio,
        manifest=shot_production if isinstance(shot_production, dict) else None,
    )
    resolved_expected_ar = profile_spec.target_aspect_ratio
    out_root = Path(out_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    report_path = out_root / f"{shot_id}_qc_report.json"
    preflight = None if skip_l4_0 else run_l4_0_local_preflight(
        gen_video,
        orig_video=orig_video,
        orig_start_sec=orig_start_sec,
        orig_end_sec=orig_end_sec,
        expected_duration_sec=expected_duration_sec,
        duration_tol_sec=duration_tol_sec,
        expected_aspect_ratio=resolved_expected_ar,
    )
    report: dict[str, Any] = {
        "schema_version": profile_spec.qc_schema_version,
        "profile": profile_spec.profile_id,
        "target_aspect_ratio": resolved_expected_ar,
        "shot_id": shot_id,
        "created_at": _utc_now(),
        "report_path": str(report_path),
        "l4_0_preflight": preflight,
        "l4_0_short_circuited": preflight is not None and not preflight["passed"],
    }
    if report["l4_0_short_circuited"]:
        _log(f"[{shot_id}] L4-0 拦截：{'；'.join(preflight['hard_fail_reasons'])}")
        report.update(
            final_pass=False,
            overall_pass=False,
            final_verdict="RETRY_VIDEO",
            gate_summary={
                "static_keyframes_pass": None,
                "l4_1_static_pass": None,
                "l4_2_dynamic_pass": None,
                "l4_2_skipped_reason": "L4-0 未通过",
                "p0_block_count": 0,
                "p1_warn_count": 0,
            },
            ab_split_video=None,
            static_keyframe_qc=None,
            l4_1_static_qc=None,
            l4_2_dynamic_qc=None,
            actionable_fixes=preflight["hard_fail_reasons"],
        )
        _write_json_atomic(report_path, report)
        if write_canonical_pointer:
            _write_json_atomic(out_root / "qc_report.json", report)
        return report

    split_mp4 = out_root / "ab_splits" / f"{shot_id}_ab_split.mp4"
    usage_log = Path(usage_log_path).resolve() if usage_log_path else (out_root / "video_eye_usage.jsonl")

    want_split_audio = bool(l4_2_keep_audio or l4_2_allow_audio_for_lipsync)
    if lightweight_ai_split:
        effective_split_height = min(int(target_height), DEFAULT_SPLIT_HEIGHT)
        effective_split_crf = DEFAULT_AI_QC_SPLIT_CRF
        effective_audio_source = (
            (audio_source if audio_source != "none" else "orig") if want_split_audio else "none"
        )
    else:
        effective_split_height = int(target_height)
        effective_split_crf = 18
        effective_audio_source = audio_source

    _log(
        f"[{shot_id}] 生成等高无变形左右 AB 分屏压片 -> {split_mp4.name} "
        f"(h={effective_split_height}, crf={effective_split_crf}, audio={effective_audio_source})"
    )
    ab_meta = build_ab_split_video(
        orig_video,
        gen_video,
        split_mp4,
        shot_id=shot_id,
        orig_start_sec=orig_start_sec,
        orig_end_sec=orig_end_sec,
        gen_start_sec=gen_start_sec,
        gen_end_sec=gen_end_sec,
        trim_handle_sec=trim_handle_sec,
        target_height=effective_split_height,
        target_fps=target_fps,
        align_mode=align_mode,
        audio_source=effective_audio_source,
        overlay_labels=True,
        crf=effective_split_crf,
        orig_aspect_label=orig_aspect_label,
        gen_aspect_label=resolved_expected_ar,
        layout=layout,
    )

    static_kf_res: dict[str, Any] | None = None
    l4_1_res: dict[str, Any] | None = None
    l4_2_res: dict[str, Any] | None = None
    l4_2_skipped_reason: str | None = None

    own_gpt = gpt_adapter is None and (run_static_keyframes or run_l4_1)
    gpt_client = gpt_adapter or (
        OpenAIApiAdapter(model_hint=gpt_model, reasoning_effort=gpt_reasoning_effort)
        if own_gpt else None
    )
    own_eye = eye is None and run_l4_2
    eye_client = eye or (VideoEyeClient(usage_log_path=usage_log) if own_eye else None)

    try:
        if run_static_keyframes:
            if not orig_first_16x9 or not gen_first_9x16:
                raise ValueError("开启 run_static_keyframes 时必须提供 orig_first_16x9 与 gen_first_9x16")
            _log(f"[{shot_id}] 执行静态首尾帧多图审图（api_vision / {gpt_model}）...")
            static_kf_res = review_static_keyframes_gpt(
                shot_id=shot_id,
                orig_first_16x9=orig_first_16x9,
                gen_first_9x16=gen_first_9x16,
                orig_last_16x9=orig_last_16x9,
                gen_last_9x16=gen_last_9x16,
                portrait_refs=portrait_refs,
                scene_anchor_9x16=scene_anchor_9x16,
                lighting_bible=lighting_bible,
                shot_production=shot_production,
                model=gpt_model,
                reasoning_effort=gpt_reasoning_effort,
                adapter=gpt_client,
                out_json=out_root / f"{shot_id}_keyframe_qc.json",
                profile=profile_spec.profile_id,
                expected_aspect_ratio=resolved_expected_ar,
            )

        if run_l4_1:
            _log(f"[{shot_id}] 执行 L4-1 成片关键帧对照审图（api_vision / {gpt_model}）...")
            l4_1_res = run_l4_1_static_frame_qc_gpt(
                shot_id=shot_id,
                ab_split_video=split_mp4,
                work_dir=out_root,
                portrait_refs=portrait_refs,
                lighting_bible=lighting_bible,
                shot_production=shot_production,
                model=gpt_model,
                reasoning_effort=gpt_reasoning_effort,
                adapter=gpt_client,
                out_json=out_root / f"{shot_id}_l4_1_static_qc.json",
                profile=profile_spec.profile_id,
                expected_aspect_ratio=resolved_expected_ar,
            )

        if run_l4_2:
            if stop_on_l4_1_fail and isinstance(l4_1_res, dict) and not l4_1_res.get("overall_pass"):
                l4_2_skipped_reason = "L4-1 静态抽帧质检未通过且启用了 --stop-on-l4-1-fail，跳过 L4-2 动态精检以节省费用"
                _log(f"[{shot_id}] {l4_2_skipped_reason}")
            elif l4_2_bypass_on_high_l4_1 and _should_bypass_l4_2(l4_1_res, shot_manifest_entry, shot_production):
                l4_2_skipped_reason = "L4-1 高分非高危直通"
                _log(f"[{shot_id}] {l4_2_skipped_reason}，跳过 L4-2 动态精检")
            else:
                _log(f"[{shot_id}] 执行 L4-2 动态分屏精检（{l4_2_model} · high · {l4_2_thinking_level} · tier={l4_2_service_tier}）...")
                l4_2_res = run_l4_2_dynamic_qc(
                    shot_id=shot_id,
                    ab_split_video=split_mp4,
                    lighting_bible=lighting_bible,
                    shot_production=shot_production,
                    shot_manifest_entry=shot_manifest_entry,
                    fps=l4_2_fps,
                    keep_audio=l4_2_keep_audio,
                    allow_audio_for_lipsync=l4_2_allow_audio_for_lipsync,
                    model=l4_2_model,
                    thinking_level=l4_2_thinking_level,
                    resolution="high",
                    service_tier=l4_2_service_tier,
                    allow_standard_fallback=l4_2_allow_standard_fallback,
                    episode=episode,
                    eye=eye_client,
                    usage_log_path=usage_log,
                    out_json=out_root / f"{shot_id}_l4_2_dynamic_qc.json",
                    profile=profile_spec.profile_id,
                    expected_aspect_ratio=resolved_expected_ar,
                )
    finally:
        if own_gpt and gpt_client is not None:
            gpt_client.close()
        if own_eye and eye_client is not None:
            eye_client.close()

    overall_pass, final_verdict, fixes = _aggregate_shot_verdict(
        static_kf=static_kf_res,
        l4_1=l4_1_res,
        l4_2=l4_2_res,
    )
    p0_total = sum(
        int(x.get("p0_block_count", 0))
        for x in (static_kf_res, l4_1_res, l4_2_res)
        if isinstance(x, dict)
    )
    p1_total = sum(
        int(x.get("p1_warn_count", 0))
        for x in (static_kf_res, l4_1_res, l4_2_res)
        if isinstance(x, dict)
    )

    report.update({
        "final_pass": overall_pass,
        "overall_pass": overall_pass,
        "final_verdict": final_verdict,
        "gate_summary": {
            "static_keyframes_pass": None if static_kf_res is None else bool(static_kf_res["overall_pass"]),
            "l4_1_static_pass": None if l4_1_res is None else bool(l4_1_res["overall_pass"]),
            "l4_2_dynamic_pass": None if l4_2_res is None else bool(l4_2_res["overall_pass"]),
            "l4_2_skipped_reason": l4_2_skipped_reason,
            "p0_block_count": p0_total,
            "p1_warn_count": p1_total,
        },
        "ab_split_video": ab_meta,
        "static_keyframe_qc": _sanitize_for_json(static_kf_res) if static_kf_res else None,
        "l4_1_static_qc": _sanitize_for_json(l4_1_res) if l4_1_res else None,
        "l4_2_dynamic_qc": _sanitize_for_json(l4_2_res) if l4_2_res else None,
        "actionable_fixes": fixes,
    })
    _write_json_atomic(report_path, report)
    # Also write canonical qc_report.json pointer for single-shot convenience
    if write_canonical_pointer:
        _write_json_atomic(out_root / "qc_report.json", report)
    return report


def run_batch_qc(
    manifest_json: str | Path,
    out_dir: str | Path,
    *,
    force: bool = False,
    stop_on_l4_1_fail: bool = False,
    run_l4_1: bool = True,
    run_l4_2: bool = True,
    l4_2_bypass_on_high_l4_1: bool = True,
    l4_2_service_tier: str = "flex",
    l4_2_allow_standard_fallback: bool = False,
    l4_2_allow_audio_for_lipsync: bool = False,
    qc_workers: int = DEFAULT_QC_WORKERS,
    episode: str = "",
    gpt_model: str = DEFAULT_GPT_VISION_MODEL,
    gpt_reasoning_effort: str | None = DEFAULT_GPT_VISION_REASONING_EFFORT,
    l4_2_model: str = DEFAULT_L3_L4_MODEL,
    l4_2_thinking_level: str = DEFAULT_THINKING_BY_STAGE["L4-2"],
    profile: str | None = None,
    expected_aspect_ratio: str | None = None,
    orig_aspect_label: str = "16:9",
    layout: str = "hstack",
) -> dict[str, Any]:
    """Batch Phase 2 QC runner with skip-completed + concurrent workers + JSONL checkpoint ledger."""
    if not 1 <= int(qc_workers) <= 6:
        raise ValueError("批量质检线程数 --qc-workers 须在 1–6")
    spec_path = Path(manifest_json).resolve()
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    items = spec.get("items") if isinstance(spec, dict) else spec
    if not isinstance(items, list) or not items:
        raise ValueError(f"批量质检清单为空或格式错误：{spec_path}")
    default_episode = episode or (str(spec.get("episode_id") or "") if isinstance(spec, dict) else "")
    batch_profile_spec = resolve_historical_profile(
        profile,
        target_aspect_ratio=expected_aspect_ratio,
        manifest=spec if isinstance(spec, dict) else None,
    )

    out_root = Path(out_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    progress_jsonl = out_root / "qc_progress.jsonl"
    usage_log = out_root / "video_eye_usage.jsonl"

    ordered_reports: list[dict[str, Any] | None] = [None] * len(items)
    pending: list[tuple[int, dict[str, Any]]] = []
    skipped = 0
    progress_lock = threading.Lock()

    for idx, item in enumerate(items):
        shot_id = str(item["shot_id"])
        existing = out_root / f"{shot_id}_qc_report.json"
        if existing.is_file() and not force:
            cached = json.loads(existing.read_text(encoding="utf-8"))
            if cached.get("l4_0_preflight") is not None:
                ordered_reports[idx] = cached
                skipped += 1
                _log(f"[{shot_id}] 跳过已完成质检报告（{cached.get('final_verdict')}）")
                continue
        pending.append((idx, item))

    gpt_client = OpenAIApiAdapter(model_hint=gpt_model, reasoning_effort=gpt_reasoning_effort) if run_l4_1 else None
    eye_client = VideoEyeClient(usage_log_path=usage_log) if run_l4_2 else None

    def _process_one(idx: int, item: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        shot_id = str(item["shot_id"])
        lighting_bible = _load_optional_json(item.get("lighting_bible_json")) if isinstance(item.get("lighting_bible_json"), (str, Path)) else item.get("lighting_bible")
        shot_prod = _load_optional_json(item.get("shot_production_json")) if isinstance(item.get("shot_production_json"), (str, Path)) else item.get("shot_production")
        rep = run_shot_full_qc(
            shot_id=shot_id,
            orig_video=item["orig_video"],
            gen_video=item["gen_video"],
            out_dir=out_root,
            orig_start_sec=item.get("orig_start_sec"),
            orig_end_sec=item.get("orig_end_sec"),
            gen_start_sec=item.get("gen_start_sec"),
            gen_end_sec=item.get("gen_end_sec"),
            trim_handle_sec=float(item.get("trim_handle_sec", 0.0)),
            target_height=int(item.get("target_height", DEFAULT_SPLIT_HEIGHT)),
            target_fps=item.get("target_fps"),
            align_mode=str(item.get("align_mode", "orig")),
            audio_source=str(item.get("audio_source", "orig")),
            portrait_refs=item.get("portrait_refs"),
            lighting_bible=lighting_bible,
            shot_production=shot_prod,
            shot_manifest_entry=item.get("shot_manifest_entry"),
            orig_first_16x9=item.get("orig_first_16x9"),
            gen_first_9x16=item.get("gen_first") or item.get("gen_first_9x16") or item.get("gen_first_16x9"),
            orig_last_16x9=item.get("orig_last_16x9"),
            gen_last_9x16=item.get("gen_last") or item.get("gen_last_9x16") or item.get("gen_last_16x9"),
            scene_anchor_9x16=item.get("scene_anchor") or item.get("scene_anchor_9x16") or item.get("scene_anchor_16x9"),
            expected_aspect_ratio=item.get("expected_aspect_ratio") or batch_profile_spec.target_aspect_ratio,
            orig_aspect_label=str(item.get("orig_aspect_label") or orig_aspect_label),
            profile=item.get("profile") or item.get("remake_profile") or batch_profile_spec.profile_id,
            layout=str(item.get("layout") or layout),
            run_static_keyframes=bool(item.get("run_static_keyframes", False)),
            run_l4_1=run_l4_1,
            run_l4_2=run_l4_2,
            stop_on_l4_1_fail=stop_on_l4_1_fail,
            l4_2_bypass_on_high_l4_1=l4_2_bypass_on_high_l4_1,
            l4_2_fps=item.get("l4_2_fps"),
            expected_duration_sec=item.get("expected_duration_sec"),
            duration_tol_sec=item.get("duration_tol_sec", 0.5),
            l4_2_keep_audio=bool(item.get("l4_2_keep_audio", False)),
            l4_2_allow_audio_for_lipsync=bool(item.get("l4_2_allow_audio_for_lipsync", l4_2_allow_audio_for_lipsync)),
            l4_2_model=l4_2_model,
            l4_2_thinking_level=l4_2_thinking_level,
            l4_2_service_tier=str(item.get("l4_2_service_tier", l4_2_service_tier)),
            l4_2_allow_standard_fallback=bool(item.get("l4_2_allow_standard_fallback", l4_2_allow_standard_fallback)),
            episode=str(item.get("episode") or default_episode),
            write_canonical_pointer=False,
            gpt_model=gpt_model,
            gpt_reasoning_effort=gpt_reasoning_effort,
            gpt_adapter=gpt_client,
            eye=eye_client,
            usage_log_path=usage_log,
        )
        with progress_lock:
            _append_jsonl(progress_jsonl, {
                "timestamp": _utc_now(),
                "shot_id": shot_id,
                "overall_pass": rep["overall_pass"],
                "final_verdict": rep["final_verdict"],
                "p0_block_count": rep["gate_summary"]["p0_block_count"],
                "l4_2_skipped_reason": rep["gate_summary"].get("l4_2_skipped_reason"),
                "report_path": rep["report_path"],
            })
        return idx, rep

    try:
        workers = int(qc_workers)
        if workers == 1 or len(pending) < 2:
            for idx, item in pending:
                res_idx, rep = _process_one(idx, item)
                ordered_reports[res_idx] = rep
        else:
            with ThreadPoolExecutor(max_workers=min(workers, len(pending))) as pool:
                futures = {pool.submit(_process_one, idx, item): idx for idx, item in pending}
                try:
                    for fut in as_completed(futures):
                        res_idx, rep = fut.result()
                        ordered_reports[res_idx] = rep
                except BaseException:
                    for fut in futures:
                        fut.cancel()
                    raise
    finally:
        if gpt_client is not None:
            gpt_client.close()
        if eye_client is not None:
            eye_client.close()

    reports = [r for r in ordered_reports if isinstance(r, dict)]

    passed_ids = [r["shot_id"] for r in reports if r.get("overall_pass")]
    failed_ids = [r["shot_id"] for r in reports if not r.get("overall_pass")]
    retry_video_ids = [r["shot_id"] for r in reports if r.get("final_verdict") == "RETRY_VIDEO"]
    redo_frames_ids = [r["shot_id"] for r in reports if r.get("final_verdict") == "REDO_FRAMES"]

    summary = {
        "schema_version": f"{batch_profile_spec.profile_id}_qc_summary_v1",
        "profile": batch_profile_spec.profile_id,
        "target_aspect_ratio": batch_profile_spec.target_aspect_ratio,
        "created_at": _utc_now(),
        "total_shots": len(reports),
        "skipped_cached": skipped,
        "passed_count": len(passed_ids),
        "failed_count": len(failed_ids),
        "passed_shots": passed_ids,
        "failed_shots": failed_ids,
        "retry_video_shots": retry_video_ids,
        "redo_frames_shots": redo_frames_ids,
        "gemini_video_usage": summarize_usage_log(usage_log),
        "reports": [
            {
                "shot_id": r["shot_id"],
                "overall_pass": r["overall_pass"],
                "final_verdict": r["final_verdict"],
                "report_path": r["report_path"],
            }
            for r in reports
        ],
    }
    _write_json_atomic(out_root / "qc_summary.json", summary)
    return summary


# ---------------------------------------------------------------------------
# CLI subcommands registered into ext_bridge.py
# ---------------------------------------------------------------------------

def build_ab_preview_reel(
    batch_json: str | Path,
    *,
    out_video: str | Path,
    out_dir: str | Path | None = None,
    scene_id_filter: str | None = None,
    target_height: int = DEFAULT_SPLIT_HEIGHT,
    target_fps: float = DEFAULT_VIDEO_FPS,
    audio_source: str = "orig",
    crf: int = 20,
    orig_aspect_label: str = "16:9",
    expected_aspect_ratio: str | None = None,
    profile: str | None = None,
    layout: str = "hstack",
) -> dict[str, Any]:
    """Free local P4 delivery workflow: run L4-0 preflight on every shot + concat burned-in AB preview reel.

    Eliminates redundant L4-1 / L4-2 paid AI video QC calls when the director reviews final footage directly.
    """
    raw = json.loads(Path(batch_json).resolve().read_text(encoding="utf-8"))
    items = raw.get("shots") if isinstance(raw, dict) else raw
    if not isinstance(items, list) or not items:
        raise ValueError("batch_json 必须包含非空 shots 列表")
    reel_profile = resolve_historical_profile(
        profile,
        target_aspect_ratio=expected_aspect_ratio,
        manifest=raw if isinstance(raw, dict) else None,
    )
    resolved_expected_ar = reel_profile.target_aspect_ratio
    if scene_id_filter:
        items = [it for it in items if str(it.get("scene_id") or "") == scene_id_filter]
        if not items:
            raise ValueError(f"batch_json 中未找到场次 scene_id={scene_id_filter!r} 的镜头")

    out_mp4 = Path(out_video).resolve()
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    work_dir = Path(out_dir).resolve() if out_dir else (out_mp4.parent / f"{out_mp4.stem}_parts")
    work_dir.mkdir(parents=True, exist_ok=True)

    l4_0_results: list[dict[str, Any]] = []
    part_entries: list[dict[str, Any]] = []
    timeline_cursor = 0.0

    for idx, item in enumerate(items, start=1):
        sid = str(item["shot_id"])
        orig_v = item["orig_video"]
        gen_v = item["gen_video"]
        o_start = item.get("orig_start_sec")
        o_end = item.get("orig_end_sec")
        preflight = run_l4_0_local_preflight(
            gen_v,
            orig_video=orig_v,
            orig_start_sec=o_start,
            orig_end_sec=o_end,
            expected_duration_sec=item.get("expected_duration_sec"),
            expected_aspect_ratio=str(item.get("expected_aspect_ratio") or resolved_expected_ar),
            effective_keep_window_sec=item.get("effective_keep_window_sec"),
            start_frame_ref=item.get("start_frame_ref") or item.get("gen_first") or item.get("gen_first_9x16") or item.get("gen_first_16x9"),
        )
        l4_0_results.append({"shot_id": sid, "scene_id": item.get("scene_id", ""), **preflight})
        part_mp4 = work_dir / f"{idx:03d}_{sid}_ab.mp4"
        split_meta = build_ab_split_video(
            orig_v,
            gen_v,
            part_mp4,
            shot_id=sid,
            orig_start_sec=o_start,
            orig_end_sec=o_end,
            gen_start_sec=item.get("gen_start_sec"),
            gen_end_sec=item.get("gen_end_sec"),
            trim_handle_sec=float(item.get("trim_handle_sec") or 0.0),
            target_height=target_height,
            target_fps=target_fps,
            align_mode=str(item.get("align_mode") or "orig"),
            audio_source=audio_source,
            overlay_labels=True,
            crf=crf,
            orig_aspect_label=str(item.get("orig_aspect_label") or orig_aspect_label),
            gen_aspect_label=str(item.get("expected_aspect_ratio") or resolved_expected_ar),
            layout=str(item.get("layout") or layout),
        )
        dur = float(split_meta.get("duration_sec") or 0.0)
        part_entries.append({
            "shot_id": sid,
            "scene_id": item.get("scene_id", ""),
            "part_video": str(part_mp4),
            "reel_start_sec": round(timeline_cursor, 3),
            "reel_end_sec": round(timeline_cursor + dur, 3),
            "duration_sec": round(dur, 3),
            "has_audio": bool(split_meta.get("audio_included")),
            "l4_0_passed": bool(preflight["passed"]),
            "l4_0_hard_fail_reasons": preflight["hard_fail_reasons"],
        })
        timeline_cursor += dur

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("系统未找到 ffmpeg，无法拼接整集/按场 AB 对比预览片")

    if len(part_entries) == 1:
        shutil.copy2(part_entries[0]["part_video"], out_mp4)
    else:
        all_have_audio = all(p["has_audio"] for p in part_entries)
        none_have_audio = all(not p["has_audio"] for p in part_entries)
        if all_have_audio or none_have_audio:
            concat_txt = work_dir / "concat_list.txt"
            concat_lines = [
                f"file '{Path(p['part_video']).as_posix().replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'"
                for p in part_entries
            ]
            concat_txt.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
            cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(concat_txt),
                "-c", "copy", "-movflags", "+faststart", str(out_mp4),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if res.returncode != 0:
                # Fallback to filter concat re-encode if stream params differ slightly
                _concat_parts_filter_reencode(ffmpeg, part_entries, out_mp4, crf=crf, include_audio=all_have_audio)
        else:
            _concat_parts_filter_reencode(ffmpeg, part_entries, out_mp4, crf=crf, include_audio=True)

    failed_l4_0 = [r["shot_id"] for r in l4_0_results if not r["passed"]]
    summary = {
        "status": "ok",
        "profile": reel_profile.profile_id,
        "target_aspect_ratio": resolved_expected_ar,
        "layout": layout,
        "mode": "local_l4_0_and_ab_preview",
        "api_cost_usd": 0.0,
        "scene_id_filter": scene_id_filter,
        "preview_video": str(out_mp4),
        "total_shots": len(part_entries),
        "total_duration_sec": round(timeline_cursor, 3),
        "l4_0_passed_count": len(l4_0_results) - len(failed_l4_0),
        "l4_0_failed_count": len(failed_l4_0),
        "l4_0_failed_shots": failed_l4_0,
        "timeline": part_entries,
        "l4_0_reports": l4_0_results,
    }
    _write_json_atomic(work_dir / "ab_preview_manifest.json", summary)
    return summary


def _concat_parts_filter_reencode(
    ffmpeg: str,
    part_entries: list[dict[str, Any]],
    out_mp4: Path,
    *,
    crf: int = 20,
    include_audio: bool = True,
) -> None:
    cmd: list[str] = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
    filter_parts: list[str] = []
    concat_inputs: list[str] = []
    for idx, p in enumerate(part_entries):
        cmd.extend(["-i", p["part_video"]])
        if include_audio:
            if p["has_audio"]:
                filter_parts.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo[a{idx}]")
            else:
                dur = max(0.1, float(p["duration_sec"] or 1.0))
                filter_parts.append(f"anullsrc=r=48000:cl=stereo:d={dur:.3f}[a{idx}]")
            concat_inputs.append(f"[{idx}:v][a{idx}]")
        else:
            concat_inputs.append(f"[{idx}:v]")

    if include_audio:
        filter_parts.append(f"{''.join(concat_inputs)}concat=n={len(part_entries)}:v=1:a=1[vout][aout]")
        cmd.extend([
            "-filter_complex", ";".join(filter_parts),
            "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out_mp4),
        ])
    else:
        filter_parts.append(f"{''.join(concat_inputs)}concat=n={len(part_entries)}:v=1:a=0[vout]")
        cmd.extend([
            "-filter_complex", ";".join(filter_parts),
            "-map", "[vout]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p",
            "-an", "-movflags", "+faststart", str(out_mp4),
        ])
    subprocess.run(cmd, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")


def _cmd_hist_ab_split(args: argparse.Namespace) -> int:
    spec = resolve_historical_profile(getattr(args, "profile", None), target_aspect_ratio=args.expected_aspect)
    meta = build_ab_split_video(
        args.orig_video,
        args.gen_video,
        args.out_video,
        shot_id=args.shot_id,
        orig_start_sec=args.orig_start,
        orig_end_sec=args.orig_end,
        gen_start_sec=args.gen_start,
        gen_end_sec=args.gen_end,
        trim_handle_sec=float(args.trim_handle),
        target_height=int(args.height),
        target_fps=args.fps,
        align_mode=args.align_mode,
        audio_source=args.audio_source,
        overlay_labels=not bool(args.no_labels),
        crf=int(args.crf),
        orig_aspect_label=args.orig_aspect,
        gen_aspect_label=spec.target_aspect_ratio,
        layout=getattr(args, "layout", "hstack"),
    )
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    return 0


def _cmd_hist_ab_preview(args: argparse.Namespace) -> int:
    summary = build_ab_preview_reel(
        args.batch_json,
        out_video=args.out_video,
        out_dir=args.out_dir,
        scene_id_filter=args.scene_id,
        target_height=int(args.height),
        target_fps=float(args.fps),
        audio_source=args.audio_source,
        crf=int(args.crf),
        orig_aspect_label=args.orig_aspect,
        expected_aspect_ratio=args.expected_aspect,
        profile=getattr(args, "profile", None),
        layout=getattr(args, "layout", "hstack"),
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.fail_on_l4_0_reject and summary.get("l4_0_failed_count", 0) > 0:
        return 2
    return 0


def _cmd_hist_qc_frames(args: argparse.Namespace) -> int:
    lighting_bible = _load_optional_json(args.lighting_bible)
    shot_prod = _load_optional_json(args.shot_production)
    if isinstance(shot_prod, dict) and isinstance(shot_prod.get("shots"), list):
        shot_prod = next((s for s in shot_prod["shots"] if s.get("shot_id") == args.shot_id), None)
    res = review_static_keyframes_gpt(
        shot_id=args.shot_id,
        orig_first_16x9=args.orig_first,
        gen_first_9x16=args.gen_first,
        orig_last_16x9=args.orig_last,
        gen_last_9x16=args.gen_last,
        portrait_refs=args.portrait or [],
        scene_anchor_9x16=args.scene_anchor,
        lighting_bible=lighting_bible,
        shot_production=shot_prod,
        model=args.gpt_model,
        codex_model=args.codex_model,
        reasoning_effort=args.reasoning_effort,
        qc_channel=args.qc_channel,
        out_json=args.out_json,
        profile=getattr(args, "profile", None),
        expected_aspect_ratio=getattr(args, "expected_aspect", None),
    )
    clean = _sanitize_for_json(res)
    print(json.dumps(clean, ensure_ascii=False, indent=2))
    if args.fail_on_reject and not clean.get("overall_pass"):
        return 2
    return 0


def _cmd_hist_qc_video(args: argparse.Namespace) -> int:
    lighting_bible = _load_optional_json(args.lighting_bible)
    shot_prod = _load_optional_json(args.shot_production)
    if isinstance(shot_prod, dict) and isinstance(shot_prod.get("shots"), list):
        shot_prod = next((s for s in shot_prod["shots"] if s.get("shot_id") == args.shot_id), None)
    manifest_entry = None
    if args.manifest:
        m = _load_optional_json(args.manifest)
        if isinstance(m, dict) and isinstance(m.get("shots"), list):
            manifest_entry = next((s for s in m["shots"] if s.get("shot_id") == args.shot_id), None)

    run_l4_1_flag = False if getattr(args, "l4_0_only", False) else (not bool(args.skip_l4_1))
    run_l4_2_flag = False if getattr(args, "l4_0_only", False) else (not bool(args.skip_l4_2))
    report = run_shot_full_qc(
        shot_id=args.shot_id,
        orig_video=args.orig_video,
        gen_video=args.gen_video,
        out_dir=args.out_dir,
        expected_duration_sec=args.expected_duration_sec,
        duration_tol_sec=args.duration_tol_sec,
        expected_aspect_ratio=args.expected_aspect,
        orig_aspect_label=args.orig_aspect,
        profile=getattr(args, "profile", None),
        layout=getattr(args, "layout", "hstack"),
        orig_start_sec=args.orig_start,
        orig_end_sec=args.orig_end,
        gen_start_sec=args.gen_start,
        gen_end_sec=args.gen_end,
        trim_handle_sec=float(args.trim_handle),
        target_height=int(args.height),
        target_fps=args.fps,
        align_mode=args.align_mode,
        audio_source=args.audio_source,
        portrait_refs=args.portrait or [],
        lighting_bible=lighting_bible,
        shot_production=shot_prod,
        shot_manifest_entry=manifest_entry,
        orig_first_16x9=args.orig_first,
        gen_first_9x16=args.gen_first,
        orig_last_16x9=args.orig_last,
        gen_last_9x16=args.gen_last,
        scene_anchor_9x16=args.scene_anchor,
        run_static_keyframes=bool(args.with_keyframe_qc),
        run_l4_1=run_l4_1_flag,
        run_l4_2=run_l4_2_flag,
        stop_on_l4_1_fail=bool(args.stop_on_l4_1_fail),
        l4_2_bypass_on_high_l4_1=not bool(args.force_l4_2),
        l4_2_fps=args.l4_2_fps,
        l4_2_keep_audio=bool(args.l4_2_keep_audio),
        l4_2_allow_audio_for_lipsync=bool(args.keep_audio_for_lipsync),
        l4_2_model=args.l4_2_model,
        l4_2_thinking_level=args.l4_2_thinking_level,
        l4_2_service_tier=args.service_tier,
        l4_2_allow_standard_fallback=bool(args.allow_standard_fallback),
        episode=str(args.episode or ""),
        gpt_model=args.gpt_model,
        gpt_reasoning_effort=args.gpt_reasoning_effort,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.fail_on_reject and not report.get("overall_pass"):
        return 2
    return 0


def _cmd_hist_qc_batch(args: argparse.Namespace) -> int:
    run_l4_1_flag = False if getattr(args, "l4_0_only", False) else (not bool(args.skip_l4_1))
    run_l4_2_flag = False if getattr(args, "l4_0_only", False) else (not bool(args.skip_l4_2))
    summary = run_batch_qc(
        args.batch_json,
        args.out_dir,
        force=bool(args.force),
        stop_on_l4_1_fail=bool(args.stop_on_l4_1_fail),
        run_l4_1=run_l4_1_flag,
        run_l4_2=run_l4_2_flag,
        l4_2_bypass_on_high_l4_1=not bool(args.force_l4_2),
        l4_2_service_tier=args.service_tier,
        l4_2_allow_standard_fallback=bool(args.allow_standard_fallback),
        l4_2_allow_audio_for_lipsync=bool(args.keep_audio_for_lipsync),
        qc_workers=int(args.qc_workers),
        episode=str(args.episode or ""),
        gpt_model=args.gpt_model,
        gpt_reasoning_effort=args.gpt_reasoning_effort,
        l4_2_model=args.l4_2_model,
        l4_2_thinking_level=args.l4_2_thinking_level,
        profile=getattr(args, "profile", None),
        expected_aspect_ratio=getattr(args, "expected_aspect", None),
        orig_aspect_label=getattr(args, "orig_aspect", "16:9"),
        layout=getattr(args, "layout", "hstack"),
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.fail_on_reject and summary.get("failed_count", 0) > 0:
        return 2
    return 0


def register_subcommands(subparsers: argparse._SubParsersAction) -> None:
    """Register AB split-screen and three-stage QC commands in ext_bridge.py."""
    p_split = subparsers.add_parser(
        "hist-ab-split",
        help="[historical_9x16] 生成 16:9 原片与 9:16 新片等高无变形左右 AB 分屏压片（保留原音轨与时间码）",
    )
    p_split.add_argument("--shot-id", required=True)
    p_split.add_argument("--orig-video", required=True)
    p_split.add_argument("--gen-video", required=True)
    p_split.add_argument("--out-video", required=True)
    p_split.add_argument("--orig-start", type=float)
    p_split.add_argument("--orig-end", type=float)
    p_split.add_argument("--gen-start", type=float)
    p_split.add_argument("--gen-end", type=float)
    p_split.add_argument("--trim-handle", type=float, default=0.0, help="截除右侧 veo-lite 尾部余量秒数")
    p_split.add_argument("--height", type=int, default=DEFAULT_SPLIT_HEIGHT)
    p_split.add_argument("--fps", type=float)
    p_split.add_argument("--align-mode", default="orig", choices=["orig", "shortest"])
    p_split.add_argument("--audio-source", default="orig", choices=["orig", "gen", "none"])
    p_split.add_argument("--no-labels", action="store_true")
    p_split.add_argument("--crf", type=int, default=18)
    p_split.add_argument("--orig-aspect", default="16:9", help="原片画幅标签（默认 16:9）")
    p_split.add_argument("--expected-aspect", default=None, help="生成片画幅标签（默认按 --profile 推导：historical_9x16->9:16, historical_16x9->16:9）")
    p_split.add_argument("--profile", choices=VALID_HISTORICAL_PROFILES, default=None, help="历史复刻流派（historical_9x16 / historical_16x9）")
    p_split.add_argument("--layout", choices=["hstack", "vstack"], default="hstack", help="AB 分屏布局（hstack 左右等高 / vstack 上下等宽）")
    p_split.set_defaults(func=_cmd_hist_ab_split)

    p_preview = subparsers.add_parser(
        "hist-ab-preview",
        help="[historical_9x16|historical_16x9 · P4默认0费用] 全集/按场免费本地 L4-0 硬检 + 拼接烧录镜号/时间码 AB 对比预览片直交人眼",
    )
    p_preview.add_argument("--batch-json", required=True, help="镜头批次清单 JSON（含 shot_id/orig_video/gen_video 等）")
    p_preview.add_argument("--out-video", required=True, help="输出拼接后的 AB 对比预览片 .mp4")
    p_preview.add_argument("--out-dir", help="可选：单镜分片与 ab_preview_manifest.json 落盘目录")
    p_preview.add_argument("--scene-id", help="可选：仅拼接指定场次（如 SC01）")
    p_preview.add_argument("--height", type=int, default=DEFAULT_SPLIT_HEIGHT)
    p_preview.add_argument("--fps", type=float, default=DEFAULT_VIDEO_FPS, help="输出预览片帧率（默认 24.0fps）")
    p_preview.add_argument("--audio-source", default="orig", choices=["orig", "gen", "none"])
    p_preview.add_argument("--crf", type=int, default=20)
    p_preview.add_argument("--orig-aspect", default="16:9")
    p_preview.add_argument("--expected-aspect", default=None)
    p_preview.add_argument("--profile", choices=VALID_HISTORICAL_PROFILES, default=None, help="历史复刻流派（默认自动继承清单或 historical_9x16）")
    p_preview.add_argument("--layout", choices=["hstack", "vstack"], default="hstack", help="AB 分屏布局（hstack 左右 / vstack 上下）")
    p_preview.add_argument("--fail-on-l4-0-reject", action="store_true", help="若有镜头未通过免费 L4-0 硬检返回退出码 2")
    p_preview.set_defaults(func=_cmd_hist_ab_preview)

    p_kf = subparsers.add_parser(
        "hist-qc-frames",
        help="[historical_9x16|historical_16x9] P2 静态首尾帧多图审图门禁（默认 api_vision，可选 codex_sol_bridge）",
    )
    p_kf.add_argument("--shot-id", required=True)
    p_kf.add_argument("--profile", choices=VALID_HISTORICAL_PROFILES, default=None, help="历史复刻流派（historical_9x16 / historical_16x9）")
    p_kf.add_argument("--expected-aspect", choices=["9:16", "16:9"], default=None, help="待审目标画幅（与 --profile 联动）")
    p_kf.add_argument("--orig-first", required=True, help="16:9 原片首帧 PNG")
    p_kf.add_argument("--gen-first", required=True, help="待审重绘首帧 PNG（9:16 或 16:9）")
    p_kf.add_argument("--orig-last", help="可选：16:9 原片尾帧 PNG")
    p_kf.add_argument("--gen-last", help="可选：待审重绘尾帧 PNG（9:16 或 16:9）")
    p_kf.add_argument("--portrait", action="append", help="历史人物参考肖像（可重复指定，最多 3 张）")
    p_kf.add_argument("--scene-anchor", help="可选：本场基准帧 PNG（9:16 或 16:9）")
    p_kf.add_argument("--lighting-bible", help="可选：L2 scene_XX_lighting.json")
    p_kf.add_argument("--shot-production", help="可选：L3 shot_XX_production.json 或 shots_production_merged.json")
    p_kf.add_argument("--qc-channel", default=DEFAULT_STATIC_QC_CHANNEL, choices=["codex_sol_bridge", "api_vision"], help="审图通道（默认 api_vision，可选 codex_sol_bridge）")
    p_kf.add_argument("--codex-model", default=DEFAULT_CODEX_SOL_MODEL, help="codex_sol_bridge 模型（默认 gpt-6.2-sol）")
    p_kf.add_argument("--gpt-model", default=DEFAULT_GPT_VISION_MODEL)
    p_kf.add_argument("--reasoning-effort", default=DEFAULT_GPT_VISION_REASONING_EFFORT, choices=_GPT_REASONING_EFFORTS)
    p_kf.add_argument("--out-json", help="落盘 JSON 路径")
    p_kf.add_argument("--fail-on-reject", action="store_true", help="未通过时返回退出码 2")
    p_kf.set_defaults(func=_cmd_hist_qc_frames)

    p_vid = subparsers.add_parser(
        "hist-qc-video",
        help="[historical_9x16 · 按需可选 AI 复核] 单镜成片质检（P4 默认请优先用 0 费用 hist-ab-preview）",
    )
    p_vid.add_argument("--shot-id", required=True)
    p_vid.add_argument("--orig-video", required=True)
    p_vid.add_argument("--gen-video", required=True)
    p_vid.add_argument("--out-dir", required=True)
    p_vid.add_argument("--orig-start", type=float)
    p_vid.add_argument("--orig-end", type=float)
    p_vid.add_argument("--gen-start", type=float)
    p_vid.add_argument("--gen-end", type=float)
    p_vid.add_argument("--trim-handle", type=float, default=0.0)
    p_vid.add_argument("--expected-duration-sec", type=float, help="仅显式指定时按生成原片目标时长校验")
    p_vid.add_argument("--duration-tol-sec", type=float, default=0.5)
    p_vid.add_argument("--orig-aspect", default="16:9", help="原片画幅标签（默认 16:9）")
    p_vid.add_argument("--expected-aspect", default=None, help="生成片预期画幅（默认按 --profile 推导：historical_9x16->9:16, historical_16x9->16:9）")
    p_vid.add_argument("--profile", choices=VALID_HISTORICAL_PROFILES, default=None, help="历史复刻流派（historical_9x16 / historical_16x9）")
    p_vid.add_argument("--layout", choices=["hstack", "vstack"], default="hstack", help="AB 分屏布局（hstack 左右 / vstack 上下）")
    p_vid.add_argument("--height", type=int, default=DEFAULT_SPLIT_HEIGHT)
    p_vid.add_argument("--fps", type=float)
    p_vid.add_argument("--align-mode", default="orig", choices=["orig", "shortest"])
    p_vid.add_argument("--audio-source", default="orig", choices=["orig", "gen", "none"])
    p_vid.add_argument("--portrait", action="append")
    p_vid.add_argument("--lighting-bible")
    p_vid.add_argument("--shot-production")
    p_vid.add_argument("--manifest", help="可选：shots_manifest.json（用于高动镜 L4-2 自动提至 4.5 FPS）")
    p_vid.add_argument("--with-keyframe-qc", action="store_true", help="联动执行静态首尾帧审图")
    p_vid.add_argument("--orig-first")
    p_vid.add_argument("--gen-first")
    p_vid.add_argument("--orig-last")
    p_vid.add_argument("--gen-last")
    p_vid.add_argument("--scene-anchor")
    p_vid.add_argument("--l4-0-only", action="store_true", help="仅跑免费本地 L4-0 硬检（跳过 L4-1/L4-2）")
    p_vid.add_argument("--skip-l4-1", action="store_true")
    p_vid.add_argument("--skip-l4-2", action="store_true")
    p_vid.add_argument("--stop-on-l4-1-fail", action="store_true", help="L4-1 静态未通过时提前拦截，跳过 L4-2 省费")
    p_vid.add_argument("--force-l4-2", action="store_true", help="禁用 L4-1 高分非高危直通阀，强制执行 L4-2 动态精检")
    p_vid.add_argument("--l4-2-fps", type=float)
    p_vid.add_argument("--l4-2-keep-audio", action="store_true", help=argparse.SUPPRESS)
    p_vid.add_argument("--keep-audio-for-lipsync", action="store_true", help="仅查口型同步时显式保留 L4-2 音轨")
    p_vid.add_argument("--service-tier", choices=("flex", "standard"), default="flex", help="官方 Gemini L4-2 档位（默认 flex 5 折）")
    p_vid.add_argument("--allow-standard-fallback", action="store_true", help="Flex 两次重试耗尽后显式允许切 standard 原价")
    p_vid.add_argument("--episode", help="可选：分集标识（写入官方 Gemini 全局用量账本）")
    p_vid.add_argument("--l4-2-model", default=DEFAULT_L3_L4_MODEL)
    p_vid.add_argument("--l4-2-thinking-level", default=DEFAULT_THINKING_BY_STAGE["L4-2"], choices=["medium"])
    p_vid.add_argument("--gpt-model", default=DEFAULT_GPT_VISION_MODEL)
    p_vid.add_argument("--gpt-reasoning-effort", default=DEFAULT_GPT_VISION_REASONING_EFFORT, choices=_GPT_REASONING_EFFORTS)
    p_vid.add_argument("--fail-on-reject", action="store_true", help="未通过时返回退出码 2")
    p_vid.set_defaults(func=_cmd_hist_qc_video)

    p_batch = subparsers.add_parser(
        "hist-qc-batch",
        help="[historical_9x16] 批量成片双层质检（断点跳过已完成 + 并发 + JSONL 进度 + qc_summary.json）",
    )
    p_batch.add_argument("--batch-json", required=True)
    p_batch.add_argument("--out-dir", required=True)
    p_batch.add_argument("--profile", choices=VALID_HISTORICAL_PROFILES, default=None, help="历史复刻流派（默认继承清单或 historical_9x16）")
    p_batch.add_argument("--orig-aspect", default="16:9", help="原片画幅标签（默认 16:9）")
    p_batch.add_argument("--expected-aspect", default=None, help="生成片预期画幅（默认按 --profile 推导）")
    p_batch.add_argument("--layout", choices=["hstack", "vstack"], default="hstack", help="AB 分屏布局（hstack 左右 / vstack 上下）")
    p_batch.add_argument("--force", action="store_true")
    p_batch.add_argument("--stop-on-l4-1-fail", action="store_true")
    p_batch.add_argument("--force-l4-2", action="store_true", help="禁用 L4-1 高分非高危直通阀，全量执行 L4-2")
    p_batch.add_argument("--l4-0-only", action="store_true", help="仅跑免费本地 L4-0 硬检（跳过 L4-1/L4-2）")
    p_batch.add_argument("--skip-l4-1", action="store_true")
    p_batch.add_argument("--skip-l4-2", action="store_true")
    p_batch.add_argument("--keep-audio-for-lipsync", action="store_true", help="仅查口型同步时显式保留 L4-2 音轨")
    p_batch.add_argument("--service-tier", choices=("flex", "standard"), default="flex", help="官方 Gemini L4-2 档位（默认 flex 5 折）")
    p_batch.add_argument("--allow-standard-fallback", action="store_true")
    p_batch.add_argument("--qc-workers", type=int, choices=range(1, 7), default=DEFAULT_QC_WORKERS, help="批量质检并发线程数（1-6，默认 3）")
    p_batch.add_argument("--episode", help="可选：分集标识（写入官方 Gemini 全局用量账本）")
    p_batch.add_argument("--gpt-model", default=DEFAULT_GPT_VISION_MODEL)
    p_batch.add_argument("--gpt-reasoning-effort", default=DEFAULT_GPT_VISION_REASONING_EFFORT, choices=_GPT_REASONING_EFFORTS)
    p_batch.add_argument("--l4-2-model", default=DEFAULT_L3_L4_MODEL)
    p_batch.add_argument("--l4-2-thinking-level", default=DEFAULT_THINKING_BY_STAGE["L4-2"], choices=["medium"])
    p_batch.add_argument("--fail-on-reject", action="store_true")
    p_batch.set_defaults(func=_cmd_hist_qc_batch)
