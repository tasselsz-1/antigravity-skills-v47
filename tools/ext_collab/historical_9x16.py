#!/usr/bin/env python3
"""Historical 16:9->9:16 1:1 remake pipeline (`--profile historical_9x16`) for 0agy.

Implements deterministic cutting/extraction, OpenCV motion & flicker FPS boosting,
engine-aligned long-shot splitting (`omni-1.2-flash` 3-10s / `veo-lite` 4/6/8s),
pure Gemini 4 L1->L2->L3 orchestration via `video_eye.py`, and production CSV export.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ext_collab.official_gemini_ledger import (
    _ledger_lock,
    check_official_gemini_budget,
    summarize_official_gemini_ledger,
)
from ext_collab.historical_9x16_v2 import (
    DEFAULT_FRAME_PROMPTS_CHANNEL,
    DEFAULT_FRAME_PROMPTS_MODE,
    apply_cut_anomalies,
    detect_suspect_internal_cuts,
    export_agy_frame_prompt_packs,
    generate_static_frame_prompts,
    ingest_agy_frame_prompts,
    render_l1_deliverables,
    run_codex_sol_structured_vision,
    validate_no_multi_subshot_i2v,
)
from ext_collab.historical_profiles import (
    DEFAULT_VIDEO_FPS,
    PROFILE_HISTORICAL_16X9,
    PROFILE_HISTORICAL_9X16,
    VALID_HISTORICAL_PROFILES,
    resolve_historical_profile,
)
from ext_collab.video_eye import (
    DEFAULT_L1_L2_MODEL,
    DEFAULT_L3_MODEL,
    DEFAULT_L3_L4_MODEL,
    DEFAULT_THINKING_BY_STAGE,
    FLEX_MIN_TIMEOUT_SEC,
    VideoEyeClient,
    summarize_usage_log,
)

SHORT_SCENE_MAX_SHOTS = 10
STAR_BATCH_MAX_SHOTS = 8
STAR_SCENE_BASE_FPS = 2.5
L1_EPISODE_ROOT_FPS = 2.5
FLEX_CACHE_WARMUP_MIN_RATIO = 0.75
FLEX_CACHE_FULL_EP_INPUT_THRESHOLD = 240_000
FLEX_CACHE_FULL_EP_MIN_TOKENS = 200_000


def _shot_flow_locks(
    shot: dict[str, Any],
    shot_script: dict[str, Any] | None = None,
) -> dict[str, Any]:
    locks: dict[str, Any] = {}
    duration = float(shot.get("duration_sec") or 0.0)
    if 0 < duration < 2.0:
        locks["instant_peak_at_0s"] = True
        locks["effective_keep_window_sec"] = round(duration, 3)

    handoff = (shot_script or {}).get("handoff") if isinstance(shot_script, dict) else None
    lock_end = bool(
        shot.get("lock_end_frame")
        or (isinstance(handoff, dict) and handoff.get("lock_end_frame") is True)
    )
    if shot.get("has_dialogue"):
        locks["prelocked_engine"] = "omni-1.2-flash"
    if lock_end:
        locks["prelocked_engine"] = "omni-1.2-flash"
        locks["lock_end_frame"] = True
    if locks.get("prelocked_engine") != "omni-1.2-flash" and 0 < duration < 7.85:
        locks["veo_end_frame_stripped"] = True
        locks["veo_effective_dur_sec"] = 8.0
    return locks


def _assemble_shot_prompts(
    shot: dict[str, Any], episode_bible: dict[str, Any], scene_lighting: dict[str, Any],
) -> dict[str, Any]:
    """Expand frame deltas and locked IDs for downstream image generation."""
    assembled = dict(shot)
    char_tokens = episode_bible.get("char_tokens") or {}
    char_refs = shot.get("char_refs") or []
    if not isinstance(char_tokens, dict):
        char_tokens = {}
    if not isinstance(char_refs, list):
        char_refs = []
    anchors = [
        episode_bible.get("style_anchor_en"),
        scene_lighting.get("scene_lighting_anchor_en"),
        *(char_tokens.get(ref) for ref in char_refs if isinstance(ref, str)),
    ]
    for frame in ("first", "last"):
        delta = shot.get(f"{frame}_frame_delta_en")
        if not isinstance(delta, str) or not delta.strip():
            continue
        delta = delta.strip().rstrip(" ,;")
        if delta.startswith("REUSE_PREV_FINAL_LAST_FRAME:"):
            assembled[f"{frame}_frame_prompt_en"] = delta
            continue
        normalized_delta = " ".join(delta.casefold().split())
        parts = []
        normalized = set()
        for chunk in (*anchors, delta, episode_bible.get("negative_anchor_en")):
            if not isinstance(chunk, str) or not chunk.strip():
                continue
            chunk = chunk.strip().rstrip(" ,;")
            key = " ".join(chunk.casefold().split())
            if key in normalized or (chunk != delta and key in normalized_delta):
                continue
            normalized.add(key)
            parts.append(chunk)
        assembled[f"{frame}_frame_prompt_en"] = ", ".join(parts)
    return assembled


def _ordered_jobs(worker, jobs, workers):
    if workers == 1 or len(jobs) < 2:
        return [worker(*job) for job in jobs]
    with ThreadPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
        future_indices = {pool.submit(worker, *job): index for index, job in enumerate(jobs)}
        results = [None] * len(jobs)
        try:
            for future in as_completed(future_indices):
                results[future_indices[future]] = future.result()
        except BaseException:
            for future in future_indices:
                future.cancel()
            raise
    return results


def _optional_json_object(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _resume_shot_response(path: Path, manifest_shots: list[dict[str, Any]]) -> dict[str, Any] | None:
    payload = _optional_json_object(path)
    rows = payload.get("shots") if payload else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return None
    expected = [row["shot_id"] for row in manifest_shots]
    found = [row.get("shot_id") for row in rows]
    if len(found) != len(expected) or any(not isinstance(value, str) for value in found):
        return None
    if set(found) != set(expected):
        return None
    return {"parsed_json": payload, "interaction_id": None, "usage": {}, "elapsed_sec": 0.0, "resumed": True}


def _resume_l1_response(
    path: Path,
    *,
    file_uri: str,
    model: str,
    resolution: str,
    thinking_level: str,
    fps: float,
) -> dict[str, Any] | None:
    saved = _optional_json_object(path)
    if not isinstance(saved, dict):
        return None
    has_scenes = any(isinstance(saved.get(k), list) and saved[k] for k in ("scenes", "micro_scenes"))
    if not has_scenes:
        return None
    state = saved.get("_l1_resume")
    inter_id = None
    if isinstance(state, dict):
        same_cfg = (
            state.get("file_uri") == file_uri
            and state.get("model") == model
            and state.get("resolution") == resolution
            and state.get("thinking_level") == thinking_level
            and abs(float(state.get("fps") or 0.0) - float(fps)) < 1e-3
        )
        if same_cfg and isinstance(state.get("interaction_id"), str) and state.get("interaction_id"):
            try:
                created = datetime.fromisoformat(state.get("created_at") or "")
                age = datetime.now(timezone.utc) - created
                if timedelta(0) <= age < timedelta(hours=44):
                    inter_id = state["interaction_id"]
            except (ValueError, TypeError):
                inter_id = None
    return {
        "parsed_json": {k: v for k, v in saved.items() if k != "_l1_resume"},
        "interaction_id": inter_id,
        "usage": {},
        "elapsed_sec": 0.0,
        "resumed": True,
    }


def _resume_l2_response(path: Path, file_uri: str, model: str) -> dict[str, Any] | None:
    saved = _optional_json_object(path)
    state = saved.get("_l2_resume") if saved else None
    if not isinstance(state, dict) or state.get("file_uri") != file_uri or state.get("model") != model:
        return None
    interaction_id = state.get("interaction_id")
    try:
        created = datetime.fromisoformat(state.get("created_at") or "")
        age = datetime.now(timezone.utc) - created
    except (ValueError, TypeError):
        return None
    if not isinstance(interaction_id, str) or not interaction_id or not timedelta(0) <= age < timedelta(hours=44):
        return None
    return {
        "parsed_json": {key: value for key, value in saved.items() if key != "_l2_resume"},
        "interaction_id": interaction_id, "usage": {}, "elapsed_sec": 0.0, "resumed": True,
    }

_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "historical_9x16_prompts.md"

OMNI_MAX_SEC = 10.0
OMNI_MIN_SEC = 3.0
VEO_DISCRETE_DURS = (4, 6, 8)
VEO_MAX_SEC = 8.0

DEFAULT_L3_STD_FPS = 2.5
HIGH_MOTION_L3_FPS = 5.5
EXTREME_MOTION_L3_FPS = 6.0


def _log(msg: str) -> None:
    sys.stderr.write(f"[historical_9x16] {msg}\n")
    sys.stderr.flush()


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def _parse_ratio(raw: str | None) -> float:
    if not raw or raw in ("0/0", "N/A"):
        return 0.0
    if "/" in raw:
        a, b = raw.split("/", 1)
        bf = float(b)
        return float(a) / bf if bf != 0 else 0.0
    return float(raw)


def probe_video(video_path: str | Path) -> dict[str, Any]:
    """Probe CFR/VFR, resolution, fps, duration, start_time, and audio presence via ffprobe."""
    path = Path(video_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"视频文件不存在：{path}")
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("未在 PATH 中找到 ffprobe")
    cmd = [
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=True)
    info = json.loads(proc.stdout)
    v_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not v_stream:
        raise RuntimeError(f"未检测到视频轨：{path}")
    r_fps = _parse_ratio(v_stream.get("r_frame_rate"))
    avg_fps = _parse_ratio(v_stream.get("avg_frame_rate"))
    fps = avg_fps if avg_fps > 0 else r_fps
    is_cfr = abs(r_fps - avg_fps) < 0.05 if (r_fps > 0 and avg_fps > 0) else False
    fmt = info.get("format", {})
    duration_sec = float(fmt.get("duration") or v_stream.get("duration") or 0.0)
    start_time = float(v_stream.get("start_time") or fmt.get("start_time") or 0.0)
    return {
        "video_path": str(path),
        "width": int(v_stream.get("width") or 0),
        "height": int(v_stream.get("height") or 0),
        "fps": round(fps, 4),
        "r_frame_rate": v_stream.get("r_frame_rate"),
        "avg_frame_rate": v_stream.get("avg_frame_rate"),
        "is_cfr": is_cfr,
        "duration_sec": round(duration_sec, 4),
        "start_time_sec": round(start_time, 4),
        "has_audio": a_stream is not None,
        "codec": v_stream.get("codec_name"),
    }


def extract_cfr_slice(
    src_video: str | Path,
    out_video: str | Path,
    *,
    start_sec: float | None = None,
    end_sec: float | None = None,
    target_fps: float | None = None,
    crf: int = 16,
) -> dict[str, Any]:
    """Create a 0-based PTS CFR H.264 slice without modifying the source master."""
    src = Path(src_video).resolve()
    out = Path(out_video).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("未在 PATH 中找到 ffmpeg")
    meta = probe_video(src)
    fps = float(target_fps or meta["fps"] or 25.0)
    cmd = [ffmpeg, "-y", "-v", "error"]
    if start_sec is not None and start_sec > 0:
        cmd += ["-ss", f"{float(start_sec):.3f}"]
    cmd += ["-i", str(src)]
    if end_sec is not None:
        dur = float(end_sec) - float(start_sec or 0.0)
        if dur <= 0:
            raise ValueError(f"end_sec ({end_sec}) 必须大于 start_sec ({start_sec})")
        cmd += ["-t", f"{dur:.3f}"]
    vf = f"fps={fps:.4f},setpts=PTS-STARTPTS"
    cmd += [
        "-map", "0:v:0",
        "-vf", vf,
        "-c:v", "libx264", "-preset", "fast", "-crf", str(int(crf)), "-pix_fmt", "yuv420p",
    ]
    if meta["has_audio"]:
        cmd += ["-map", "0:a:0", "-af", "asetpts=PTS-STARTPTS", "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", str(out)]
    subprocess.run(cmd, capture_output=True, text=True, check=True)
    return probe_video(out)


def _timecode_to_sec(val: str | float | int, fps: float = 25.0) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    text = str(val).strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    # HH:MM:SS:FF (EDL/SMPTE) or HH:MM:SS.ms
    m_smpte = re.fullmatch(r"(\d+):(\d+):(\d+)[:;](\d+)", text)
    if m_smpte:
        h, m, s, f = (int(x) for x in m_smpte.groups())
        return h * 3600.0 + m * 60.0 + s + (f / max(1.0, fps))
    parts = text.split(":")
    if len(parts) == 3:
        return float(parts[0]) * 3600.0 + float(parts[1]) * 60.0 + float(parts[2])
    if len(parts) == 2:
        return float(parts[0]) * 60.0 + float(parts[1])
    raise ValueError(f"无法解析时间码：{val!r}")


def load_cuts_from_file(cuts_path: str | Path, *, fps: float = 25.0) -> list[dict[str, Any]]:
    """Load deterministic physical shot cuts from JSON, CSV (Babai/DaVinci/PR), or CMX 3600 EDL."""
    path = Path(cuts_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"切点文件不存在：{path}")
    ext = path.suffix.lower()
    raw_shots: list[dict[str, Any]] = []

    if ext == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data.get("shots", data.get("cuts", [])) if isinstance(data, dict) else data
        for idx, item in enumerate(items, start=1):
            s = float(item.get("start_sec", item.get("start", 0.0)))
            e = float(item.get("end_sec", item.get("end", 0.0)))
            if e <= s:
                continue
            raw_shots.append({
                "shot_id": str(item.get("shot_id") or f"shot_{idx:03d}"),
                "start_sec": round(s, 4),
                "end_sec": round(e, 4),
                "source_scene_hint": item.get("scene") or "",
                "source_summary_hint": item.get("summary") or "",
            })
    elif ext == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            for idx, row in enumerate(reader, start=1):
                s_raw = row.get("start_sec") or row.get("Start Time (seconds)") or row.get("Record In") or row.get("Start")
                e_raw = row.get("end_sec") or row.get("End Time (seconds)") or row.get("Record Out") or row.get("End")
                if s_raw is None or e_raw is None:
                    continue
                s = _timecode_to_sec(s_raw, fps=fps)
                e = _timecode_to_sec(e_raw, fps=fps)
                if e <= s:
                    continue
                sid = row.get("shot_id") or (
                    f"{row.get('segment', '')}_{row.get('shot', '')}".strip("_") or f"shot_{idx:03d}"
                )
                raw_shots.append({
                    "shot_id": sid,
                    "start_sec": round(s, 4),
                    "end_sec": round(e, 4),
                    "source_scene_hint": row.get("scene") or "",
                    "source_summary_hint": row.get("summary") or "",
                })
    elif ext == ".edl":
        # Parse CMX 3600 EDL record-in / record-out timecodes (last two TC tokens on edit line)
        tc_re = re.compile(r"\d{2}:\d{2}:\d{2}[:;]\d{2}")
        idx = 0
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            tcs = tc_re.findall(line)
            if len(tcs) >= 4:
                idx += 1
                s = _timecode_to_sec(tcs[2], fps=fps)
                e = _timecode_to_sec(tcs[3], fps=fps)
                if e > s:
                    raw_shots.append({
                        "shot_id": f"shot_{idx:03d}",
                        "start_sec": round(s, 4),
                        "end_sec": round(e, 4),
                        "source_scene_hint": "",
                        "source_summary_hint": "",
                    })
    else:
        raise ValueError(f"不支持的切点文件格式：{ext}（支持 .json / .csv / .edl）")

    raw_shots.sort(key=lambda x: (x["start_sec"], x["end_sec"]))
    return raw_shots


def detect_cuts_pyscenedetect(
    video_path: str | Path,
    *,
    detector: str = "content",
    threshold: float = 27.0,
    min_scene_len_frames: int = 12,
) -> list[dict[str, Any]]:
    """Fallback local deterministic shot cutting via PySceneDetect."""
    from scenedetect import ContentDetector, AdaptiveDetector, detect

    det = (
        AdaptiveDetector(min_scene_len=min_scene_len_frames)
        if detector.lower() == "adaptive"
        else ContentDetector(threshold=threshold, min_scene_len=min_scene_len_frames)
    )
    scene_list = detect(str(video_path), det)
    shots: list[dict[str, Any]] = []
    for idx, (start_tc, end_tc) in enumerate(scene_list, start=1):
        s = round(start_tc.get_seconds(), 4)
        e = round(end_tc.get_seconds(), 4)
        if e > s:
            shots.append({
                "shot_id": f"shot_{idx:03d}",
                "start_sec": s,
                "end_sec": e,
                "source_scene_hint": "",
                "source_summary_hint": "",
            })
    return shots


def apply_window_and_split_long_shots(
    physical_shots: list[dict[str, Any]],
    *,
    window_start: float | None = None,
    window_end: float | None = None,
    rebase_zero: bool = False,
    max_shot_sec: float = OMNI_MAX_SEC,
) -> list[dict[str, Any]]:
    """Filter cuts to [window_start, window_end], optionally rebase to 0s, and split shots > max_shot_sec."""
    w_start = float(window_start) if window_start is not None else None
    w_end = float(window_end) if window_end is not None else None
    offset = w_start if (rebase_zero and w_start is not None) else 0.0

    filtered: list[dict[str, Any]] = []
    for shot in physical_shots:
        s = float(shot["start_sec"])
        e = float(shot["end_sec"])
        if w_start is not None and e <= w_start + 0.01:
            continue
        if w_end is not None and s >= w_end - 0.01:
            continue
        cs = max(s, w_start) if w_start is not None else s
        ce = min(e, w_end) if w_end is not None else e
        if ce - cs < 0.25:
            continue
        filtered.append({
            **shot,
            "source_start_sec": round(cs, 4),
            "source_end_sec": round(ce, 4),
            "start_sec": round(cs - offset, 4),
            "end_sec": round(ce - offset, 4),
        })

    production_shots: list[dict[str, Any]] = []
    for shot in filtered:
        s = shot["start_sec"]
        e = shot["end_sec"]
        src_s = shot["source_start_sec"]
        dur = round(e - s, 4)
        base_id = shot["shot_id"]
        if dur <= max_shot_sec + 1e-6:
            segs = [(base_id, s, e, src_s, shot["source_end_sec"], False, None)]
        else:
            n_parts = int(math.ceil(dur / max_shot_sec))
            step = dur / n_parts
            segs = []
            prev_id: str | None = None
            for i in range(n_parts):
                suffix = chr(ord("a") + i)
                sub_id = f"{base_id}{suffix}"
                sub_s = round(s + i * step, 4)
                sub_e = round(e if i == n_parts - 1 else s + (i + 1) * step, 4)
                sub_src_s = round(src_s + i * step, 4)
                sub_src_e = round(shot["source_end_sec"] if i == n_parts - 1 else src_s + (i + 1) * step, 4)
                segs.append((sub_id, sub_s, sub_e, sub_src_s, sub_src_e, i > 0, prev_id))
                prev_id = sub_id

        for sub_id, sub_s, sub_e, sub_src_s, sub_src_e, chained, prev_id in segs:
            sub_dur = round(sub_e - sub_s, 4)
            omni_dur = max(int(OMNI_MIN_SEC), min(int(OMNI_MAX_SEC), int(math.ceil(sub_dur))))
            veo_dur = next((d for d in VEO_DISCRETE_DURS if sub_dur <= d + 0.05), VEO_DISCRETE_DURS[-1])
            veo_handle = round(max(0.0, veo_dur - sub_dur), 3)
            production_shots.append({
                "shot_id": sub_id,
                "parent_shot_id": base_id,
                "start_sec": sub_s,
                "end_sec": sub_e,
                "duration_sec": sub_dur,
                "source_start_sec": sub_src_s,
                "source_end_sec": sub_src_e,
                "chain_from_prev": chained,
                "prev_chained_shot_id": prev_id,
                "engine_duration_alignment": {
                    "omni_1_2_flash_sec": omni_dur,
                    "veo_lite_sec": veo_dur,
                    "veo_lite_trim_handle_sec": veo_handle,
                    "veo_lite_needs_split": sub_dur > VEO_MAX_SEC + 0.05,
                },
                "source_scene_hint": shot.get("source_scene_hint", ""),
                "source_summary_hint": shot.get("source_summary_hint", ""),
            })
    return production_shots


def analyze_shot_motion_and_flicker(
    video_path: str | Path,
    start_sec: float,
    end_sec: float,
    *,
    sample_fps: float = 8.0,
) -> dict[str, Any]:
    """Use OpenCV optical flow + frame-diff + luminance delta to detect high motion or explosion flicker."""
    import cv2
    import numpy as np

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"OpenCV 无法打开视频：{video_path}")
    try:
        src_fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        raw_s = max(0, int(round(start_sec * src_fps)))
        raw_e = min(max(raw_s + 1, total_frames - 1), int(round(end_sec * src_fps)))
        # Trim cut-boundary fade/cross-dissolve frames so hard cuts never cause false luminance jumps
        span_frames = max(1, raw_e - raw_s)
        inset_frames = min(int(round(0.16 * src_fps)), max(0, span_frames // 8))
        s_frame = raw_s + inset_frames
        e_frame = max(s_frame + 1, raw_e - inset_frames)
        stride = max(1, int(round(src_fps / max(1.0, sample_fps))))

        cap.set(cv2.CAP_PROP_POS_FRAMES, s_frame)
        grays: list[Any] = []
        lumas: list[float] = []
        f_idx = s_frame
        while f_idx <= e_frame:
            ok, frame = cap.read()
            if not ok:
                break
            if (f_idx - s_frame) % stride == 0:
                small = cv2.resize(frame, (320, 180), interpolation=cv2.INTER_AREA)
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                grays.append(gray)
                lumas.append(float(np.mean(gray)))
            f_idx += 1

        if len(grays) < 2:
            return {
                "samples": len(grays),
                "mean_frame_diff": 0.0,
                "p90_frame_diff": 0.0,
                "mean_flow_px": 0.0,
                "p90_flow_px": 0.0,
                "max_luma_jump": 0.0,
                "luma_delta_std": 0.0,
                "motion_tier": "standard",
                "trigger_reasons": [],
                "recommended_l3_fps": DEFAULT_L3_STD_FPS,
            }

        diffs: list[float] = []
        flows: list[float] = []
        luma_deltas: list[float] = []
        for i in range(1, len(grays)):
            prev_g, curr_g = grays[i - 1], grays[i]
            diffs.append(float(np.mean(cv2.absdiff(prev_g, curr_g))))
            luma_deltas.append(abs(lumas[i] - lumas[i - 1]))
            flow = cv2.calcOpticalFlowFarneback(
                prev_g, curr_g, None, 0.5, 2, 13, 2, 5, 1.1, 0
            )
            mag = np.sqrt(flow[..., 0] ** 2 + flow[..., 1] ** 2)
            flows.append(float(np.mean(mag)))

        mean_diff = float(np.mean(diffs))
        p90_diff = float(np.percentile(diffs, 90))
        mean_flow = float(np.mean(flows))
        p90_flow = float(np.percentile(flows, 90))
        max_luma_jump = float(np.max(luma_deltas))
        luma_delta_std = float(np.std(luma_deltas))

        reasons: list[str] = []
        # V2 tightened thresholds (reduce wartime handheld/smoke false-trigger from ~54.5% down to ~10-15%)
        if p90_flow >= 11.0 or mean_flow >= 5.5 or mean_diff >= 24.0:
            reasons.append("high_motion")
        if max_luma_jump >= 24.0 or luma_delta_std >= 8.5:
            reasons.append("luminance_flicker")

        if reasons:
            tier = "high_motion_or_flicker"
            if max_luma_jump >= 36.0 or p90_flow >= 15.0 or mean_diff >= 34.0:
                rec_fps = EXTREME_MOTION_L3_FPS
            else:
                rec_fps = HIGH_MOTION_L3_FPS
        else:
            tier = "standard"
            rec_fps = DEFAULT_L3_STD_FPS

        return {
            "samples": len(grays),
            "mean_frame_diff": round(mean_diff, 3),
            "p90_frame_diff": round(p90_diff, 3),
            "mean_flow_px": round(mean_flow, 3),
            "p90_flow_px": round(p90_flow, 3),
            "max_luma_jump": round(max_luma_jump, 3),
            "luma_delta_std": round(luma_delta_std, 3),
            "motion_tier": tier,
            "trigger_reasons": reasons,
            "recommended_l3_fps": rec_fps,
        }
    finally:
        cap.release()


def _pick_clean_frame_time(
    cap: Any,
    fps: float,
    base_sec: float,
    *,
    direction: int,
    min_sec: float,
    max_sec: float,
    steps: int = 5,
) -> tuple[float, dict[str, Any]]:
    """Avoid black fade frames and extreme blur near cut boundaries using OpenCV."""
    import cv2
    import numpy as np

    step_sec = 1.0 / max(1.0, fps)
    best_t = max(min_sec, min(max_sec, base_sec))
    best_score = -1.0
    best_meta = {"luma": 0.0, "sharpness": 0.0}

    for k in range(steps):
        cand_t = base_sec + direction * k * step_sec
        if cand_t < min_sec or cand_t > max_sec:
            continue
        frame_idx = max(0, int(round(cand_t * fps)))
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
        ok, frame = cap.read()
        if not ok:
            continue
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        luma = float(np.mean(gray))
        sharp = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        # Heavily penalize near-black fade frames (< 12 luma), prefer sharp frames near boundary
        non_black_bonus = 1000.0 if luma >= 12.0 else luma * 20.0
        score = non_black_bonus + min(sharp, 800.0) - k * 15.0
        if score > best_score:
            best_score = score
            best_t = cand_t
            best_meta = {"luma": round(luma, 2), "sharpness": round(sharp, 2)}
    return round(best_t, 4), best_meta


def extract_lossless_16x9_frames(
    video_path: str | Path,
    shots: list[dict[str, Any]],
    frames_dir: str | Path,
    *,
    fps: float = 25.0,
    also_export_clips: bool = False,
    clips_dir: str | Path | None = None,
) -> None:
    """Extract lossless untouched 16:9 PNG first/last frames with adaptive inward inset."""
    import cv2

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("未在 PATH 中找到 ffmpeg")
    fdir = Path(frames_dir).resolve()
    fdir.mkdir(parents=True, exist_ok=True)
    cdir = Path(clips_dir).resolve() if (also_export_clips and clips_dir) else None
    if cdir:
        cdir.mkdir(parents=True, exist_ok=True)

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"OpenCV 无法打开视频：{video_path}")
    try:
        for shot in shots:
            s = float(shot["start_sec"])
            e = float(shot["end_sec"])
            dur = max(0.05, e - s)
            inset = max(1.0 / max(1.0, fps), min(0.15, dur * 0.12))
            t_start, s_meta = _pick_clean_frame_time(
                cap, fps, s + inset, direction=+1, min_sec=s, max_sec=max(s, e - inset)
            )
            t_end, e_meta = _pick_clean_frame_time(
                cap, fps, e - inset, direction=-1, min_sec=min(e, s + inset), max_sec=e
            )

            sid = shot["shot_id"]
            start_png = fdir / f"{sid}_start_16x9.png"
            end_png = fdir / f"{sid}_end_16x9.png"
            for ts, out_png in ((t_start, start_png), (t_end, end_png)):
                cmd = [
                    ffmpeg, "-y", "-v", "error",
                    "-ss", f"{ts:.4f}", "-i", str(video_path),
                    "-frames:v", "1", "-c:v", "png", str(out_png),
                ]
                subprocess.run(cmd, capture_output=True, text=True, check=True)

            shot["inward_inset_sec"] = round(inset, 4)
            shot["start_frame_sec"] = t_start
            shot["end_frame_sec"] = t_end
            shot["start_frame_png"] = str(start_png)
            shot["end_frame_png"] = str(end_png)
            shot["frame_quality"] = {"start": s_meta, "end": e_meta}

            if cdir is not None:
                clip_mp4 = cdir / f"{sid}_orig.mp4"
                cmd_clip = [
                    ffmpeg, "-y", "-v", "error",
                    "-ss", f"{s:.4f}", "-i", str(video_path),
                    "-t", f"{dur:.4f}",
                    "-c:v", "libx264", "-preset", "fast", "-crf", "16", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                    str(clip_mp4),
                ]
                subprocess.run(cmd_clip, capture_output=True, text=True, check=True)
                shot["orig_clip_mp4"] = str(clip_mp4)
    finally:
        cap.release()


def attach_dialogue_flags(
    shots: list[dict[str, Any]],
    asr_path: str | Path | None,
    *,
    window_start: float | None = None,
    rebase_zero: bool = False,
) -> list[dict[str, Any]]:
    """Overlap ASR transcript segments with shots to record dialogue and keep audio for every shot."""
    asr_segments: list[dict[str, Any]] = []
    if asr_path and Path(asr_path).is_file():
        data = json.loads(Path(asr_path).read_text(encoding="utf-8"))
        raw_segs = data.get("segments", []) if isinstance(data, dict) else data
        offset = float(window_start) if (rebase_zero and window_start is not None) else 0.0
        for seg in raw_segs:
            if not isinstance(seg, dict):
                continue
            s = float(seg.get("start", seg.get("start_sec", 0.0))) - offset
            e = float(seg.get("end", seg.get("end_sec", 0.0))) - offset
            txt = str(seg.get("text", "")).strip()
            if txt and e > 0:
                asr_segments.append({"start_sec": round(s, 3), "end_sec": round(e, 3), "text": txt})

    for shot in shots:
        s = float(shot["start_sec"])
        e = float(shot["end_sec"])
        hits = [
            seg for seg in asr_segments
            if min(e, seg["end_sec"]) - max(s, seg["start_sec"]) > 0.05
        ]
        shot["has_dialogue"] = len(hits) > 0
        shot["dialogue_lines"] = hits
        shot["recommended_l3_content_layers"] = ["frames", "audio"]
    return asr_segments


def build_shots_manifest(
    *,
    episode_id: str,
    video_path: str | Path,
    out_dir: str | Path,
    cuts_path: str | Path | None = None,
    asr_path: str | Path | None = None,
    portraits_dir: str | Path | None = None,
    window_start: float | None = None,
    window_end: float | None = None,
    rebase_zero: bool = False,
    max_shot_sec: float = OMNI_MAX_SEC,
    export_clips: bool = False,
    profile: str = PROFILE_HISTORICAL_9X16,
    target_aspect_ratio: str | None = None,
) -> dict[str, Any]:
    """Step A: Deterministic cut import/detect + OpenCV motion/flicker FPS + lossless 16:9 PNGs."""
    profile_spec = resolve_historical_profile(profile, target_aspect_ratio=target_aspect_ratio)
    vpath = Path(video_path).resolve()
    odir = Path(out_dir).resolve()
    odir.mkdir(parents=True, exist_ok=True)
    meta = probe_video(vpath)

    if cuts_path:
        physical = load_cuts_from_file(cuts_path, fps=meta["fps"] or DEFAULT_VIDEO_FPS)
        cut_source = str(Path(cuts_path).resolve())
    else:
        physical = detect_cuts_pyscenedetect(vpath)
        cut_source = "pyscenedetect_content"

    shots = apply_window_and_split_long_shots(
        physical,
        window_start=window_start,
        window_end=window_end,
        rebase_zero=rebase_zero,
        max_shot_sec=max_shot_sec,
    )
    if not shots:
        raise RuntimeError("指定时间窗内未找到有效镜头，请检查切点文件或时间窗范围")

    _log(f"提取 {len(shots)} 个生产分段的完整 16:9 PNG 首尾帧并执行 OpenCV 运动/频闪分析（profile={profile_spec.profile_id}）...")
    extract_lossless_16x9_frames(
        vpath,
        shots,
        odir / "source_frames_16x9",
        fps=meta["fps"] or DEFAULT_VIDEO_FPS,
        also_export_clips=export_clips,
        clips_dir=(odir / "orig_clips") if export_clips else None,
    )
    for shot in shots:
        shot["motion_analysis"] = analyze_shot_motion_and_flicker(
            vpath, shot["start_sec"], shot["end_sec"]
        )
        shot["recommended_l3_fps"] = shot["motion_analysis"]["recommended_l3_fps"]
        shot["suspect_internal_cuts"] = detect_suspect_internal_cuts(
            vpath, shot["start_sec"], shot["end_sec"]
        )

    asr_segs = attach_dialogue_flags(shots, asr_path, window_start=window_start, rebase_zero=rebase_zero)

    portrait_files: list[str] = []
    if portraits_dir and Path(portraits_dir).is_dir():
        portrait_files = sorted(
            p.name for p in Path(portraits_dir).iterdir()
            if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
        )

    manifest = {
        "schema_version": profile_spec.schema_version,
        **profile_spec.to_manifest_fields(),
        "episode_id": episode_id,
        "video_path": str(vpath),
        "video_meta": meta,
        "cut_source": cut_source,
        "window_source_sec": [window_start, window_end],
        "rebased_to_zero": rebase_zero,
        "max_shot_sec_ceiling": max_shot_sec,
        "file_uri": None,
        "file_name": None,
        "portraits_dir": str(Path(portraits_dir).resolve()) if portraits_dir else None,
        "portrait_assets": portrait_files,
        "asr_segments_in_window": asr_segs,
        "shot_count": len(shots),
        "high_motion_or_flicker_shots": [
            s["shot_id"] for s in shots if s["motion_analysis"]["motion_tier"] != "standard"
        ],
        "suspect_internal_cut_shots": [
            s["shot_id"] for s in shots if s.get("suspect_internal_cuts")
        ],
        "dialogue_shots": [s["shot_id"] for s in shots if s["has_dialogue"]],
        "shots": [{**shot, **_shot_flow_locks(shot)} for shot in shots],
    }
    _write_json(odir / "shots_manifest.json", manifest)
    _log(
        f"shots_manifest.json 已落盘：{len(shots)} 镜｜高动/频闪提档(5.5-6 FPS)："
        f"{manifest['high_motion_or_flicker_shots']}｜疑似内部漏切："
        f"{manifest['suspect_internal_cut_shots']}｜对白留音频镜：{manifest['dialogue_shots']}"
    )
    return manifest


def load_prompt_sections(
    template_path: Path | None = None,
    *,
    profile: str | None = None,
) -> dict[str, str]:
    """Parse markdown sections (SYSTEM_INSTRUCTION / L1_PROMPT / L2_PROMPT / L3_PROMPT / L4_2_QC_PROMPT)."""
    if template_path is None:
        resolved_path = resolve_historical_profile(profile).template_path if profile else _TEMPLATE_PATH
    else:
        resolved_path = Path(template_path)
    text = resolved_path.read_text(encoding="utf-8")
    sections: dict[str, str] = {}
    matches = list(re.finditer(r"^##\s+([A-Z0-9_]+).*$", text, re.MULTILINE))
    for i, m in enumerate(matches):
        name = m.group(1)
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        body = re.sub(r"\n---\s*$", "", body).strip()
        sections[name] = body
    for section, contracts in (
        ("L1_PROMPT", ("L1_OUTPUT_CONTRACT",)),
        ("L2_PROMPT", ("L2_OUTPUT_CONTRACT",)),
        ("L2_L3_COMBINED_PROMPT", ("L2_OUTPUT_CONTRACT", "L3_OUTPUT_CONTRACT")),
        ("L3_CACHED_FOLLOWUP_PROMPT", ("L3_OUTPUT_CONTRACT",)),
        ("L3_PROMPT", ("L3_OUTPUT_CONTRACT",)),
    ):
        if section in sections:
            sections[section] = "\n\n".join(
                [sections[section], *(sections[name] for name in contracts if name in sections)]
            )
    return sections


def _build_l3_micro_batches(
    scene_shots: list[dict[str, Any]],
    *,
    max_std_shots_per_batch: int = 3,
    max_batch_duration_sec: float = 22.0,
) -> list[dict[str, Any]]:
    """Group shots within a scene so high-motion/flicker shots run at 5.5-6 FPS without bloating calm shots."""
    batches: list[dict[str, Any]] = []
    cur_std: list[dict[str, Any]] = []

    def _flush_std() -> None:
        nonlocal cur_std
        if not cur_std:
            return
        has_dlg = any(s.get("has_dialogue") for s in cur_std)
        batches.append({
            "shots": cur_std,
            "start_sec": cur_std[0]["start_sec"],
            "end_sec": cur_std[-1]["end_sec"],
            "fps": DEFAULT_L3_STD_FPS,
            "has_dialogue": has_dlg,
            "content_layers": ["frames", "audio"],
            "batch_reason": "standard_micro_batch",
        })
        cur_std = []

    for shot in scene_shots:
        rec_fps = float(shot.get("recommended_l3_fps", DEFAULT_L3_STD_FPS))
        is_high = rec_fps >= 5.0
        if is_high:
            _flush_std()
            has_dlg = bool(shot.get("has_dialogue"))
            batches.append({
                "shots": [shot],
                "start_sec": shot["start_sec"],
                "end_sec": shot["end_sec"],
                "fps": rec_fps,
                "has_dialogue": has_dlg,
                "content_layers": ["frames", "audio"],
                "batch_reason": f"high_motion_or_flicker_boost_{rec_fps}fps",
            })
        else:
            if cur_std:
                proj_dur = shot["end_sec"] - cur_std[0]["start_sec"]
                if len(cur_std) >= max_std_shots_per_batch or proj_dur > max_batch_duration_sec:
                    _flush_std()
            cur_std.append(shot)
    _flush_std()
    return batches


def _production_audio_fields(source: dict[str, Any], production: dict[str, Any]) -> dict[str, Any]:
    engine = str(production.get("recommended_video_engine") or production.get("recommended_engine") or "").strip()
    has_dialogue = source.get("has_dialogue", production.get("has_dialogue", False)) is True
    engine_key = re.sub(r"[ _-]+", "-", engine.casefold())
    native_speech = has_dialogue and engine_key in {"omni-1.2-flash", "omni-1.2"}
    return {
        "has_dialogue": has_dialogue,
        "recommended_engine": engine,
        "native_speech": native_speech,
        "audio_strategy": "SKIP_FLOW_OMNI_NATIVE" if native_speech else "",
    }


def _write_merged_production(
    out_dir: Path,
    shot_by_id: dict[str, dict[str, Any]],
    productions: list[dict[str, Any]],
    *,
    scene_lightings: dict[str, dict[str, Any]] | None = None,
    episode_bible: dict[str, Any] | None = None,
    manifest: dict[str, Any] | None = None,
) -> None:
    validate_no_multi_subshot_i2v(list(shot_by_id.values()), productions)
    profile_spec = resolve_historical_profile(manifest=manifest)
    for production in productions:
        src = shot_by_id.get(production.get("shot_id"), {})
        for field in ("start_sec", "end_sec", "duration_sec", "chain_from_prev"):
            if field not in production and field in src:
                production[field] = src[field]
        production.setdefault("aspect_ratio", profile_spec.target_aspect_ratio)
        production.setdefault("remake_profile", profile_spec.profile_id)
        production.update(_production_audio_fields(src, production))
    lightings = scene_lightings or {}
    bible = (
        episode_bible
        if isinstance(episode_bible, dict)
        else (_optional_json_object(out_dir / "episode_bible.json")
              or _optional_json_object(out_dir.parent / "episode_bible.json")
              or {})
    )
    payload = {
        "profile": profile_spec.profile_id,
        "remake_profile": profile_spec.profile_id,
        "aspect_ratio": profile_spec.target_aspect_ratio,
        "shots": [
            _assemble_shot_prompts(
                shot, bible,
                lightings.get(shot.get("_scene_id") or shot.get("scene_id")) or {},
            )
            for shot in productions
        ]
    }
    _write_json(out_dir / "shots_l3.json", payload)
    _write_json(out_dir / "shots_production_merged.json", payload)


def export_production_csv(
    manifest: dict[str, Any],
    scene_lightings: dict[str, dict[str, Any]],
    shot_productions: list[dict[str, Any]],
    csv_path: Path,
    *,
    episode_bible: dict[str, Any] | None = None,
) -> Path:
    """Export Excel-friendly UTF-8-SIG production CSV merging deterministic manifest & L3 prompts."""
    bible = (
        episode_bible
        if isinstance(episode_bible, dict)
        else (_optional_json_object(Path(csv_path).parent / "episode_bible.json")
              or _optional_json_object(Path(csv_path).parent.parent / "episode_bible.json")
              or {})
    )
    shot_productions = [
        _assemble_shot_prompts(
            shot, bible, scene_lightings.get(shot.get("_scene_id") or shot.get("scene_id")) or {},
        )
        for shot in shot_productions
    ]
    prod_map = {p["shot_id"]: p for p in shot_productions if isinstance(p, dict) and p.get("shot_id")}

    fieldnames = [
        "shot_id", "parent_shot_id", "scene_id", "start_sec", "end_sec", "duration_sec",
        "source_start_sec", "source_end_sec", "chain_from_prev",
        "motion_tier", "l3_fps_used", "has_dialogue", "l3_audio_kept", "native_speech", "audio_strategy",
        "recommended_engine", "recommended_gen_duration_sec", "engine_reason",
        "recomposition_strategy", "tail_anchor_mode", "must_keep_elements",
        "narrative_intent_zh", "recomposition_layout_zh", "first_frame_retouch_prompt_en",
        "last_frame_delta_prompt_en", "video_prompt_en",
        "audio_and_dialogue_cue", "omni_ref_bindings",
        "scene_anchor_shot_id", "start_frame_png", "end_frame_png",
    ]
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for shot in manifest.get("shots", []):
            sid = shot["shot_id"]
            prod = prod_map.get(sid, {})
            sc_id = prod.get("_scene_id", "")
            sc_light = scene_lightings.get(sc_id, {})
            writer.writerow({
                "shot_id": sid,
                "parent_shot_id": shot.get("parent_shot_id", sid),
                "scene_id": sc_id,
                "start_sec": shot["start_sec"],
                "end_sec": shot["end_sec"],
                "duration_sec": shot["duration_sec"],
                "source_start_sec": shot.get("source_start_sec", shot["start_sec"]),
                "source_end_sec": shot.get("source_end_sec", shot["end_sec"]),
                "chain_from_prev": shot.get("chain_from_prev", False),
                "motion_tier": shot.get("motion_analysis", {}).get("motion_tier", "standard"),
                "l3_fps_used": prod.get("_l3_fps_used", shot.get("recommended_l3_fps")),
                **_production_audio_fields(shot, prod),
                "l3_audio_kept": prod.get("_l3_audio_kept", True),
                "recommended_gen_duration_sec": prod.get("recommended_gen_duration_sec", ""),
                "engine_reason": prod.get("engine_reason", ""),
                "recomposition_strategy": prod.get("recomposition_strategy", ""),
                "tail_anchor_mode": prod.get("tail_anchor_mode", ""),
                "must_keep_elements": " | ".join(prod.get("must_keep_elements") or []),
                "narrative_intent_zh": prod.get("narrative_intent_zh") or prod.get("narrative_intent") or "",
                "recomposition_layout_zh": prod.get("recomposition_layout_zh", ""),
                "first_frame_retouch_prompt_en": prod.get("first_frame_retouch_prompt_en") or prod.get("first_frame_prompt_en") or "",
                "last_frame_delta_prompt_en": prod.get("last_frame_delta_prompt_en") or prod.get("last_frame_prompt_en") or "",
                "video_prompt_en": prod.get("video_prompt_en", ""),
                "audio_and_dialogue_cue": prod.get("audio_and_dialogue_cue", ""),
                "omni_ref_bindings": " | ".join(prod.get("omni_ref_bindings") or []),
                "scene_anchor_shot_id": sc_light.get("anchor_shot_id", ""),
                "start_frame_png": shot.get("start_frame_png", ""),
                "end_frame_png": shot.get("end_frame_png", ""),
            })
    return csv_path


def run_l1_l2_stage(
    eye: VideoEyeClient,
    manifest: dict[str, Any],
    *,
    file_uri: str,
    mime_type: str,
    out_dir: Path,
    l1_model: str = DEFAULT_L1_L2_MODEL,
    l2_model: str = DEFAULT_L1_L2_MODEL,
    l1_fps: float = 1.0,
    l2_fps: float = STAR_SCENE_BASE_FPS,
    thinking_level: str = "medium",
    video_path_for_renew: Path | None = None,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Run full-clip L1 and per-scene L2 with source audio."""
    out_dir.mkdir(parents=True, exist_ok=True)
    profile_spec = resolve_historical_profile(manifest=manifest)
    prompts = load_prompt_sections(profile=profile_spec.profile_id)
    sys_inst = prompts["SYSTEM_INSTRUCTION"]

    compact_shots = [
        {
            "shot_id": s["shot_id"],
            "parent_shot_id": s["parent_shot_id"],
            "start_sec": s["start_sec"],
            "end_sec": s["end_sec"],
            "duration_sec": s["duration_sec"],
            "chain_from_prev": s["chain_from_prev"],
            "has_dialogue": s["has_dialogue"],
            "dialogue_lines": s["dialogue_lines"],
            "motion_tier": s["motion_analysis"]["motion_tier"],
            "recommended_l3_fps": s["recommended_l3_fps"],
        }
        for s in manifest["shots"]
    ]
    l1_user = (
        f"{prompts['L1_PROMPT']}\n\n"
        f"【输入参数】\n"
        f"- episode_id: {manifest.get('episode_id') or ''}\n"
        f"- 可用历史人物肖像资产清单: {json.dumps(manifest.get('portrait_assets', []), ensure_ascii=False)}\n"
        f"- 本段 ASR 对白清单: {json.dumps(manifest.get('asr_segments_in_window', []), ensure_ascii=False)}\n"
        f"- 确定性物理切点与分段清单 shots_manifest:\n"
        f"{json.dumps(compact_shots, ensure_ascii=False, indent=2)}"
    )
    _log(f"[L1] 启动全片分析 model={l1_model} fps={l1_fps} layers=['frames','audio']...")
    l1_res = eye.analyze_segment(
        episode=str(manifest.get("episode_id") or ""),
        file_uri=file_uri,
        mime_type=mime_type,
        prompt=l1_user,
        stage="L1",
        fps=l1_fps,
        resolution="low",
        content_layers=["frames", "audio"],
        model=l1_model,
        thinking_level=thinking_level,
        json_mode=True,
        system_instruction=sys_inst,
        video_path_for_renew=video_path_for_renew,
        ledger_path=ledger_path,
        tag=f"L1_{l1_model}",
    )
    episode_bible = l1_res.get("parsed_json")
    if not isinstance(episode_bible, dict):
        (out_dir / "episode_bible_raw.txt").write_text(l1_res["text"], encoding="utf-8")
        raise RuntimeError(f"L1 返回内容未能解析为 JSON（已保存 raw 文本至 {out_dir / 'episode_bible_raw.txt'}）")
    _write_json(out_dir / "episode_bible.json", episode_bible)

    # L2 keeps the soundtrack for scene atmosphere and follow-up context.
    shot_by_id = {s["shot_id"]: s for s in manifest["shots"]}
    scenes = episode_bible.get("scenes") or []
    scene_lightings: dict[str, dict[str, Any]] = {}
    l2_results: list[dict[str, Any]] = []

    for idx, sc in enumerate(scenes, start=1):
        sc_id = str(sc.get("scene_id") or f"SC{idx:02d}")
        sc_shot_ids = [sid for sid in (sc.get("shot_ids") or []) if sid in shot_by_id]
        if not sc_shot_ids:
            continue
        sc_shots = [shot_by_id[sid] for sid in sc_shot_ids]
        sc_start = min(s["start_sec"] for s in sc_shots)
        sc_end = max(s["end_sec"] for s in sc_shots)

        l2_user = (
            f"{prompts['L2_PROMPT']}\n\n"
            f"【全局胶片基调 era_and_film_look】\n"
            f"{json.dumps(episode_bible.get('era_and_film_look', {}), ensure_ascii=False, indent=2)}\n\n"
            f"【本场角色清单】\n"
            f"{json.dumps(episode_bible.get('characters', []), ensure_ascii=False, indent=2)}\n\n"
            f"【当前场次元数据】\n"
            f"{json.dumps({'scene_id': sc_id, 'title': sc.get('title'), 'location': sc.get('location'), 'time_of_day': sc.get('time_of_day'), 'start_sec': sc_start, 'end_sec': sc_end, 'shot_ids': sc_shot_ids, 'anchor_shot_suggestion': sc.get('anchor_shot_suggestion')}, ensure_ascii=False, indent=2)}\n\n"
            f"【本场分段详情】\n"
            f"{json.dumps([{k: s[k] for k in ('shot_id', 'start_sec', 'end_sec', 'duration_sec', 'chain_from_prev', 'motion_analysis')} for s in sc_shots], ensure_ascii=False, indent=2)}"
        )
        _log(
            f"[L2] {sc_id} ({sc_start:.2f}s-{sc_end:.2f}s, {len(sc_shots)} 镜) "
            f"model={l2_model} fps={l2_fps} layers=['frames', 'audio']..."
        )
        l2_res = eye.analyze_segment(
            episode=str(manifest.get("episode_id") or ""),
            file_uri=file_uri,
            mime_type=mime_type,
            prompt=l2_user,
            stage="L2",
            fps=l2_fps,
            start_offset=sc_start,
            end_offset=sc_end,
            resolution="high",
            content_layers=["frames", "audio"],
            model=l2_model,
            thinking_level=thinking_level,
            json_mode=True,
            system_instruction=sys_inst,
            video_path_for_renew=video_path_for_renew,
            ledger_path=ledger_path,
            tag=f"L2_{sc_id}_{l2_model}",
        )
        parsed_l2 = l2_res.get("parsed_json")
        if not isinstance(parsed_l2, dict):
            (out_dir / f"scene_{sc_id}_lighting_raw.txt").write_text(l2_res["text"], encoding="utf-8")
            raise RuntimeError(f"L2 {sc_id} 返回内容未能解析为 JSON")
        scene_lightings[sc_id] = parsed_l2
        _write_json(out_dir / f"scene_{sc_id}_lighting.json", parsed_l2)
        l2_results.append({
            "scene_id": sc_id,
            "start_sec": sc_start,
            "end_sec": sc_end,
            "elapsed_sec": l2_res["elapsed_sec"],
            "usage": l2_res["usage"],
        })

    summary = {
        "l1_model": l1_model,
        "l2_model": l2_model,
        "l1_elapsed_sec": l1_res["elapsed_sec"],
        "l1_usage": l1_res["usage"],
        "l2_calls": l2_results,
        "scene_count": len(scene_lightings),
    }
    _write_json(out_dir / "l1_l2_metrics.json", summary)
    return {
        "episode_bible": episode_bible,
        "scene_lightings": scene_lightings,
        "metrics": summary,
    }


def run_l3_stage(
    eye: VideoEyeClient,
    manifest: dict[str, Any],
    episode_bible: dict[str, Any],
    scene_lightings: dict[str, dict[str, Any]],
    *,
    file_uri: str,
    mime_type: str,
    out_dir: Path,
    l3_model: str = DEFAULT_L3_L4_MODEL,
    thinking_level: str = DEFAULT_THINKING_BY_STAGE["L3"],
    video_path_for_renew: Path | None = None,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Run L3 micro-scene production prompts using pure Gemini 4 Neon with Guardrails 1 & 3."""
    out_dir.mkdir(parents=True, exist_ok=True)
    profile_spec = resolve_historical_profile(manifest=manifest)
    prompts = load_prompt_sections(profile=profile_spec.profile_id)
    sys_inst = prompts["SYSTEM_INSTRUCTION"]

    shot_by_id = {s["shot_id"]: s for s in manifest["shots"]}
    all_prod_shots: list[dict[str, Any]] = []
    batch_metrics: list[dict[str, Any]] = []

    scenes = episode_bible.get("scenes") or []
    covered_ids: set[str] = set()
    scene_entries: list[tuple[str, list[dict[str, Any]]]] = []
    for idx, sc in enumerate(scenes, start=1):
        sc_id = str(sc.get("scene_id") or f"SC{idx:02d}")
        sc_shots = [shot_by_id[sid] for sid in (sc.get("shot_ids") or []) if sid in shot_by_id and sid not in covered_ids]
        for s in sc_shots:
            covered_ids.add(s["shot_id"])
        if sc_shots:
            scene_entries.append((sc_id, sc_shots))

    # Defensive catch-all if L1 missed any shot_id from deterministic manifest
    missed = [s for s in manifest["shots"] if s["shot_id"] not in covered_ids]
    if missed:
        _log(f"WARNING: L1 场景表遗漏 {len(missed)} 个镜头，自动归入兜底场次 SC_EXTRA")
        scene_entries.append(("SC_EXTRA", missed))

    for sc_id, sc_shots in scene_entries:
        sc_light = scene_lightings.get(sc_id, {})
        batches = _build_l3_micro_batches(sc_shots)
        for b_idx, batch in enumerate(batches, start=1):
            batch_id = f"{sc_id}_B{b_idx:02d}"
            b_shots = batch["shots"]
            l3_user = (
                f"{prompts['L3_PROMPT']}\n\n"
                f"【全局基调与角色清单（节选）】\n"
                f"{json.dumps({'era_and_film_look': episode_bible.get('era_and_film_look'), 'characters': episode_bible.get('characters')}, ensure_ascii=False, indent=2)}\n\n"
                f"【本场光场与 {profile_spec.target_aspect_ratio} 构图圣经 ({sc_id})】\n"
                f"{json.dumps(sc_light, ensure_ascii=False, indent=2)}\n\n"
                f"【本微场次 ({batch_id}) 必须逐镜输出的确定性分段清单】\n"
                f"{json.dumps([{k: s[k] for k in ('shot_id', 'parent_shot_id', 'start_sec', 'end_sec', 'duration_sec', 'chain_from_prev', 'prev_chained_shot_id', 'engine_duration_alignment', 'has_dialogue', 'dialogue_lines', 'motion_analysis')} for s in b_shots], ensure_ascii=False, indent=2)}"
            )
            patches = _collect_high_motion_patches(b_shots, file_uri=file_uri, mime_type=mime_type)
            _log(
                f"[L3] {batch_id} ({batch['start_sec']:.2f}s-{batch['end_sec']:.2f}s, "
                f"{[s['shot_id'] for s in b_shots]}) model={l3_model} fps={DEFAULT_L3_STD_FPS} "
                f"layers={batch['content_layers']} ({batch['batch_reason']})..."
            )
            res = eye.analyze_segment(
                episode=str(manifest.get("episode_id") or ""),
                file_uri=file_uri,
                mime_type=mime_type,
                prompt=l3_user,
                stage="L3",
                fps=DEFAULT_L3_STD_FPS,
                start_offset=batch["start_sec"],
                end_offset=batch["end_sec"],
                resolution="high",
                content_layers=batch["content_layers"],
                has_dialogue=batch["has_dialogue"],
                extra_video_clips=patches or None,
                model=l3_model,
                thinking_level=thinking_level,
                json_mode=True,
                system_instruction=sys_inst,
                video_path_for_renew=video_path_for_renew,
                ledger_path=ledger_path,
                tag=f"L3_{batch_id}_{l3_model}",
            )
            parsed = res.get("parsed_json")
            if not isinstance(parsed, dict) or not isinstance(parsed.get("shots"), list):
                (out_dir / f"{batch_id}_raw.txt").write_text(res["text"], encoding="utf-8")
                raise RuntimeError(f"L3 {batch_id} 返回内容未能解析为含 shots[] 的 JSON")
            _write_json(out_dir / f"shot_{batch_id}_production.json", parsed)

            for p_shot in parsed["shots"]:
                if isinstance(p_shot, dict):
                    p_shot["_scene_id"] = sc_id
                    p_shot["_batch_id"] = batch_id
                    p_shot["_l3_fps_used"] = res["fps"]
                    p_shot["_l3_audio_kept"] = True
                    all_prod_shots.append(p_shot)
            batch_metrics.append({
                "batch_id": batch_id,
                "scene_id": sc_id,
                "shot_ids": [s["shot_id"] for s in b_shots],
                "fps": res["fps"],
                "content_layers": res["content_layers"],
                "batch_reason": batch["batch_reason"],
                "elapsed_sec": res["elapsed_sec"],
                "usage": res["usage"],
            })

    _write_merged_production(
        out_dir, shot_by_id, all_prod_shots,
        scene_lightings=scene_lightings, episode_bible=episode_bible,
    )
    csv_path = export_production_csv(
        manifest, scene_lightings, all_prod_shots, out_dir / "production_sheet.csv",
        episode_bible=episode_bible,
    )
    metrics = {"l3_model": l3_model, "batches": batch_metrics, "production_csv": str(csv_path)}
    _write_json(out_dir / "l3_metrics.json", metrics)
    return {"shots": all_prod_shots, "production_csv": str(csv_path), "metrics": metrics}


def _build_star_l3_batches(
    sc_shots: list[dict[str, Any]],
    *,
    max_batch_shots: int = STAR_BATCH_MAX_SHOTS,
) -> list[list[dict[str, Any]]]:
    """Group long-scene shots into 3-5 shot batches without EVER splitting `chain_from_prev` pairs."""
    limit = max(2, int(max_batch_shots))
    batches: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for shot in sc_shots:
        is_chained = bool(shot.get("chain_from_prev"))
        if cur and len(cur) >= limit and not is_chained:
            batches.append(cur)
            cur = [shot]
        else:
            cur.append(shot)
    if cur:
        batches.append(cur)
    return batches


def _collect_high_motion_patches(
    shots: list[dict[str, Any]],
    *,
    file_uri: str,
    mime_type: str,
) -> list[dict[str, Any]]:
    """Build tail-appended 5.5-6.0 FPS video clips for OpenCV high-motion/flicker shots."""
    patches: list[dict[str, Any]] = []
    for s in shots:
        ma = s.get("motion_analysis") or {}
        is_fast = (
            str(ma.get("motion_tier") or "").strip().lower() == "high_motion_or_flicker"
            or float(s.get("recommended_l3_fps") or ma.get("recommended_l3_fps") or 0.0) >= 5.0
        )
        if not is_fast:
            continue
        recommended_fps = s.get("recommended_l3_fps") or ma.get("recommended_l3_fps") or HIGH_MOTION_L3_FPS
        p_fps = max(5.5, min(6.0, float(recommended_fps)))
        patches.append({
            "file_uri": file_uri,
            "mime_type": mime_type,
            "resolution": "high",
            "label": f"{s['shot_id']}_{p_fps:.1f}fps",
            "start_offset": s["start_sec"],
            "end_offset": s["end_sec"],
            "fps": p_fps,
            "content_layers": ["frames", "audio"],
        })
    return patches


def _slim_shot_entries(
    shots: list[dict[str, Any]],
    shot_scripts: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    keys = (
        "shot_id", "parent_shot_id", "start_sec", "end_sec", "duration_sec",
        "chain_from_prev", "prev_chained_shot_id", "engine_duration_alignment",
        "has_dialogue", "dialogue_lines", "motion_analysis",
        "prelocked_engine", "lock_end_frame", "instant_peak_at_0s",
        "effective_keep_window_sec", "veo_end_frame_stripped", "veo_effective_dur_sec",
    )
    script_map = shot_scripts or {}
    rows: list[dict[str, Any]] = []
    for s in shots:
        scr = script_map.get(s["shot_id"])
        merged = {**s, **_shot_flow_locks(s, scr)}
        entry = {k: merged[k] for k in keys if k in merged}
        if isinstance(scr, dict):
            entry["director_script"] = {
                k: scr[k]
                for k in ("beat_zh", "camera_and_pace_zh", "subtext_and_audio_zh", "must_keep", "handoff")
                if k in scr
            }
        rows.append(entry)
    return rows


def _check_flex_cache_warmup_breaker(
    scene_id: str,
    calls: list[dict[str, Any]],
    *,
    min_hit_ratio: float = FLEX_CACHE_WARMUP_MIN_RATIO,
) -> dict[str, Any]:
    """Inspect the first live star-chained call's usage and trip circuit breaker on cold cache miss."""
    live = [c for c in calls if isinstance(c.get("usage"), dict) and c["usage"].get("total_input_tokens")]
    if not live:
        return {"scene_id": scene_id, "checked": False, "reason": "resumed_or_no_usage"}
    usage = live[0]["usage"]
    inp = int(usage.get("total_input_tokens") or 0)
    cached = int(usage.get("total_cached_tokens") or 0)
    thought = int(usage.get("total_thought_tokens") or 0)
    ratio = float(usage.get("cache_hit_ratio") if usage.get("cache_hit_ratio") is not None else (cached / inp if inp else 0.0))
    cost_flex = float(usage.get("cost_usd_flex_batch") or usage.get("estimated_usd") or 0.0)
    _log(
        f"[Flex 预热核验] {scene_id}: input={inp:,}, cached={cached:,}, "
        f"cache_hit_ratio={ratio:.2%}, thought={thought:,}, flex_usd=${cost_flex:.4f}"
    )
    if inp >= 20_000 and ratio < min_hit_ratio:
        raise RuntimeError(
            f"FLEX_CACHE_MISS_CIRCUIT_BREAKER: 第 1 场 {scene_id} 隐式缓存命中率仅 {ratio:.2%} "
            f"(门槛 >= {min_hit_ratio:.0%}; input={inp:,}, cached={cached:,})，已熔断停机防止后续并发爆账！"
        )
    if inp >= FLEX_CACHE_FULL_EP_INPUT_THRESHOLD and cached < FLEX_CACHE_FULL_EP_MIN_TOKENS:
        raise RuntimeError(
            f"FLEX_CACHE_MISS_CIRCUIT_BREAKER: 第 1 场 {scene_id} 缓存命中仅 {cached:,} tokens "
            f"(全片根门槛 >= {FLEX_CACHE_FULL_EP_MIN_TOKENS:,}; input={inp:,})，已熔断停机！"
        )
    return {
        "scene_id": scene_id,
        "checked": True,
        "passed": True,
        "total_input_tokens": inp,
        "total_cached_tokens": cached,
        "cache_hit_ratio": round(ratio, 4),
        "total_thought_tokens": thought,
        "cost_usd_flex_batch": round(cost_flex, 6),
    }


def run_l2_l3_star_cached(
    eye: VideoEyeClient,
    manifest: dict[str, Any],
    episode_bible: dict[str, Any],
    *,
    file_uri: str,
    mime_type: str,
    out_dir: Path,
    model: str = DEFAULT_L3_MODEL,
    thinking_level: str = DEFAULT_THINKING_BY_STAGE["L3"],
    short_scene_max_shots: int = SHORT_SCENE_MAX_SHOTS,
    star_batch_max_shots: int = STAR_BATCH_MAX_SHOTS,
    scene_base_fps: float = STAR_SCENE_BASE_FPS,
    video_path_for_renew: Path | None = None,
    ledger_path: Path | None = None,
    service_tier: str = "standard",
    allow_standard_fallback: bool = False,
    scene_workers: int = 1,
    star_workers: int = 1,
    resume: bool = False,
    l1_interaction_id: str | None = None,
    l1_resolution: str = "high",
    enforce_cache_warmup: bool = True,
    cache_min_hit_ratio: float = FLEX_CACHE_WARMUP_MIN_RATIO,
    max_scenes: int | None = None,
    frame_prompts_mode: str = DEFAULT_FRAME_PROMPTS_MODE,
    frame_prompts_channel: str = DEFAULT_FRAME_PROMPTS_CHANNEL,
    frame_prompts_runner: Any = None,
    timeout_sec: float = FLEX_MIN_TIMEOUT_SEC,
    background: bool = True,
    pending_ledger_path: Path | None = None,
) -> dict[str, Any]:
    """V2 Gemini 4 Neon (high) episode-root star-cache orchestrator (with legacy per-scene fallback).

    - Episode-root star mode (`l1_interaction_id` provided):
      1. Scene 1 runs serially first as warmup and passes the cache circuit breaker
         (`cache_hit_ratio >= 0.75`, and `cached_tokens >= 200k` for full-episode roots).
      2. Remaining scenes run at `scene_workers` (3-5) all chained directly to `l1_interaction_id`
         with 4-way strict match (`model`, `resolution`, `thinking_level`, `system_instruction`)
         and `file_uri=None` (only extreme-motion shots append tail `5.5-6.0 FPS high` clips).
      3. Gemini outputs ONLY per-scene lighting/expansion anchors + per-shot `video_prompt_en`;
         static first/last-frame prompts default to `mode="all_vision", channel="agy"` (AGY
         `Gemini 4 Neon` subagents inspect local 1080p PNG frames for both 9:16 & 16:9).
    - Legacy per-scene mode (`l1_interaction_id=None`): preserves per-scene L2->L3 star topology.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    l3_dir = out_dir / "l3_production"
    l3_dir.mkdir(parents=True, exist_ok=True)
    profile_spec = resolve_historical_profile(manifest=manifest)
    prompts = load_prompt_sections(profile=profile_spec.profile_id)
    sys_inst = prompts["SYSTEM_INSTRUCTION"]

    global_ctx = {
        "style_anchor_en": episode_bible.get("style_anchor_en"),
        "negative_anchor_en": episode_bible.get("negative_anchor_en"),
        "char_tokens": episode_bible.get("char_tokens"),
        "era_and_film_look": episode_bible.get("era_and_film_look"),
        "characters": episode_bible.get("characters"),
        "portrait_assets": manifest.get("portrait_assets", []),
    }
    scripts_by_id = {
        str(item.get("shot_id")): item
        for item in (episode_bible.get("shot_scripts") or [])
        if isinstance(item, dict) and item.get("shot_id")
    }
    voice_plan_by_id = {
        str(item.get("shot_id")): item
        for item in (episode_bible.get("voice_narration_plan") or [])
        if isinstance(item, dict) and item.get("shot_id")
    }
    shot_by_id = {s["shot_id"]: s for s in manifest["shots"]}
    scenes = episode_bible.get("scenes") or []
    covered_ids: set[str] = set()
    scene_entries: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
    if not 1 <= scene_workers <= 6 or not 1 <= star_workers <= 6:
        raise ValueError("场次与星形批次线程数须在 1–6")

    for idx, sc in enumerate(scenes, start=1):
        sc_id = str(sc.get("scene_id") or f"SC{idx:02d}")
        sc_shots = [shot_by_id[sid] for sid in (sc.get("shot_ids") or []) if sid in shot_by_id and sid not in covered_ids]
        for s in sc_shots:
            covered_ids.add(s["shot_id"])
        if sc_shots:
            scene_entries.append((sc_id, sc, sc_shots))

    missed = [s for s in manifest["shots"] if s["shot_id"] not in covered_ids]
    if missed:
        _log(f"WARNING: L1 场景表遗漏 {len(missed)} 个镜头，自动归入兜底场次 SC_EXTRA")
        scene_entries.append(("SC_EXTRA", {"scene_id": "SC_EXTRA", "title": "兜底补齐场次"}, missed))

    if max_scenes is not None and int(max_scenes) > 0:
        scene_entries = scene_entries[: int(max_scenes)]

    def run_scene(sc_id: str, sc: dict[str, Any], sc_shots: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
        local_prod_shots: list[dict[str, Any]] = []
        local_scene_lightings: dict[str, dict[str, Any]] = {}
        local_call_metrics: list[dict[str, Any]] = []

        sc_start = min(s["start_sec"] for s in sc_shots)
        sc_end = max(s["end_sec"] for s in sc_shots)
        sc_layers = ["frames", "audio"]
        sc_voice_plan = [voice_plan_by_id[s["shot_id"]] for s in sc_shots if s["shot_id"] in voice_plan_by_id]
        sc_meta = {
            "scene_id": sc_id,
            "title": sc.get("title"),
            "location_time_zh": sc.get("location_time_zh") or sc.get("location"),
            "start_sec": sc_start,
            "end_sec": sc_end,
            "shot_ids": [s["shot_id"] for s in sc_shots],
            "causal_purpose_zh": sc.get("causal_purpose_zh"),
            "transition_from_prev_zh": sc.get("transition_from_prev_zh"),
            "transition_to_next_zh": sc.get("transition_to_next_zh"),
            "pacing_and_subtext_zh": sc.get("pacing_and_subtext_zh"),
            "anchor_shot_id": sc.get("anchor_shot_id") or sc.get("anchor_shot_suggestion"),
            "voice_narration_plan": sc_voice_plan,
        }

        if l1_interaction_id:
            # V2 Episode-Root Star Mode: all scene calls chain directly to L1 root (no video re-send!)
            if len(sc_shots) <= int(short_scene_max_shots):
                patches = _collect_high_motion_patches(sc_shots, file_uri=file_uri, mime_type=mime_type)
                combined_prompt = (
                    f"{prompts['L2_L3_COMBINED_PROMPT']}\n\n"
                    f"【本场导演元数据与防撞计划】\n{json.dumps(sc_meta, ensure_ascii=False, indent=2)}\n\n"
                    f"【本场逐镜确定性分段与 L1 导演脚本】\n"
                    f"{json.dumps(_slim_shot_entries(sc_shots, scripts_by_id), ensure_ascii=False, indent=2)}"
                )
                _log(
                    f"[V2 总根星形续链] {sc_id} ({sc_start:.2f}s-{sc_end:.2f}s, {len(sc_shots)} 镜, "
                    f"prev={l1_interaction_id[:16]}..., 高动补看={len(patches)})..."
                )
                combined_path = l3_dir / f"shot_{sc_id}_combined_production.json"
                cached = _resume_shot_response(combined_path, sc_shots) if resume else None
                res = cached or eye.analyze_segment(
                    episode=str(manifest.get("episode_id") or ""),
                    service_tier=service_tier,
                    allow_standard_fallback=allow_standard_fallback,
                    file_uri=None,
                    mime_type=mime_type,
                    prompt=combined_prompt,
                    stage="L2",
                    fps=scene_base_fps,
                    resolution=l1_resolution,
                    content_layers=sc_layers,
                    model=model,
                    thinking_level=thinking_level,
                    json_mode=True,
                    system_instruction=sys_inst,
                    previous_interaction_id=l1_interaction_id,
                    extra_video_clips=patches or None,
                    store=True,
                    background=background,
                    timeout_sec=timeout_sec,
                    video_path_for_renew=video_path_for_renew,
                    ledger_path=ledger_path,
                    pending_ledger_path=pending_ledger_path if resume else None,
                    tag=f"V2_scene_{sc_id}_{model}",
                )
                parsed = res.get("parsed_json")
                if not isinstance(parsed, dict) or not isinstance(parsed.get("shots"), list):
                    (l3_dir / f"{sc_id}_combined_raw.txt").write_text(res.get("text", ""), encoding="utf-8")
                    raise RuntimeError(f"场次 {sc_id} 未能解析为含 scene_lighting 与 shots[] 的 JSON")
                sc_light = parsed.get("scene_lighting") if isinstance(parsed.get("scene_lighting"), dict) else {}
                local_scene_lightings[sc_id] = sc_light
                _write_json(out_dir / f"scene_{sc_id}_lighting.json", sc_light)
                if cached is None:
                    _write_json(combined_path, parsed)
                for p_shot in parsed["shots"]:
                    if isinstance(p_shot, dict):
                        p_shot["_scene_id"] = sc_id
                        p_shot["_batch_id"] = f"{sc_id}_STAR_EP"
                        p_shot["_l3_fps_used"] = scene_base_fps
                        p_shot["_l3_audio_kept"] = True
                        local_prod_shots.append(p_shot)
                local_call_metrics.append({
                    "mode": "episode_root_star_scene",
                    "scene_id": sc_id,
                    "previous_interaction_id": l1_interaction_id,
                    "shot_ids": [s["shot_id"] for s in sc_shots],
                    "high_fps_patch_count": len(patches),
                    "interaction_id": res.get("interaction_id"),
                    "elapsed_sec": res["elapsed_sec"],
                    "usage": res["usage"],
                    "resumed": bool(cached is not None),
                })
            else:
                # Extra-long scene (>10 shots) under episode root: batch 1 emits scene_lighting + batch1 shots,
                # remaining batches also star-chain to l1_interaction_id with scene_lighting injected.
                star_batches = _build_star_l3_batches(sc_shots, max_batch_shots=star_batch_max_shots)
                b1_shots = star_batches[0]
                b1_id = f"{sc_id}_B01"
                b1_patches = _collect_high_motion_patches(b1_shots, file_uri=file_uri, mime_type=mime_type)
                b1_prompt = (
                    f"{prompts['L2_L3_COMBINED_PROMPT']}\n\n"
                    f"【本超长场次元数据（第 1 批 {b1_id}，请同时输出整场 scene_lighting 与本批 shots[]）】\n"
                    f"{json.dumps(sc_meta, ensure_ascii=False, indent=2)}\n\n"
                    f"【本批次 ({b1_id}) 分段与 L1 导演脚本】\n"
                    f"{json.dumps(_slim_shot_entries(b1_shots, scripts_by_id), ensure_ascii=False, indent=2)}"
                )
                b1_path = l3_dir / f"shot_{b1_id}_production.json"
                cached_b1 = _resume_shot_response(b1_path, b1_shots) if resume else None
                b1_res = cached_b1 or eye.analyze_segment(
                    episode=str(manifest.get("episode_id") or ""),
                    service_tier=service_tier,
                    allow_standard_fallback=allow_standard_fallback,
                    file_uri=None,
                    mime_type=mime_type,
                    prompt=b1_prompt,
                    stage="L2",
                    fps=scene_base_fps,
                    resolution=l1_resolution,
                    content_layers=sc_layers,
                    model=model,
                    thinking_level=thinking_level,
                    json_mode=True,
                    system_instruction=sys_inst,
                    previous_interaction_id=l1_interaction_id,
                    extra_video_clips=b1_patches or None,
                    store=True,
                    background=background,
                    timeout_sec=timeout_sec,
                    video_path_for_renew=video_path_for_renew,
                    ledger_path=ledger_path,
                    pending_ledger_path=pending_ledger_path if resume else None,
                    tag=f"V2_scene_{b1_id}_{model}",
                )
                b1_parsed = b1_res.get("parsed_json")
                if not isinstance(b1_parsed, dict) or not isinstance(b1_parsed.get("shots"), list):
                    (l3_dir / f"{b1_id}_raw.txt").write_text(b1_res.get("text", ""), encoding="utf-8")
                    raise RuntimeError(f"超长场次首批 {b1_id} 未能解析为含 scene_lighting 与 shots[] 的 JSON")
                sc_light = b1_parsed.get("scene_lighting") if isinstance(b1_parsed.get("scene_lighting"), dict) else {}
                local_scene_lightings[sc_id] = sc_light
                _write_json(out_dir / f"scene_{sc_id}_lighting.json", sc_light)
                if cached_b1 is None:
                    _write_json(b1_path, b1_parsed)
                for p_shot in b1_parsed["shots"]:
                    if isinstance(p_shot, dict):
                        p_shot["_scene_id"] = sc_id
                        p_shot["_batch_id"] = b1_id
                        p_shot["_l3_fps_used"] = scene_base_fps
                        p_shot["_l3_audio_kept"] = True
                        local_prod_shots.append(p_shot)
                local_call_metrics.append({
                    "mode": "episode_root_star_long_b1",
                    "scene_id": sc_id,
                    "batch_id": b1_id,
                    "previous_interaction_id": l1_interaction_id,
                    "shot_ids": [s["shot_id"] for s in b1_shots],
                    "high_fps_patch_count": len(b1_patches),
                    "interaction_id": b1_res.get("interaction_id"),
                    "elapsed_sec": b1_res["elapsed_sec"],
                    "usage": b1_res["usage"],
                    "resumed": bool(cached_b1 is not None),
                })

                def run_ep_rest_batch(b_idx: int, b_shots: list[dict[str, Any]]):
                    batch_id = f"{sc_id}_B{b_idx:02d}"
                    patches = _collect_high_motion_patches(b_shots, file_uri=file_uri, mime_type=mime_type)
                    l3_prompt = (
                        f"{prompts['L3_CACHED_FOLLOWUP_PROMPT']}\n\n"
                        f"【本场已锁定的光场与扩画底座 ({sc_id})】\n{json.dumps(sc_light, ensure_ascii=False, indent=2)}\n\n"
                        f"【本批次 ({batch_id}) 分段与 L1 导演脚本】\n"
                        f"{json.dumps(_slim_shot_entries(b_shots, scripts_by_id), ensure_ascii=False, indent=2)}"
                    )
                    batch_path = l3_dir / f"shot_{batch_id}_production.json"
                    cached_b = _resume_shot_response(batch_path, b_shots) if resume else None
                    l3_res = cached_b or eye.analyze_segment(
                        episode=str(manifest.get("episode_id") or ""),
                        service_tier=service_tier,
                        allow_standard_fallback=allow_standard_fallback,
                        file_uri=None,
                        mime_type=mime_type,
                        prompt=l3_prompt,
                        stage="L3",
                        fps=scene_base_fps,
                        resolution=l1_resolution,
                        content_layers=sc_layers,
                        model=model,
                        thinking_level=thinking_level,
                        json_mode=True,
                        system_instruction=sys_inst,
                        previous_interaction_id=l1_interaction_id,
                        extra_video_clips=patches or None,
                        store=True,
                        background=background,
                        timeout_sec=timeout_sec,
                        video_path_for_renew=video_path_for_renew,
                        ledger_path=ledger_path,
                        pending_ledger_path=pending_ledger_path if resume else None,
                        tag=f"V2_scene_{batch_id}_{model}",
                    )
                    parsed_b = l3_res.get("parsed_json")
                    if not isinstance(parsed_b, dict) or not isinstance(parsed_b.get("shots"), list):
                        (l3_dir / f"{batch_id}_raw.txt").write_text(l3_res.get("text", ""), encoding="utf-8")
                        raise RuntimeError(f"超长场次续批 {batch_id} 未能解析为含 shots[] 的 JSON")
                    if cached_b is None:
                        _write_json(batch_path, parsed_b)
                    return b_idx, batch_id, b_shots, patches, l3_res, parsed_b, cached_b is not None

                rest_jobs = list(enumerate(star_batches[1:], start=2))
                for _b_idx, batch_id, b_shots, patches, l3_res, parsed_b, was_resumed in _ordered_jobs(
                    run_ep_rest_batch, rest_jobs, star_workers,
                ):
                    for p_shot in parsed_b["shots"]:
                        if isinstance(p_shot, dict):
                            p_shot["_scene_id"] = sc_id
                            p_shot["_batch_id"] = batch_id
                            p_shot["_l3_fps_used"] = scene_base_fps
                            p_shot["_l3_audio_kept"] = True
                            local_prod_shots.append(p_shot)
                    local_call_metrics.append({
                        "mode": "episode_root_star_long_rest",
                        "scene_id": sc_id,
                        "batch_id": batch_id,
                        "previous_interaction_id": l1_interaction_id,
                        "shot_ids": [s["shot_id"] for s in b_shots],
                        "high_fps_patch_count": len(patches),
                        "interaction_id": l3_res.get("interaction_id"),
                        "elapsed_sec": l3_res["elapsed_sec"],
                        "usage": l3_res["usage"],
                        "resumed": was_resumed,
                    })
            return local_prod_shots, local_scene_lightings, local_call_metrics

        # Legacy per-scene mode (when l1_interaction_id is None)
        if len(sc_shots) <= int(short_scene_max_shots):
            patches = _collect_high_motion_patches(sc_shots, file_uri=file_uri, mime_type=mime_type)
            combined_prompt = (
                f"{prompts['L2_L3_COMBINED_PROMPT']}\n\n"
                f"【L1 全局基调与角色/肖像清单】\n{json.dumps(global_ctx, ensure_ascii=False, indent=2)}\n\n"
                f"【本短场次基本信息】\n{json.dumps(sc_meta, ensure_ascii=False, indent=2)}\n\n"
                f"【本场必须逐镜输出的确定性分段清单】\n{json.dumps(_slim_shot_entries(sc_shots, scripts_by_id), ensure_ascii=False, indent=2)}"
            )
            _log(
                f"[L2+L3 短场合并] {sc_id} ({sc_start:.2f}s-{sc_end:.2f}s, {len(sc_shots)} 镜, "
                f"高动补看={len(patches)}) model={model} fps={scene_base_fps} layers={sc_layers}..."
            )
            combined_path = l3_dir / f"shot_{sc_id}_combined_production.json"
            cached = _resume_shot_response(combined_path, sc_shots) if resume else None
            res = cached or eye.analyze_segment(
                episode=str(manifest.get("episode_id") or ""),
                service_tier=service_tier,
                allow_standard_fallback=allow_standard_fallback,
                file_uri=file_uri,
                mime_type=mime_type,
                prompt=combined_prompt,
                stage="L2",
                fps=scene_base_fps,
                start_offset=sc_start,
                end_offset=sc_end,
                resolution="high",
                content_layers=sc_layers,
                model=model,
                thinking_level=thinking_level,
                json_mode=True,
                system_instruction=sys_inst,
                extra_video_clips=patches or None,
                store=True,
                timeout_sec=timeout_sec,
                video_path_for_renew=video_path_for_renew,
                ledger_path=ledger_path,
                tag=f"L2L3_short_{sc_id}_{model}",
            )
            parsed = res.get("parsed_json")
            if not isinstance(parsed, dict) or not isinstance(parsed.get("shots"), list):
                (l3_dir / f"{sc_id}_combined_raw.txt").write_text(res["text"], encoding="utf-8")
                raise RuntimeError(f"短场合并 {sc_id} 未能解析为含 scene_lighting 与 shots[] 的 JSON")
            sc_light = parsed.get("scene_lighting") if isinstance(parsed.get("scene_lighting"), dict) else {}
            local_scene_lightings[sc_id] = sc_light
            _write_json(out_dir / f"scene_{sc_id}_lighting.json", sc_light)
            if cached is None:
                _write_json(combined_path, parsed)

            for p_shot in parsed["shots"]:
                if isinstance(p_shot, dict):
                    p_shot["_scene_id"] = sc_id
                    p_shot["_batch_id"] = f"{sc_id}_COMBINED"
                    p_shot["_l3_fps_used"] = scene_base_fps
                    p_shot["_l3_audio_kept"] = True
                    local_prod_shots.append(p_shot)
            local_call_metrics.append({
                "mode": "short_combined",
                "scene_id": sc_id,
                "shot_ids": [s["shot_id"] for s in sc_shots],
                "high_fps_patch_count": len(patches),
                "interaction_id": res.get("interaction_id"),
                "elapsed_sec": res["elapsed_sec"],
                "usage": res["usage"],
            })
        else:
            l2_prompt = (
                f"{prompts['L2_PROMPT']}\n\n"
                f"【L1 全局基调与角色/肖像清单】\n{json.dumps(global_ctx, ensure_ascii=False, indent=2)}\n\n"
                f"【当前长场次元数据】\n{json.dumps(sc_meta, ensure_ascii=False, indent=2)}\n\n"
                f"【本场完整分段详情】\n{json.dumps(_slim_shot_entries(sc_shots, scripts_by_id), ensure_ascii=False, indent=2)}"
            )
            _log(
                f"[L2 长场建基] {sc_id} ({sc_start:.2f}s-{sc_end:.2f}s, {len(sc_shots)} 镜) "
                f"model={model} fps={scene_base_fps} layers={sc_layers} store=True..."
            )
            lighting_path = out_dir / f"scene_{sc_id}_lighting.json"
            cached_l2 = _resume_l2_response(lighting_path, file_uri, model) if resume else None
            l2_res = cached_l2 or eye.analyze_segment(
                episode=str(manifest.get("episode_id") or ""),
                service_tier=service_tier,
                allow_standard_fallback=allow_standard_fallback,
                file_uri=file_uri,
                mime_type=mime_type,
                prompt=l2_prompt,
                stage="L2",
                fps=scene_base_fps,
                start_offset=sc_start,
                end_offset=sc_end,
                resolution="high",
                content_layers=sc_layers,
                model=model,
                thinking_level=thinking_level,
                json_mode=True,
                system_instruction=sys_inst,
                store=True,
                timeout_sec=timeout_sec,
                video_path_for_renew=video_path_for_renew,
                ledger_path=ledger_path,
                tag=f"L2_base_{sc_id}_{model}",
            )
            sc_light = l2_res.get("parsed_json")
            if not isinstance(sc_light, dict):
                (out_dir / f"scene_{sc_id}_lighting_raw.txt").write_text(l2_res["text"], encoding="utf-8")
                raise RuntimeError(f"长场 L2 基座 {sc_id} 未能解析为 JSON")
            l2_inter_id = l2_res.get("interaction_id")
            if not l2_inter_id:
                raise RuntimeError(f"长场 L2 基座 {sc_id} 未返回 interaction_id，无法建立星形缓存续链")

            local_scene_lightings[sc_id] = sc_light
            if cached_l2 is None:
                _write_json(lighting_path, {**sc_light, "_l2_resume": {
                    "interaction_id": l2_inter_id, "model": model, "file_uri": file_uri,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }})
            local_call_metrics.append({
                "mode": "long_l2_base",
                "scene_id": sc_id,
                "shot_ids": [s["shot_id"] for s in sc_shots],
                "interaction_id": l2_inter_id,
                "elapsed_sec": l2_res["elapsed_sec"],
                "usage": l2_res["usage"],
            })

            star_batches = _build_star_l3_batches(sc_shots, max_batch_shots=star_batch_max_shots)

            def run_star_batch(b_idx: int, b_shots: list[dict[str, Any]]) -> tuple[int, str, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
                batch_id = f"{sc_id}_B{b_idx:02d}"
                patches = _collect_high_motion_patches(b_shots, file_uri=file_uri, mime_type=mime_type)
                l3_prompt = (
                    f"{prompts['L3_CACHED_FOLLOWUP_PROMPT']}\n\n"
                    f"【本批次 ({batch_id}) 必须逐镜输出的确定性分段清单】\n"
                    f"{json.dumps(_slim_shot_entries(b_shots, scripts_by_id), ensure_ascii=False, indent=2)}"
                )
                _log(
                    f"[L3 星形缓存续链] {batch_id} ({[s['shot_id'] for s in b_shots]}, "
                    f"prev={l2_inter_id[:16]}..., 高动补看={len(patches)})..."
                )
                batch_path = l3_dir / f"shot_{batch_id}_production.json"
                cached = _resume_shot_response(batch_path, b_shots) if resume else None
                l3_res = cached or eye.analyze_segment(
                    episode=str(manifest.get("episode_id") or ""),
                    service_tier=service_tier,
                    allow_standard_fallback=allow_standard_fallback,
                    file_uri=None,
                    mime_type=mime_type,
                    prompt=l3_prompt,
                    stage="L3",
                    fps=scene_base_fps,
                    resolution="high",
                    content_layers=sc_layers,
                    model=model,
                    thinking_level=thinking_level,
                    json_mode=True,
                    system_instruction=sys_inst,
                    previous_interaction_id=l2_inter_id,
                    extra_video_clips=patches or None,
                    store=True,
                    timeout_sec=timeout_sec,
                    video_path_for_renew=video_path_for_renew,
                    ledger_path=ledger_path,
                    tag=f"L3_star_{batch_id}_{model}",
                )
                parsed = l3_res.get("parsed_json")
                if not isinstance(parsed, dict) or not isinstance(parsed.get("shots"), list):
                    (l3_dir / f"{batch_id}_raw.txt").write_text(l3_res["text"], encoding="utf-8")
                    raise RuntimeError(f"长场 L3 星形批次 {batch_id} 未能解析为含 shots[] 的 JSON")
                if cached is None:
                    _write_json(batch_path, parsed)
                return b_idx, batch_id, b_shots, patches, l3_res, parsed

            jobs = list(enumerate(star_batches, start=1))
            for _b_idx, batch_id, b_shots, patches, l3_res, parsed in _ordered_jobs(
                run_star_batch, jobs, star_workers,
            ):
                for p_shot in parsed["shots"]:
                    if isinstance(p_shot, dict):
                        p_shot["_scene_id"] = sc_id
                        p_shot["_batch_id"] = batch_id
                        p_shot["_l3_fps_used"] = scene_base_fps
                        p_shot["_l3_audio_kept"] = True
                        local_prod_shots.append(p_shot)
                local_call_metrics.append({
                    "mode": "long_l3_star",
                    "scene_id": sc_id,
                    "batch_id": batch_id,
                    "previous_interaction_id": l2_inter_id,
                    "shot_ids": [s["shot_id"] for s in b_shots],
                    "high_fps_patch_count": len(patches),
                    "elapsed_sec": l3_res["elapsed_sec"],
                    "usage": l3_res["usage"],
                })
        return local_prod_shots, local_scene_lightings, local_call_metrics

    scene_lightings: dict[str, dict[str, Any]] = {}
    all_prod_shots: list[dict[str, Any]] = []
    call_metrics: list[dict[str, Any]] = []
    warmup_telemetry: dict[str, Any] | None = None

    if l1_interaction_id and enforce_cache_warmup and scene_entries:
        # Guardrail: ALWAYS warm up scene #1 serially and verify cache hit before fanning out concurrency
        first_entry = scene_entries[0]
        w_shots, w_lights, w_calls = run_scene(*first_entry)
        warmup_telemetry = _check_flex_cache_warmup_breaker(
            first_entry[0], w_calls, min_hit_ratio=cache_min_hit_ratio,
        )
        all_prod_shots.extend(w_shots)
        scene_lightings.update(w_lights)
        call_metrics.extend(w_calls)
        remaining_entries = scene_entries[1:]
    else:
        remaining_entries = scene_entries

    if remaining_entries:
        for shot_rows, lights, scene_calls in _ordered_jobs(run_scene, remaining_entries, scene_workers):
            all_prod_shots.extend(shot_rows)
            scene_lightings.update(lights)
            call_metrics.extend(scene_calls)

    shot_order = {row["shot_id"]: index for index, row in enumerate(manifest["shots"])}
    all_prod_shots.sort(key=lambda row: shot_order.get(row.get("shot_id"), len(shot_order)))

    # Decoupled static first/last-frame prompt generation (default: all_vision via AGY subagents)
    all_prod_shots = generate_static_frame_prompts(
        manifest,
        episode_bible,
        scene_lightings,
        all_prod_shots,
        out_dir=l3_dir,
        profile=profile_spec.profile_id,
        mode=frame_prompts_mode,
        channel=frame_prompts_channel,
        max_workers=min(3, max(1, scene_workers)),
        resume=resume,
        runner=frame_prompts_runner,
    )

    _write_merged_production(
        l3_dir, shot_by_id, all_prod_shots,
        scene_lightings=scene_lightings, episode_bible=episode_bible, manifest=manifest,
    )
    csv_path = export_production_csv(
        manifest, scene_lightings, all_prod_shots, l3_dir / "production_sheet.csv",
        episode_bible=episode_bible,
    )
    agy_pending_ids = [
        str(row.get("shot_id") or "")
        for row in all_prod_shots
        if row.get("_frame_prompt_source") == "agy_pending"
    ]
    agy_manifest_path = l3_dir / "agy_frame_prompt_packs" / "manifest.json"
    metrics = {
        "profile": profile_spec.profile_id,
        "target_aspect_ratio": profile_spec.target_aspect_ratio,
        "model": model,
        "thinking_level": thinking_level,
        "l1_interaction_id": l1_interaction_id,
        "l1_resolution": l1_resolution if l1_interaction_id else None,
        "warmup_telemetry": warmup_telemetry,
        "frame_prompts_mode": frame_prompts_mode,
        "frame_prompts_channel": frame_prompts_channel,
        "agy_frame_prompts_pending_count": len(agy_pending_ids),
        "agy_frame_prompt_packs_manifest": str(agy_manifest_path) if agy_pending_ids and agy_manifest_path.is_file() else None,
        "calls": call_metrics,
        "production_csv": str(csv_path),
    }
    _write_json(l3_dir / "star_cache_metrics.json", metrics)
    return {
        "scene_lightings": scene_lightings,
        "shots": all_prod_shots,
        "production_csv": str(csv_path),
        "metrics": metrics,
        "warmup_telemetry": warmup_telemetry,
    }


def _cmd_hist_cut(args: argparse.Namespace) -> int:
    work_dir = Path(args.out_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    video_to_use = Path(args.video).resolve()

    if args.slice_clip and (args.window_start is not None or args.window_end is not None):
        sliced = work_dir / f"{args.episode_id}_slice_cfr.mp4"
        _log(f"正在切出本地 0-based CFR 测试切片：{sliced}")
        extract_cfr_slice(
            video_to_use,
            sliced,
            start_sec=args.window_start,
            end_sec=args.window_end,
        )
        video_to_use = sliced

    already_sliced_no_cuts = bool(args.slice_clip and not args.cuts)
    manifest = build_shots_manifest(
        episode_id=args.episode_id,
        video_path=video_to_use,
        out_dir=work_dir,
        cuts_path=args.cuts,
        asr_path=args.asr,
        portraits_dir=args.portraits_dir,
        window_start=None if already_sliced_no_cuts else args.window_start,
        window_end=None if already_sliced_no_cuts else args.window_end,
        rebase_zero=False if already_sliced_no_cuts else bool(args.slice_clip or args.rebase_zero),
        max_shot_sec=float(args.max_shot_sec),
        export_clips=bool(args.export_clips),
        profile=getattr(args, "profile", PROFILE_HISTORICAL_9X16),
        target_aspect_ratio=getattr(args, "target_aspect", None),
    )
    print(json.dumps({
        "status": "ok",
        "profile": manifest["profile"],
        "target_aspect_ratio": manifest["target_aspect_ratio"],
        "manifest_path": str(work_dir / "shots_manifest.json"),
        "shot_count": manifest["shot_count"],
        "high_motion_or_flicker_shots": manifest["high_motion_or_flicker_shots"],
        "suspect_internal_cut_shots": manifest.get("suspect_internal_cut_shots", []),
        "dialogue_shots": manifest["dialogue_shots"],
    }, ensure_ascii=False, indent=2))
    return 0


def _cmd_hist_run(args: argparse.Namespace) -> int:
    work_dir = Path(args.out_dir).resolve()
    manifest_path = work_dir / "shots_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"未找到 {manifest_path}，请先运行 hist-cut")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    explicit_profile = getattr(args, "profile", None)
    profile_spec = resolve_historical_profile(explicit_profile, manifest=manifest)
    if explicit_profile and manifest.get("profile") and manifest.get("profile") != profile_spec.profile_id:
        raise ValueError(
            f"--profile {profile_spec.profile_id} 与 shots_manifest.json 已锁定流派 {manifest.get('profile')} 冲突"
        )
    manifest.setdefault("profile", profile_spec.profile_id)
    manifest.setdefault("remake_profile", profile_spec.profile_id)
    manifest.setdefault("target_aspect_ratio", profile_spec.target_aspect_ratio)
    manifest.setdefault("aspect_ratio", profile_spec.target_aspect_ratio)
    video_path = Path(manifest["video_path"]).resolve()
    ledger_path = work_dir / ".video_eye_ledger.json"
    usage_log_path = work_dir / "video_eye_usage.jsonl"

    eye = VideoEyeClient(usage_log_path=usage_log_path)
    uploaded: dict[str, Any] | None = None
    try:
        uploaded = eye.upload_episode(
            video_path,
            ledger_path=ledger_path,
            force_reupload=bool(args.force_reupload),
        )
        manifest["file_uri"] = uploaded["file_uri"]
        manifest["file_name"] = uploaded["file_name"]
        _write_json(manifest_path, manifest)

        ab_models: list[str]
        if args.ab_l1_l2:
            ab_models = ["gemini-4-hydrogen", "gemini-4-neon"]
        else:
            ab_models = [args.l1_l2_model]

        l3_out: dict[str, Any] | None = None
        l1_deliverables: dict[str, str] | None = None
        l1_thinking = getattr(args, "thinking_level", DEFAULT_THINKING_BY_STAGE["L1"])
        l3_thinking = getattr(args, "l3_thinking_level", None) or l1_thinking
        l1_resolution = getattr(args, "l1_resolution", "high")
        l1_fps = float(getattr(args, "l1_fps", L1_EPISODE_ROOT_FPS))
        l1_only = bool(getattr(args, "l1_only", False))
        use_star_cache = (not args.ab_l1_l2) and (not args.skip_l3) and (not getattr(args, "legacy_split_l3", False))

        if use_star_cache or l1_only:
            if not l1_only and l3_thinking != l1_thinking:
                raise ValueError(
                    f"星形缓存要求 L1 与 L2/L3 思考档位严格一致（收到 L1={l1_thinking!r}, L3={l3_thinking!r}）"
                )
            prompts = load_prompt_sections(profile=profile_spec.profile_id)
            compact_shots = [
                {
                    "shot_id": s["shot_id"],
                    "parent_shot_id": s["parent_shot_id"],
                    "start_sec": s["start_sec"],
                    "end_sec": s["end_sec"],
                    "duration_sec": s["duration_sec"],
                    "chain_from_prev": s["chain_from_prev"],
                    "has_dialogue": s["has_dialogue"],
                    **_shot_flow_locks(s),
                    "dialogue_lines": s["dialogue_lines"],
                    "motion_tier": s["motion_analysis"]["motion_tier"],
                    "recommended_l3_fps": s["recommended_l3_fps"],
                    "suspect_internal_cuts": s.get("suspect_internal_cuts") or [],
                }
                for s in manifest["shots"]
            ]
            l1_user = (
                f"{prompts['L1_PROMPT']}\n\n"
                f"【输入参数】\n"
                f"- episode_id: {manifest.get('episode_id') or ''}\n"
                f"- 可用历史人物肖像资产清单: {json.dumps(manifest.get('portrait_assets', []), ensure_ascii=False)}\n"
                f"- 本段 ASR 对白清单: {json.dumps(manifest.get('asr_segments_in_window', []), ensure_ascii=False)}\n"
                f"- 确定性物理切点与分段清单 shots_manifest:\n"
                f"{json.dumps(compact_shots, ensure_ascii=False, indent=2)}"
            )
            _log(
                f"[V2 L1 总根] model={args.l1_l2_model} fps={l1_fps} resolution={l1_resolution} "
                f"thinking={l1_thinking} tier={getattr(args, 'service_tier', 'flex')} layers=['frames','audio']..."
            )
            episode_bible_path = work_dir / "episode_bible.json"
            cached_l1 = (
                _resume_l1_response(
                    episode_bible_path,
                    file_uri=uploaded["file_uri"],
                    model=args.l1_l2_model,
                    resolution=l1_resolution,
                    thinking_level=l1_thinking,
                    fps=l1_fps,
                )
                if getattr(args, "resume", True)
                else None
            )
            pending_ledger_path = work_dir / ".video_eye_pending.json"
            run_timeout = float(getattr(args, "timeout_sec", FLEX_MIN_TIMEOUT_SEC))
            use_background = not bool(getattr(args, "no_background", False))
            l1_res = cached_l1 or eye.analyze_segment(
                episode=str(manifest.get("episode_id") or ""),
                service_tier=getattr(args, "service_tier", "flex"),
                allow_standard_fallback=getattr(args, "allow_standard_fallback", False),
                file_uri=uploaded["file_uri"],
                mime_type=uploaded["mime_type"],
                prompt=l1_user,
                stage="L1",
                fps=l1_fps,
                resolution=l1_resolution,
                content_layers=["frames", "audio"],
                model=args.l1_l2_model,
                thinking_level=l1_thinking,
                json_mode=True,
                system_instruction=prompts["SYSTEM_INSTRUCTION"],
                store=True,
                background=use_background,
                timeout_sec=run_timeout,
                video_path_for_renew=video_path,
                ledger_path=ledger_path,
                resume_interaction_id=getattr(args, "resume_l1_id", None),
                pending_ledger_path=pending_ledger_path if getattr(args, "resume", True) else None,
                tag=f"L1_root_{args.l1_l2_model}",
            )
            episode_bible = l1_res.get("parsed_json")
            if not isinstance(episode_bible, dict):
                (work_dir / "episode_bible_raw.txt").write_text(l1_res.get("text", ""), encoding="utf-8")
                raise RuntimeError("L1 返回内容未能解析为 JSON")
            l1_inter_id = l1_res.get("interaction_id")
            if cached_l1 is None:
                _write_json(
                    episode_bible_path,
                    {
                        **episode_bible,
                        "_l1_resume": {
                            "interaction_id": l1_inter_id,
                            "file_uri": uploaded["file_uri"],
                            "model": args.l1_l2_model,
                            "resolution": l1_resolution,
                            "thinking_level": l1_thinking,
                            "fps": l1_fps,
                            "created_at": datetime.now(timezone.utc).isoformat(),
                        },
                    },
                )
            # Render 4 human-readable docs deterministically via Python (0 LLM output tokens)
            l1_deliverables = render_l1_deliverables(episode_bible, manifest, work_dir)
            _log(f"[L1 本地渲染完成] 4 份工作文档已输出至 {work_dir / 'l1_deliverables'}")

            # Optional automatic cut-anomaly repair before scene continuation
            cut_anomalies = episode_bible.get("cut_anomalies") or []
            if getattr(args, "apply_cut_anomalies", False) and cut_anomalies:
                manifest = apply_cut_anomalies(manifest, cut_anomalies, out_dir=work_dir)
                _log("已完成漏切异常补切，重新渲染 L1 分镜交付物...")
                l1_deliverables = render_l1_deliverables(episode_bible, manifest, work_dir)

            if not l1_only:
                l3_out = run_l2_l3_star_cached(
                    eye,
                    manifest,
                    episode_bible,
                    file_uri=uploaded["file_uri"],
                    mime_type=uploaded["mime_type"],
                    out_dir=work_dir,
                    model=args.l3_model,
                    service_tier=getattr(args, "service_tier", "flex"),
                    allow_standard_fallback=getattr(args, "allow_standard_fallback", False),
                    scene_workers=getattr(args, "scene_workers", 3),
                    star_workers=getattr(args, "star_workers", 3),
                    resume=getattr(args, "resume", True),
                    thinking_level=l3_thinking,
                    l1_interaction_id=l1_inter_id if args.l3_model == args.l1_l2_model else None,
                    l1_resolution=l1_resolution,
                    enforce_cache_warmup=not getattr(args, "no_cache_circuit_breaker", False),
                    max_scenes=getattr(args, "max_scenes", None),
                    frame_prompts_mode=getattr(args, "frame_prompts", DEFAULT_FRAME_PROMPTS_MODE),
                    frame_prompts_channel=getattr(args, "frame_prompts_channel", DEFAULT_FRAME_PROMPTS_CHANNEL),
                    timeout_sec=run_timeout,
                    background=use_background,
                    pending_ledger_path=pending_ledger_path if getattr(args, "resume", True) else None,
                    video_path_for_renew=video_path,
                    ledger_path=ledger_path,
                )
        else:
            l1_l2_outputs: dict[str, Any] = {}
            for mdl in ab_models:
                sub_dir = work_dir / (f"l1_l2_{mdl}" if args.ab_l1_l2 else ".")
                l1_l2_outputs[mdl] = run_l1_l2_stage(
                    eye,
                    manifest,
                    file_uri=uploaded["file_uri"],
                    mime_type=uploaded["mime_type"],
                    out_dir=sub_dir,
                    l1_model=mdl,
                    l2_model=mdl,
                    thinking_level=l1_thinking,
                    video_path_for_renew=video_path,
                    ledger_path=ledger_path,
                )

            if not args.skip_l3:
                if args.l3_source_model:
                    base_model = args.l3_source_model
                elif DEFAULT_L1_L2_MODEL in l1_l2_outputs:
                    base_model = DEFAULT_L1_L2_MODEL
                else:
                    base_model = ab_models[0]
                base_l1_l2 = l1_l2_outputs[base_model]
                l3_out = run_l3_stage(
                    eye,
                    manifest,
                    base_l1_l2["episode_bible"],
                    base_l1_l2["scene_lightings"],
                    file_uri=uploaded["file_uri"],
                    mime_type=uploaded["mime_type"],
                    out_dir=work_dir / "l3_production",
                    l3_model=args.l3_model,
                    thinking_level=l3_thinking,
                    video_path_for_renew=video_path,
                    ledger_path=ledger_path,
                )

        deleted_info = None
        if args.delete_after and uploaded.get("file_name"):
            deleted_info = eye.delete_episode(uploaded["file_name"], ledger_path=ledger_path)

        usage_summary = summarize_usage_log(usage_log_path)
        run_summary = {
            "status": "ok",
            "profile": profile_spec.profile_id,
            "target_aspect_ratio": profile_spec.target_aspect_ratio,
            "episode_id": str(manifest.get("episode_id") or ""),
            "file_uri": uploaded["file_uri"],
            "file_name": uploaded["file_name"],
            "reused_upload": uploaded["reused"],
            "ab_l1_l2_models": ab_models,
            "l1_resolution": l1_resolution,
            "l1_fps": l1_fps,
            "l1_l2_thinking_level": l1_thinking,
            "l1_only": l1_only,
            "l1_deliverables": l1_deliverables,
            "l3_model": None if (args.skip_l3 or l1_only) else args.l3_model,
            "l3_thinking_level": None if (args.skip_l3 or l1_only) else l3_thinking,
            "warmup_telemetry": l3_out.get("warmup_telemetry") if l3_out else None,
            "production_csv": l3_out["production_csv"] if l3_out else None,
            "deleted_after": deleted_info,
            "usage_summary": usage_summary,
        }
        _write_json(work_dir / "run_summary.json", run_summary)
        print(json.dumps(run_summary, ensure_ascii=False, indent=2))
        return 0
    finally:
        eye.close()


def _patch_frame_defect(report: Any) -> bool:
    if isinstance(report, dict):
        return any(
            key.casefold() in {"frame_defect", "sticker", "face_drift", "outpaint_distortion"} and bool(value)
            or _patch_frame_defect(value)
            for key, value in report.items()
        )
    if isinstance(report, list):
        return any(_patch_frame_defect(value) for value in report)
    return isinstance(report, str) and bool(re.search(
        r"\b(FRAME_DEFECT|RETRY_KEYFRAME|sticker|face_drift|outpaint_distortion)\b",
        report, re.IGNORECASE,
    ))


def _find_patch_file_uri(path: Path, now: datetime) -> tuple[str, str] | None:
    ledger = _optional_json_object(path)
    if not ledger:
        return None
    records = [ledger]
    for value in ledger.values():
        if isinstance(value, dict):
            records.append(value)
        elif isinstance(value, list):
            records.extend(row for row in value if isinstance(row, dict))
    for row in records:
        uri = row.get("file_uri")
        if not isinstance(uri, str) or not uri or row.get("deleted_at") or row.get("deleted"):
            continue
        stamp = next((row.get(key) for key in (
            "patch_reuse_created_at", "uploaded_at", "uploaded_at_utc", "uploaded_utc",
            "timestamp", "created_at", "created_at_utc",
        ) if row.get(key)), None)
        try:
            created = (
                datetime.fromtimestamp(stamp, timezone.utc) if isinstance(stamp, (int, float))
                else datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            )
            age = now - (created if created.tzinfo is not None else created.replace(tzinfo=timezone.utc))
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        if timedelta(0) <= age < timedelta(hours=44):
            return uri, str(row.get("mime_type") or "video/mp4")
    return None


def _patch_video_fields(shot: dict[str, Any]) -> dict[str, str]:
    return {
        key: value for key, value in shot.items()
        if isinstance(value, str) and value.strip() and "prompt" in key.lower()
        and any(name in key.lower() for name in ("video", "veo", "omni"))
        and "frame" not in key.lower()
    }


def _patch_local_clip(out_dir: Path, manifest: dict[str, Any], shot: dict[str, Any], target: Path) -> Path:
    for key in ("orig_clip_mp4", "source_clip_path", "clip_path", "source_clip", "original_clip"):
        value = shot.get(key)
        if isinstance(value, str) and value:
            candidate = Path(value)
            clip = candidate if candidate.is_absolute() else (out_dir / candidate)
            if clip.is_file():
                return clip
    for sub in ("orig_clips", "clips"):
        clip = out_dir / sub / f"{shot['shot_id']}.mp4"
        if clip.is_file():
            return clip

    raw_source = str(manifest.get("video_path") or "")
    source_path = Path(raw_source) if raw_source else Path()
    source = source_path if source_path.is_absolute() else (out_dir / source_path)
    start = float(shot["start_sec"])
    duration = float(shot["end_sec"]) - start
    if not raw_source or not source.is_file():
        raise FileNotFoundError(f"未找到原片或本地单镜切片：{source}")
    if not math.isfinite(start) or not math.isfinite(duration) or start < 0 or not 0 < duration <= 10:
        raise ValueError("单镜原片时间窗须有效且不超过 10 秒")
    subprocess.run([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-ss", str(start),
        "-i", str(source), "-t", str(duration), "-map", "0:v:0", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "fast", "-c:a", "aac", str(target),
    ], check=True, capture_output=True)
    return target


def run_shot_patch(
    *, out_dir: str | Path, shot_id: str, reason: str, qc_report: str | Path | None = None,
    first_frame_9x16: str | Path | None = None, last_frame_9x16: str | Path | None = None,
    first_frame: str | Path | None = None, last_frame: str | Path | None = None,
    profile: str | None = None,
    service_tier: str = "standard", fps: float = 4.5, force_patch: bool = False,
    eye: VideoEyeClient | None = None,
) -> dict[str, Any]:
    out_dir = Path(out_dir).resolve()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", shot_id) or not reason.strip():
        raise ValueError("须提供合法 shot-id 和具体返修原因")
    if not 4.0 <= fps <= 6.0:
        raise ValueError("hist-patch --fps 须在 4.0–6.0")
    manifest_probe = _optional_json_object(out_dir / "shots_manifest.json")
    profile_spec = resolve_historical_profile(profile, manifest=manifest_probe)
    report = None
    if qc_report is not None:
        report = json.loads(Path(qc_report).read_text(encoding="utf-8"))
    if _patch_frame_defect(report) or _patch_frame_defect(reason):
        return {"passed": False, "status": "FRAME_DEFECT", "shot_id": shot_id,
                "profile": profile_spec.profile_id,
                "action": f"退回 P2 修复并复核 {profile_spec.target_aspect_ratio} 首尾帧"}

    shots_path = out_dir / "shots_l3.json"
    if not shots_path.is_file() and (out_dir / "l3_production" / "shots_l3.json").is_file():
        shots_path = out_dir / "l3_production" / "shots_l3.json"
    manifest = manifest_probe
    if manifest is None:
        raise FileNotFoundError("找不到有效的 shots_manifest.json")
    production = _optional_json_object(shots_path) or {}
    shots = production.get("shots") or []
    shot = next((row for row in shots if isinstance(row, dict) and row.get("shot_id") == shot_id), None)
    if shot is None:
        raise ValueError(f"shots_l3.json 中找不到镜头 {shot_id}")
    count = int(shot.get("patch_count") or 0)
    if count >= 2 and not force_patch:
        return {"passed": False, "status": "PATCH_LIMIT_REACHED", "shot_id": shot_id, "patch_count": count,
                "action": "切换 veo-lite / omni-1.2-flash，或拆短并加过渡帧"}
    original = next((row for row in manifest.get("shots", []) if row.get("shot_id") == shot_id), None)
    if original is None:
        raise ValueError(f"shots_manifest.json 中找不到镜头 {shot_id}")
    scene_id = str(shot.get("_scene_id") or shot.get("scene_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", scene_id):
        raise ValueError(f"镜头 {shot_id} 缺少合法场次 ID")
    lighting = _optional_json_object(out_dir / f"scene_{scene_id}_lighting.json") or {}
    if not lighting:
        raise ValueError(f"镜头 {shot_id} 缺少场次光场锁")
    old_prompts = _patch_video_fields(shot)
    if not old_prompts:
        raise ValueError(f"镜头 {shot_id} 缺少可微创补写的视频词字段")
    eff_first = first_frame if first_frame is not None else first_frame_9x16
    eff_last = last_frame if last_frame is not None else last_frame_9x16
    images = []
    for label, frame in ((f"{profile_spec.target_aspect_ratio} 首帧", eff_first), (f"{profile_spec.target_aspect_ratio} 尾帧", eff_last)):
        if frame is not None:
            candidate = Path(frame)
            frame_path = candidate if candidate.is_absolute() else (out_dir / candidate)
            if not frame_path.is_file():
                raise FileNotFoundError(frame_path)
            images.append({"path": frame_path, "label": label})
    episode = str(manifest.get("episode_id") or "")
    check_official_gemini_budget(episode=episode)
    sections = load_prompt_sections(profile=profile_spec.profile_id)
    prompt = sections["PATCH_PROMPT"] + "\n\n" + json.dumps({
        "shot_id": shot_id, "reason": reason, "qc_report": report,
        "scene_lighting": {key: value for key, value in lighting.items() if not key.startswith("_")},
        "old_video_prompts": old_prompts,
    }, ensure_ascii=False, indent=2)
    ledger = out_dir / ".video_eye_ledger.json"
    if not ledger.is_file():
        ledger = out_dir / "video_eye_ledger.json"
    reuse = _find_patch_file_uri(ledger, datetime.now(timezone.utc))
    owns_eye = eye is None
    eye = eye or VideoEyeClient(usage_log_path=out_dir / "video_eye_usage.jsonl")
    try:
        with tempfile.TemporaryDirectory(prefix="hist-patch-", dir=out_dir) as temporary:
            upload = None
            try:
                if reuse:
                    file_uri, mime_type = reuse
                    start_offset, end_offset = original["start_sec"], original["end_sec"]
                else:
                    clip = _patch_local_clip(out_dir, manifest, original, Path(temporary) / "source.mp4")
                    upload = eye.upload_episode(clip)
                    file_uri, mime_type = upload["file_uri"], upload.get("mime_type") or "video/mp4"
                    start_offset = end_offset = None
                result = eye.analyze_segment(
                    file_uri=file_uri, mime_type=mime_type, prompt=prompt, stage="PATCH",
                    model=DEFAULT_L3_MODEL, resolution="high", thinking_level=DEFAULT_THINKING_BY_STAGE["PATCH"],
                    json_mode=True, fps=fps, start_offset=start_offset, end_offset=end_offset,
                    has_dialogue=bool(original.get("has_dialogue")), extra_image_paths=images,
                    episode=episode, service_tier=service_tier, tag=f"PATCH_{shot_id}",
                )
            finally:
                if upload and upload.get("file_name"):
                    eye.delete_episode(upload["file_name"])
    finally:
        if owns_eye:
            eye.close()

    revised = result.get("parsed_json")
    if _patch_frame_defect(revised):
        return {"passed": False, "status": "FRAME_DEFECT", "shot_id": shot_id,
                "profile": profile_spec.profile_id,
                "action": f"退回 P2 修复并复核 {profile_spec.target_aspect_ratio} 首尾帧"}
    if not isinstance(revised, dict) or revised.get("shot_id") != shot_id or set(revised) - {"shot_id", *old_prompts}:
        raise ValueError("新版词必须只含目标镜号和既有视频词字段")
    changes = {key: revised[key] for key in old_prompts if key in revised and revised[key] != old_prompts[key]}
    if not changes:
        raise ValueError("指定镜头的视频词没有发生变化")
    lighting_anchor = str(lighting.get("scene_lighting_anchor_en") or "").strip()
    for key, value in changes.items():
        if not isinstance(value, str) or not value.strip() or re.search(r"\.png\b", value, re.IGNORECASE):
            raise ValueError(f"{key} 必须是非空视频词，禁止写入 .png 文件路径")
        if not re.search(r"(无|禁止|避免|不得).{0,12}(字幕|文字)|\b(no|without|avoid)\b.{0,20}\b(subtitles?|captions?|text)\b", value, re.IGNORECASE):
            raise ValueError(f"{key} 缺少防假字幕约束")
        if lighting_anchor and lighting_anchor.casefold() not in value.casefold():
            raise ValueError(f"{key} 未保留场次光场锚点")

    history = list(shot.get("patch_history") or [])
    count += 1
    version = f"v{count + 1}"
    history.append({"version": version, "reason": reason, "timestamp": datetime.now(timezone.utc).isoformat(),
                    "interaction_id": result.get("interaction_id"), "previous_prompts": old_prompts})
    patched = {**shot, **changes, "prompt_version": version, "patch_count": count, "patch_history": history}
    prod_dir = shots_path.parent
    csv_path = prod_dir / "production_sheet.csv"
    merged_path = prod_dir / "shots_production_merged.json"
    with _ledger_lock(shots_path):
        latest = _optional_json_object(shots_path) or {}
        latest_shots = latest.get("shots") or []
        position = next((index for index, row in enumerate(latest_shots) if row.get("shot_id") == shot_id), None)
        if position is None or latest_shots[position] != shot:
            raise RuntimeError(f"镜头 {shot_id} 在调用期间已发生变化")
        latest_shots[position] = patched
        lightings = {
            path.name.removeprefix("scene_").removesuffix("_lighting.json"): _optional_json_object(path) or {}
            for path in out_dir.glob("scene_*_lighting.json")
        }
        with tempfile.TemporaryDirectory(prefix="hist-publish-", dir=prod_dir) as publication:
            pending_json = Path(publication) / shots_path.name
            pending_csv = Path(publication) / csv_path.name
            export_production_csv(manifest, lightings, latest_shots, pending_csv)
            _write_json(pending_json, latest)
            previous_json = shots_path.read_bytes()
            os.replace(pending_json, shots_path)
            try:
                os.replace(pending_csv, csv_path)
            except OSError:
                pending_json.write_bytes(previous_json)
                os.replace(pending_json, shots_path)
                raise
            if merged_path.is_file():
                _write_json(merged_path, latest)
    return {"passed": True, "status": "PATCHED", "shot_id": shot_id, "prompt_version": version,
            "patch_count": count, "production_csv": str(csv_path), "file_uri_reused": reuse is not None}


def _cmd_hist_ingest_frame_prompts(args: argparse.Namespace) -> int:
    result = ingest_agy_frame_prompts(
        work_dir=args.out_dir,
        input_path=getattr(args, "input", None),
        strict=bool(getattr(args, "strict", False)),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_hist_patch(args: argparse.Namespace) -> int:
    result = run_shot_patch(
        out_dir=args.out_dir, shot_id=args.shot_id, reason=args.reason, qc_report=args.qc_report,
        first_frame_9x16=args.first_frame_9x16, last_frame_9x16=args.last_frame_9x16,
        first_frame=getattr(args, "first_frame", None), last_frame=getattr(args, "last_frame", None),
        profile=getattr(args, "profile", None),
        service_tier=args.service_tier, fps=args.fps, force_patch=args.force_patch,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 2


def _cmd_video_eye(args: argparse.Namespace) -> int:
    if args.action == "budget":
        if args.day:
            date.fromisoformat(args.day)
        res = summarize_official_gemini_ledger(ledger_path=args.ledger, day=args.day, episode=args.episode)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    eye = VideoEyeClient(usage_log_path=args.usage_log)
    try:
        if args.action == "upload":
            res = eye.upload_episode(
                args.video,
                ledger_path=args.ledger,
                force_reupload=bool(args.force_reupload),
            )
        elif args.action == "delete":
            res = eye.delete_episode(args.file_name, ledger_path=args.ledger)
        elif args.action == "cleanup":
            res = eye.cleanup_temp_files(
                prefix=args.prefix,
                max_age_hours=float(args.max_age_hours),
                dry_run=bool(args.dry_run),
            )
        elif args.action == "usage":
            res = summarize_usage_log(args.usage_log)
        else:
            raise ValueError(f"未知动作：{args.action}")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    finally:
        eye.close()


def register_subcommands(subparsers: argparse._SubParsersAction) -> None:
    """Register historical_9x16 & video_eye CLI commands into ext_bridge.py."""
    p_cut = subparsers.add_parser(
        "hist-cut",
        help="[historical_9x16|historical_16x9] 切点导入/PySceneDetect + OpenCV运动频闪分析 + 完整16:9 PNG首尾帧提取",
    )
    p_cut.add_argument("--episode-id", required=True, help="分集标识，如 babai_ep01_p1")
    p_cut.add_argument("--video", required=True, help="CFR 原片视频路径（只读不改原文件）")
    p_cut.add_argument("--out-dir", required=True, help="输出工作目录")
    p_cut.add_argument("--profile", default=PROFILE_HISTORICAL_9X16, choices=VALID_HISTORICAL_PROFILES, help="历史复刻流派（默认 historical_9x16；横屏同画幅选 historical_16x9）")
    p_cut.add_argument("--target-aspect", choices=["9:16", "16:9"], default=None, help="可选目标画幅比例（与 --profile 联动校验）")
    p_cut.add_argument("--cuts", help="确定性切点文件路径（支持 物理切点清单.json / cuts.csv / .edl）；留空则走 PySceneDetect")
    p_cut.add_argument("--asr", help="ASR 转写 JSON（用于自动标记对白镜头，触发护栏 1 留音频）")
    p_cut.add_argument("--portraits-dir", help="历史人物参考肖像目录")
    p_cut.add_argument("--window-start", type=float, help="可选测试窗口起始秒数")
    p_cut.add_argument("--window-end", type=float, help="可选测试窗口结束秒数")
    p_cut.add_argument("--slice-clip", action="store_true", help="按 window-start/end 切出本地 0-based CFR 测试切片（不改原文件）")
    p_cut.add_argument("--rebase-zero", action="store_true", help="将窗口内切点时间归零")
    p_cut.add_argument("--max-shot-sec", type=float, default=OMNI_MAX_SEC, help="超长镜自动拆段上限秒数（默认 10.0s 对齐 omni-1.2-flash）")
    p_cut.add_argument("--export-clips", action="store_true", help="同时切出原片单镜 .mp4 供后续 AB 分屏质检")
    p_cut.set_defaults(func=_cmd_hist_cut)

    p_run = subparsers.add_parser(
        "hist-run",
        help="[historical_9x16|historical_16x9] 单次上传复用 file_uri，跑通纯 Gemini 4 V2 星形缓存与双流派生产总表",
    )
    p_run.add_argument("--out-dir", required=True, help="已跑过 hist-cut 的工作目录")
    p_run.add_argument("--profile", choices=VALID_HISTORICAL_PROFILES, default=None, help="可选覆盖/校验流派（默认自动继承 shots_manifest.json）")
    p_run.add_argument("--l1-l2-model", default=DEFAULT_L1_L2_MODEL, help="L1/L2 模型（最终定型默认 gemini-4-neon）")
    p_run.add_argument("--ab-l1-l2", action="store_true", help="同时用 gemini-4-hydrogen 与 gemini-4-neon 各跑一版 L1/L2 做并排对照")
    p_run.add_argument("--l3-model", default=DEFAULT_L3_MODEL, help="L3 模型（最终定型默认 gemini-4-neon 吃满 95%% 隐式缓存）")
    p_run.add_argument("--l3-source-model", help="开启 --ab-l1-l2 时指定以哪版 L1/L2 结果驱动 L3（默认优先 gemini-4-neon）")
    p_run.add_argument("--l1-resolution", default="high", choices=["high", "medium"], help="L1 总根视频分辨率（默认 high 280 tok/帧，可选 medium 70 tok/帧）")
    p_run.add_argument("--l1-fps", type=float, default=L1_EPISODE_ROOT_FPS, help="L1 全片总根采样帧率（默认 2.5 FPS）")
    p_run.add_argument("--thinking-level", default=DEFAULT_THINKING_BY_STAGE["L1"], choices=["high", "medium"], help="L1/L2 思考档位（默认 high，严禁 low）")
    p_run.add_argument("--l3-thinking-level", default=None, choices=["high", "medium"], help="L3 思考档位（默认自动对齐 --thinking-level 保星形缓存四一致）")
    p_run.add_argument("--l1-only", action="store_true", help="仅跑 L1 总根并本地渲染 4 份可读文档后暂停，供审改脚本再 --resume")
    p_run.add_argument("--apply-cut-anomalies", action="store_true", help="若 L1 检出漏切异常（P0_MISSING_CUT），自动物理补切并更新帧与清单")
    p_run.add_argument("--max-scenes", type=int, default=None, help="仅执行前 N 场（如 --max-scenes 2 用于 Flex 缓存最小验证）")
    p_run.add_argument(
        "--frame-prompts",
        choices=["all_vision", "hybrid", "skip"],
        default=DEFAULT_FRAME_PROMPTS_MODE,
        help="静态首尾帧词模式（默认 all_vision：9:16 与 16:9 均全量看 1080p 原帧写词；可选显式 hybrid / skip）",
    )
    p_run.add_argument(
        "--frame-prompts-channel",
        choices=["agy", "codex_sol_bridge", "api_vision"],
        default=DEFAULT_FRAME_PROMPTS_CHANNEL,
        help="静态帧词视觉通道（默认 agy：导出任务包由 AGY Gemini 4 Neon 子代理直看原帧写词后回填；显式备选 codex_sol_bridge / api_vision）",
    )
    p_run.add_argument("--no-cache-circuit-breaker", action="store_true", help="关闭第 1 场串行预热缓存熔断阀（默认开启防爆账）")
    p_run.add_argument("--resume-l1-id", default=None, help="按云端已有 interaction_id（如 v1_...）零费用续拉 L1 结果，严禁重发双扣费")
    p_run.add_argument("--timeout-sec", type=float, default=FLEX_MIN_TIMEOUT_SEC, help="Flex/后台轮询超时秒数（默认 900s，大视频 Flex 可调至 1800s）")
    p_run.add_argument("--no-background", action="store_true", help="关闭 background=True 改为同步长连接（排查 Flex 后台排队时用）")
    p_run.add_argument("--legacy-split-l3", action="store_true", help="兼容旧版非星形缓存拆跑 L2/L3 模式")
    p_run.add_argument("--skip-l3", action="store_true", help="仅跑 L1/L2，跳过 L3")
    p_run.add_argument("--force-reupload", action="store_true", help="忽略本地 44h 台账强制重传视频")
    p_run.add_argument("--delete-after", action="store_true", help="跑完后立即调用 delete_episode 清理云端文件")
    p_run.add_argument("--service-tier", choices=("flex", "standard"), default="flex")
    p_run.add_argument("--allow-standard-fallback", action="store_true")
    p_run.add_argument("--scene-workers", type=int, choices=range(1, 7), default=3)
    p_run.add_argument("--star-workers", type=int, choices=range(1, 7), default=3)
    p_run.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    p_run.set_defaults(func=_cmd_hist_run)

    p_ingest_fp = subparsers.add_parser(
        "hist-ingest-frame-prompts",
        help="[historical_9x16|historical_16x9] 校验并回填 AGY 子代理看原帧撰写的静态首尾帧提示词至 shots_l3.json 与 production_sheet.csv",
    )
    p_ingest_fp.add_argument("--out-dir", required=True, help="已跑过 hist-run 的工作目录")
    p_ingest_fp.add_argument("--input", default=None, help="可选自定义结果 JSON 文件或目录（默认读取 l3_production/agy_frame_prompt_packs/results/）")
    p_ingest_fp.add_argument("--strict", action="store_true", help="若仍有未回填镜头则返回非零退出码（硬门禁）")
    p_ingest_fp.set_defaults(func=_cmd_hist_ingest_frame_prompts)

    p_patch = subparsers.add_parser("hist-patch", help="[historical_9x16|historical_16x9] 对照视频与质检报告微创补写单镜")
    p_patch.add_argument("--out-dir", required=True)
    p_patch.add_argument("--shot-id", required=True)
    p_patch.add_argument("--reason", required=True)
    p_patch.add_argument("--profile", choices=VALID_HISTORICAL_PROFILES, default=None)
    p_patch.add_argument("--qc-report")
    p_patch.add_argument("--first-frame", help="定稿重绘首帧（兼容 9:16 与 16:9）")
    p_patch.add_argument("--last-frame", help="定稿重绘尾帧（兼容 9:16 与 16:9）")
    p_patch.add_argument("--first-frame-9x16")
    p_patch.add_argument("--last-frame-9x16")
    p_patch.add_argument("--service-tier", choices=("flex", "standard"), default="standard")
    p_patch.add_argument("--fps", type=float, default=4.5)
    p_patch.add_argument("--force-patch", action="store_true")
    p_patch.set_defaults(func=_cmd_hist_patch)

    p_ve = subparsers.add_parser(
        "video-eye",
        help="[historical_9x16] 官方 Gemini 4 Files API 独立运维（upload / delete / cleanup / usage / budget）",
    )
    p_ve.add_argument("action", choices=["upload", "delete", "cleanup", "usage", "budget"])
    p_ve.add_argument("--video", help="upload 时的视频路径")
    p_ve.add_argument("--file-name", help="delete 时的云端 file_name（如 files/xxx）")
    p_ve.add_argument("--ledger", help="可选台账路径（budget 使用全局用量账本）")
    p_ve.add_argument("--day", help="budget 用量筛选日期（YYYY-MM-DD，北京时间）")
    p_ve.add_argument("--episode", help="budget 用量筛选分集标识")
    p_ve.add_argument("--usage-log", help="video_eye_usage.jsonl 路径")
    p_ve.add_argument("--force-reupload", action="store_true")
    p_ve.add_argument("--prefix", default="qc_tmp_")
    p_ve.add_argument("--max-age-hours", type=float, default=2.0)
    p_ve.add_argument("--dry-run", action="store_true")
    p_ve.set_defaults(func=_cmd_video_eye)
