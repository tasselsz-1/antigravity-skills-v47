#!/usr/bin/env python3
"""V2 helpers for `historical_9x16` / `historical_16x9`: hidden-cut detection, L1 4-doc renderer, and AGY subagent static frame-prompt generator.

Keeps `historical_9x16.py` modular while providing:
1. Free local OpenCV hidden internal hard-cut detection (`detect_suspect_internal_cuts`)
   with persistence check to reject single-frame explosion flashes, plus `apply_cut_anomalies`.
2. Deterministic local Python rendering of L1's 4 human-readable deliverables from the single
   compact `episode_bible.json` (zero LLM output token waste).
3. Decoupled static first/last-frame prompt generation (both `historical_9x16` & `historical_16x9`):
   - Default (`mode="all_vision"`, `channel="agy"`): ALL shots must be inspected on local 1080p
     lossless source PNG frames by AGY `Gemini 4 Neon` subagents (grouped by scene, <= 6 images/batch)
     with full L1/L2/L3 context (including `narrative_intent_zh` & `video_prompt_en`), then ingested
     via `hist-ingest-frame-prompts` (official Gemini API stays strictly dynamic-video-only).
   - Optional explicit fallbacks: `mode="hybrid"` (Strategy A / 16:9 deterministic Python assembly)
     and `channel="codex_sol_bridge" | "api_vision"`.
"""

from __future__ import annotations

import csv
import json
import math
import re
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from ext_collab.adapters.codex_sol_adapter import _node_runner
from ext_collab.historical_profiles import (
    PROFILE_HISTORICAL_16X9,
    PROFILE_HISTORICAL_9X16,
    resolve_historical_profile,
)

DEFAULT_FRAME_PROMPTS_MODE = "all_vision"
DEFAULT_FRAME_PROMPTS_CHANNEL = "agy"
AGY_FRAME_BATCH_MAX_IMAGES = 6
DEFAULT_CODEX_SOL_MODEL = "gpt-6.2-sol"
DEFAULT_CODEX_REASONING = "high"
DEFAULT_API_VISION_MODEL = "gpt-6.3-astra"
_LOCAL_IMAGE_FILE_RE = re.compile(r"\b[\w\-]+\.(?:png|jpe?g|webp)\b", re.IGNORECASE)

STATIC_FRAME_PROMPT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "shot_id",
        "recomposition_layout_zh",
        "first_frame_delta_en",
        "last_frame_delta_en",
    ],
    "properties": {
        "shot_id": {"type": "string", "minLength": 1},
        "recomposition_layout_zh": {"type": "string", "minLength": 1},
        "first_frame_delta_en": {"type": "string", "minLength": 1},
        "last_frame_delta_en": {"type": "string", "minLength": 1},
    },
}


def _log(msg: str) -> None:
    sys.stderr.write(f"[historical_9x16_v2] {msg}\n")


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _hsv_hist(bgr_small: Any) -> Any:
    import cv2

    hsv = cv2.cvtColor(bgr_small, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [24, 16], [0, 180, 0, 256])
    cv2.normalize(hist, hist, alpha=0.0, beta=1.0, norm_type=cv2.NORM_MINMAX)
    return hist


def detect_suspect_internal_cuts(
    video_path: str | Path,
    start_sec: float,
    end_sec: float,
    *,
    sample_fps: float = 12.0,
    hist_threshold: float = 0.36,
    diff_threshold: float = 20.0,
    min_persist_sec: float = 0.35,
    edge_guard_sec: float = 0.30,
) -> list[dict[str, Any]]:
    """Detect missed internal hard cuts inside a single shot via HSV histogram + frame diff + persistence.

    Single-frame explosions/flashes revert to the original scene within `min_persist_sec` and are
    automatically rejected by comparing pre-cut vs post-persistence histograms.
    """
    duration = float(end_sec) - float(start_sec)
    if duration < max(0.95, 2.0 * edge_guard_sec + min_persist_sec):
        return []

    import cv2
    import numpy as np

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"OpenCV 无法打开视频：{video_path}")
    try:
        src_fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        s_frame = max(0, int(round(start_sec * src_fps)))
        e_frame = min(max(s_frame + 1, total_frames - 1), int(round(end_sec * src_fps)))
        stride = max(1, int(round(src_fps / max(2.0, sample_fps))))

        cap.set(cv2.CAP_PROP_POS_FRAMES, s_frame)
        times: list[float] = []
        grays: list[Any] = []
        hists: list[Any] = []
        f_idx = s_frame
        while f_idx <= e_frame:
            ok, frame = cap.read()
            if not ok:
                break
            if (f_idx - s_frame) % stride == 0:
                small = cv2.resize(frame, (240, 135), interpolation=cv2.INTER_AREA)
                times.append(f_idx / src_fps)
                grays.append(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY))
                hists.append(_hsv_hist(small))
            f_idx += 1

        if len(times) < 4:
            return []

        raw_candidates: list[dict[str, Any]] = []
        step_sec = (stride / src_fps) if src_fps > 0 else (1.0 / sample_fps)
        persist_steps = max(1, int(round(min_persist_sec / max(0.02, step_sec))))
        pre_steps = max(1, int(round(0.16 / max(0.02, step_sec))))

        for i in range(1, len(times)):
            abs_t = times[i]
            rel_t = abs_t - start_sec
            if rel_t < edge_guard_sec or (end_sec - abs_t) < edge_guard_sec:
                continue
            hist_dist = float(cv2.compareHist(hists[i - 1], hists[i], cv2.HISTCMP_BHATTACHARYYA))
            frame_diff = float(np.mean(cv2.absdiff(grays[i - 1], grays[i])))
            if hist_dist < hist_threshold or frame_diff < diff_threshold:
                continue
            pre_idx = max(0, i - pre_steps)
            post_idx = min(len(times) - 1, i + persist_steps)
            if times[post_idx] - abs_t < min_persist_sec * 0.7:
                continue
            persist_hist = float(cv2.compareHist(hists[pre_idx], hists[post_idx], cv2.HISTCMP_BHATTACHARYYA))
            persist_diff = float(np.mean(cv2.absdiff(grays[pre_idx], grays[post_idx])))
            # Reject single-frame flash / muzzle flare that reverts to same scene
            if persist_hist < hist_threshold * 0.75 and persist_diff < diff_threshold * 0.85:
                continue
            raw_candidates.append({
                "rel_sec": round(rel_t, 3),
                "abs_sec": round(abs_t, 3),
                "hist_dist": round(hist_dist, 4),
                "frame_diff": round(frame_diff, 3),
                "persist_hist_dist": round(persist_hist, 4),
                "persist_frame_diff": round(persist_diff, 3),
            })

        # Non-maximum suppression within min_persist_sec window
        merged: list[dict[str, Any]] = []
        for cand in raw_candidates:
            if merged and (cand["abs_sec"] - merged[-1]["abs_sec"]) < min_persist_sec:
                if cand["hist_dist"] > merged[-1]["hist_dist"]:
                    merged[-1] = cand
            else:
                merged.append(cand)
        return merged
    finally:
        cap.release()


def apply_cut_anomalies(
    manifest: dict[str, Any],
    cut_anomalies: list[dict[str, Any]],
    *,
    out_dir: str | Path,
    min_subshot_sec: float = 0.35,
    reextract_frames: bool = True,
) -> dict[str, Any]:
    """Split shots flagged with confirmed `P0_MISSING_CUT` anomalies and refresh manifest & frames."""
    from ext_collab.historical_9x16 import (
        OMNI_MAX_SEC,
        OMNI_MIN_SEC,
        VEO_DISCRETE_DURS,
        VEO_MAX_SEC,
        _shot_flow_locks,
        analyze_shot_motion_and_flicker,
        extract_lossless_16x9_frames,
    )

    by_shot: dict[str, list[float]] = {}
    for item in cut_anomalies or []:
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity") or "P0_MISSING_CUT").strip().upper()
        if severity not in {"P0_MISSING_CUT", "CONFIRMED", "SPLIT"}:
            continue
        sid = str(item.get("shot_id") or "").strip()
        if not sid:
            continue
        raw_points = item.get("suspect_cut_secs")
        if isinstance(raw_points, list):
            pts = raw_points
        elif item.get("suspect_cut_sec") is not None:
            pts = [item["suspect_cut_sec"]]
        else:
            continue
        for pt in pts:
            try:
                val = float(pt)
            except (TypeError, ValueError):
                continue
            if math.isfinite(val):
                by_shot.setdefault(sid, []).append(val)

    if not by_shot:
        return manifest

    odir = Path(out_dir).resolve()
    _write_json(odir / "shots_manifest_pre_anomaly.json", manifest)

    vpath = Path(manifest["video_path"]).resolve()
    fps = float((manifest.get("video_meta") or {}).get("fps") or 25.0)
    new_shots: list[dict[str, Any]] = []
    newly_created: list[dict[str, Any]] = []

    for shot in manifest.get("shots", []):
        sid = shot["shot_id"]
        raw_cuts = by_shot.get(sid)
        if not raw_cuts:
            new_shots.append(shot)
            continue
        s0 = float(shot["start_sec"])
        e0 = float(shot["end_sec"])
        src_s0 = float(shot.get("source_start_sec", s0))
        # Interpret cut point: if within (s0, e0) treat as absolute, else relative to s0
        abs_cuts: list[float] = []
        for pt in raw_cuts:
            if s0 + min_subshot_sec <= pt <= e0 - min_subshot_sec:
                abs_cuts.append(pt)
            elif min_subshot_sec <= pt <= (e0 - s0) - min_subshot_sec:
                abs_cuts.append(s0 + pt)
        abs_cuts = sorted(set(round(x, 4) for x in abs_cuts))
        filtered_cuts: list[float] = []
        prev = s0
        for c in abs_cuts:
            if c - prev >= min_subshot_sec and e0 - c >= min_subshot_sec:
                filtered_cuts.append(c)
                prev = c
        if not filtered_cuts:
            new_shots.append(shot)
            continue

        bounds = [s0, *filtered_cuts, e0]
        for idx in range(len(bounds) - 1):
            sub_s = round(bounds[idx], 4)
            sub_e = round(bounds[idx + 1], 4)
            sub_dur = round(sub_e - sub_s, 4)
            sub_src_s = round(src_s0 + (sub_s - s0), 4)
            sub_src_e = round(src_s0 + (sub_e - s0), 4)
            sub_id = f"{sid}_c{idx + 1}"
            omni_dur = max(int(OMNI_MIN_SEC), min(int(OMNI_MAX_SEC), int(math.ceil(sub_dur))))
            veo_dur = next((d for d in VEO_DISCRETE_DURS if sub_dur <= d + 0.05), VEO_DISCRETE_DURS[-1])
            sub_shot = {
                **shot,
                "shot_id": sub_id,
                "parent_shot_id": shot.get("parent_shot_id", sid),
                "start_sec": sub_s,
                "end_sec": sub_e,
                "duration_sec": sub_dur,
                "source_start_sec": sub_src_s,
                "source_end_sec": sub_src_e,
                "chain_from_prev": False,
                "prev_chained_shot_id": None,
                "split_from_cut_anomaly": sid,
                "suspect_internal_cuts": [],
                "engine_duration_alignment": {
                    "omni_1_2_flash_sec": omni_dur,
                    "veo_lite_sec": veo_dur,
                    "veo_lite_trim_handle_sec": round(max(0.0, veo_dur - sub_dur), 3),
                    "veo_lite_needs_split": sub_dur > VEO_MAX_SEC + 0.05,
                },
            }
            sub_shot.update(_shot_flow_locks(sub_shot))
            new_shots.append(sub_shot)
            newly_created.append(sub_shot)

    if newly_created and reextract_frames and vpath.is_file():
        extract_lossless_16x9_frames(vpath, newly_created, odir / "source_frames_16x9", fps=fps)
        for s in newly_created:
            s["motion_analysis"] = analyze_shot_motion_and_flicker(vpath, s["start_sec"], s["end_sec"])
            s["recommended_l3_fps"] = s["motion_analysis"]["recommended_l3_fps"]

    updated = {
        **manifest,
        "shot_count": len(new_shots),
        "high_motion_or_flicker_shots": [
            s["shot_id"] for s in new_shots
            if (s.get("motion_analysis") or {}).get("motion_tier", "standard") != "standard"
        ],
        "dialogue_shots": [s["shot_id"] for s in new_shots if s.get("has_dialogue")],
        "suspect_internal_cut_shots": [
            s["shot_id"] for s in new_shots if s.get("suspect_internal_cuts")
        ],
        "applied_cut_anomalies": cut_anomalies,
        "shots": new_shots,
    }
    _write_json(odir / "shots_manifest.json", updated)
    _log(f"已按 L1 漏切异常拆分补切：原 {manifest.get('shot_count')} 镜 -> 现 {len(new_shots)} 镜")
    return updated


def validate_no_multi_subshot_i2v(
    manifest_shots: list[dict[str, Any]],
    productions: list[dict[str, Any]] | None = None,
) -> None:
    """Hard-block feeding unsplit multi-subshot packs or hard-cut directives to single-frame i2v."""
    for shot in manifest_shots:
        packed = int(shot.get("packed_subshots") or 1)
        if packed > 1:
            raise ValueError(
                f"镜头 {shot.get('shot_id')} 包含 {packed} 个打包子镜，严禁喂给单首帧 i2v，请先物理拆分！"
            )
    for prod in productions or []:
        if not isinstance(prod, dict):
            continue
        vp = str(prod.get("video_prompt_en") or "")
        if re.search(r"\[\s*AT\s+\d+(?:\.\d+)?s\s*[—–-]+\s*INSTANT\s+HARD\s+CUT\b", vp, re.IGNORECASE):
            raise ValueError(
                f"镜头 {prod.get('shot_id')} 的 video_prompt_en 含非法镜内硬切指令（INSTANT HARD CUT），"
                "单镜 i2v 严禁打包多场硬切，请先拆分物理切点！"
            )


def render_l1_deliverables(
    episode_bible: dict[str, Any],
    manifest: dict[str, Any],
    out_dir: str | Path,
) -> dict[str, str]:
    """Deterministically render 4 human-readable .md/.csv docs from compact L1 `episode_bible.json`."""
    deliver_dir = Path(out_dir).resolve() / "l1_deliverables"
    deliver_dir.mkdir(parents=True, exist_ok=True)
    ep_id = str(episode_bible.get("episode_id") or manifest.get("episode_id") or "episode")
    profile_spec = resolve_historical_profile(manifest=manifest)
    shot_by_id = {s["shot_id"]: s for s in manifest.get("shots", [])}
    scripts_by_id = {
        str(item.get("shot_id")): item
        for item in (episode_bible.get("shot_scripts") or [])
        if isinstance(item, dict) and item.get("shot_id")
    }

    # 1) 01_剧情与连贯性总纲.md
    p1 = deliver_dir / "01_剧情与连贯性总纲.md"
    scenes = episode_bible.get("scenes") or []
    anomalies = episode_bible.get("cut_anomalies") or []
    lines1 = [
        f"# {ep_id} · 剧情与连贯性总纲（L1 自动渲染 · {profile_spec.aspect_flow_label} · `{profile_spec.profile_id}`）",
        "",
        f"- **复刻流派**：`{profile_spec.profile_id}`（{profile_spec.title_zh} · 目标画幅 `{profile_spec.target_aspect_ratio}` · 默认帧率 `{int(profile_spec.default_preview_fps)}fps`）",
        "",
        "## 1. 剧情与因果主线",
        str(episode_bible.get("plot_summary") or "（未填写）"),
        "",
        "## 2. 时代影调与全局英文底座",
        f"- **中文总述**：{episode_bible.get('era_summary_zh') or (episode_bible.get('era_and_film_look') or {}).get('historical_era') or ''}",
        f"- **`style_anchor_en`**：`{episode_bible.get('style_anchor_en') or ''}`",
        f"- **`negative_anchor_en`**：`{episode_bible.get('negative_anchor_en') or ''}`",
        "",
        "## 3. 分场因果链与前后承接",
        "| 场次 | 标题 | 时间窗 | 镜数 | 基准镜 | 因果作用 | 承接上场 | 引出下场 | 节奏与潜台词 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for sc in scenes:
        if not isinstance(sc, dict):
            continue
        sids = sc.get("shot_ids") or []
        lines1.append(
            f"| {sc.get('scene_id', '')} | {sc.get('title', '')} | "
            f"{sc.get('start_sec', '')}–{sc.get('end_sec', '')}s | {len(sids)} | "
            f"{sc.get('anchor_shot_id') or sc.get('anchor_shot_suggestion') or ''} | "
            f"{sc.get('causal_purpose_zh', '')} | {sc.get('transition_from_prev_zh', '')} | "
            f"{sc.get('transition_to_next_zh', '')} | "
            f"{sc.get('pacing_and_subtext_zh') or sc.get('audio_and_emotion_arc') or ''} |"
        )
    lines1.extend(["", "## 4. 疑似漏切硬切异常（`cut_anomalies`）"])
    if anomalies:
        for item in anomalies:
            lines1.append(
                f"- **[{item.get('severity', 'P1_VERIFY')}] `{item.get('shot_id')}`** "
                f"@ `{item.get('suspect_cut_sec')}s`：{item.get('reason_zh', '')}"
            )
    else:
        lines1.append("- 无检出漏切硬切异常。")
    p1.write_text("\n".join(lines1) + "\n", encoding="utf-8")

    # 2) 02_导演脚本与分镜表.md & .csv
    p2_md = deliver_dir / "02_导演脚本与分镜表.md"
    p2_csv = deliver_dir / "02_导演脚本与分镜表.csv"
    lines2 = [
        f"# {ep_id} · 导演脚本与逐镜分镜表（L1 自动渲染）",
        "",
        "| 镜号 | 场次 | 起止时间 | 时长 | 核心事件（beat） | 运镜与节奏 | 潜台词与声画 | 必保元素 | 上镜承接 | 下镜交接 | 锁尾帧 | 0s瞬时起峰 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    csv_fields = [
        "shot_id", "scene_id", "start_sec", "end_sec", "duration_sec",
        "beat_zh", "camera_and_pace_zh", "subtext_and_audio_zh",
        "must_keep", "handoff_in_zh", "handoff_out_zh", "lock_end_frame", "instant_peak_at_0s",
    ]
    scene_of_shot: dict[str, str] = {}
    for sc in scenes:
        if isinstance(sc, dict):
            for sid in sc.get("shot_ids") or []:
                scene_of_shot[str(sid)] = str(sc.get("scene_id") or "")

    with p2_csv.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=csv_fields)
        writer.writeheader()
        for shot in manifest.get("shots", []):
            sid = shot["shot_id"]
            sc_id = scene_of_shot.get(sid, "")
            scr = scripts_by_id.get(sid, {})
            handoff = scr.get("handoff") if isinstance(scr.get("handoff"), dict) else {}
            must_keep = " | ".join(str(x) for x in (scr.get("must_keep") or []))
            lock_end = bool(handoff.get("lock_end_frame") or shot.get("lock_end_frame"))
            instant_peak = bool(shot.get("instant_peak_at_0s") or float(shot.get("duration_sec") or 0.0) < 2.0)
            row = {
                "shot_id": sid,
                "scene_id": scr.get("scene_id") or sc_id,
                "start_sec": shot.get("start_sec", ""),
                "end_sec": shot.get("end_sec", ""),
                "duration_sec": shot.get("duration_sec", ""),
                "beat_zh": scr.get("beat_zh", ""),
                "camera_and_pace_zh": scr.get("camera_and_pace_zh", ""),
                "subtext_and_audio_zh": scr.get("subtext_and_audio_zh", ""),
                "must_keep": must_keep,
                "handoff_in_zh": handoff.get("in_zh", ""),
                "handoff_out_zh": handoff.get("out_zh", ""),
                "lock_end_frame": lock_end,
                "instant_peak_at_0s": instant_peak,
            }
            writer.writerow(row)
            lines2.append(
                f"| {row['shot_id']} | {row['scene_id']} | {row['start_sec']}–{row['end_sec']}s | "
                f"{row['duration_sec']}s | {row['beat_zh']} | {row['camera_and_pace_zh']} | "
                f"{row['subtext_and_audio_zh']} | {must_keep} | {row['handoff_in_zh']} | "
                f"{row['handoff_out_zh']} | {'是' if lock_end else '否'} | {'是' if instant_peak else '否'} |"
            )
    p2_md.write_text("\n".join(lines2) + "\n", encoding="utf-8")

    # 3) 03_台词与旁白防撞表.md
    p3 = deliver_dir / "03_台词与旁白防撞表.md"
    voice_plan = {
        str(v.get("shot_id")): v
        for v in (episode_bible.get("voice_narration_plan") or [])
        if isinstance(v, dict) and v.get("shot_id")
    }
    lines3 = [
        f"# {ep_id} · 台词与旁白防撞表（L1 自动渲染）",
        "",
        "| 镜号 | 起止时间 | ASR 检出对白 | 说话人 | 音轨策略 | 同人音色防撞警示 |",
        "|---|---|---|---|---|---|",
    ]
    for shot in manifest.get("shots", []):
        sid = shot["shot_id"]
        dlg = " / ".join(str(x) for x in (shot.get("dialogue_lines") or []))
        vp = voice_plan.get(sid)
        if not dlg and not vp:
            continue
        lines3.append(
            f"| {sid} | {shot.get('start_sec')}–{shot.get('end_sec')}s | {dlg} | "
            f"{(vp or {}).get('speaker', '')} | {(vp or {}).get('audio_mode', 'omni_native' if dlg else '')} | "
            f"{(vp or {}).get('clash_warning_zh', '')} |"
        )
    p3.write_text("\n".join(lines3) + "\n", encoding="utf-8")

    # 4) 04_角色与视觉设定.md
    p4 = deliver_dir / "04_角色与视觉设定.md"
    char_tokens = episode_bible.get("char_tokens") if isinstance(episode_bible.get("char_tokens"), dict) else {}
    lines4 = [
        f"# {ep_id} · 角色与视觉设定（L1 自动渲染）",
        "",
        "| 角色ID | 史实/角色名 | 匹配肖像资产 | 外貌特征 | 服装与道具 | 出场镜号 | 英文中性底座 (`char_tokens`) |",
        "|---|---|---|---|---|---|---|",
    ]
    for ch in episode_bible.get("characters") or []:
        if not isinstance(ch, dict):
            continue
        cid = str(ch.get("char_id") or "")
        appeared = ", ".join(str(x) for x in (ch.get("appeared_shot_ids") or []))
        lines4.append(
            f"| {cid} | {ch.get('name', '')} | {ch.get('matched_portrait_asset') or '无'} | "
            f"{ch.get('visual_identity_zh') or ch.get('visual_identity_in_source') or ''} | "
            f"{ch.get('costume_props_zh') or ch.get('costume_and_props') or ''} | "
            f"{appeared} | `{char_tokens.get(cid, '')}` |"
        )
    p4.write_text("\n".join(lines4) + "\n", encoding="utf-8")

    return {
        "plot_and_continuity_md": str(p1),
        "director_script_md": str(p2_md),
        "director_script_csv": str(p2_csv),
        "voice_and_narration_md": str(p3),
        "characters_and_visuals_md": str(p4),
    }


def run_codex_sol_structured_vision(
    *,
    prompt: str,
    images: list[str | Path],
    output_schema: dict[str, Any],
    work_root: str | Path | None = None,
    model: str = DEFAULT_CODEX_SOL_MODEL,
    reasoning_effort: str = DEFAULT_CODEX_REASONING,
    runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run desktop-subscription `codex_sol_bridge` with structured JSON schema on local images ($0.00 marginal cash)."""
    image_paths = [str(Path(p).resolve()) for p in images if p and Path(p).is_file()]
    if not image_paths:
        raise FileNotFoundError("codex_sol_bridge 视觉任务至少需要 1 张有效本地图片")
    add_dirs: list[str] = []
    if work_root and Path(work_root).is_dir():
        add_dirs.append(str(Path(work_root).resolve()))
    for img in image_paths:
        parent = str(Path(img).parent)
        if parent not in add_dirs:
            add_dirs.append(parent)

    with tempfile.TemporaryDirectory(prefix="codex-sol-schema-") as td:
        schema_file = Path(td) / "output_schema.json"
        schema_file.write_text(json.dumps(output_schema, ensure_ascii=False, indent=2), encoding="utf-8")
        payload = {
            "model": model,
            "reasoning_effort": reasoning_effort,
            "sandbox": "read-only",
            "images": image_paths,
            "add_dirs": add_dirs,
            "config_overrides": ['sandbox_permissions=["disk-full-read-access"]'],
            "output_schema_file": str(schema_file),
            "prompt": prompt,
        }
        exec_fn = runner or _node_runner
        result = exec_fn(payload)
        if not isinstance(result, dict):
            raise RuntimeError(f"codex_sol_bridge 未返回 JSON 对象：{type(result).__name__}")
        return result


def _assemble_strategy_a_frame_prompts(
    shot_meta: dict[str, Any],
    prod: dict[str, Any],
    episode_bible: dict[str, Any],
    scene_lighting: dict[str, Any],
    shot_script: dict[str, Any],
    *,
    profile: str = PROFILE_HISTORICAL_9X16,
) -> dict[str, str]:
    """Deterministic Python assembly for Strategy A (`A_vertical_expand`) or 16:9 same-aspect (`S_same_aspect_1to1`), $0.00 and 0 API calls."""
    spec = resolve_historical_profile(profile)
    char_tokens = episode_bible.get("char_tokens") if isinstance(episode_bible.get("char_tokens"), dict) else {}
    char_refs = prod.get("char_refs") if isinstance(prod.get("char_refs"), list) else []
    style_en = str(episode_bible.get("style_anchor_en") or "").strip().rstrip(" ,;")
    neg_en = str(episode_bible.get("negative_anchor_en") or "").strip().rstrip(" ,;")
    light_en = str(
        scene_lighting.get("scene_lighting_anchor_en")
        or (scene_lighting.get("lighting_bible") or {}).get("portrait_relighting_directive_en")
        or ""
    ).strip().rstrip(" ,;")
    framing_en = str(scene_lighting.get("framing_anchor_en") or "").strip().rstrip(" ,;")
    expand_en = str(scene_lighting.get("vertical_expansion_en") or "").strip().rstrip(" ,;")
    if not expand_en and isinstance(scene_lighting.get("vertical_expansion_bible"), dict):
        vb = scene_lighting["vertical_expansion_bible"]
        expand_en = "; ".join(
            x for x in (vb.get("upper_expansion_spec"), vb.get("lower_expansion_spec")) if x
        ).strip()
    locks = scene_lighting.get("consistency_locks_en") or []
    locks_en = ", ".join(str(x).strip() for x in locks if str(x).strip())
    must_keep = prod.get("must_keep_elements") or shot_script.get("must_keep") or []
    must_keep_en = ", ".join(str(x).strip() for x in must_keep if str(x).strip())
    chars_en = ", ".join(
        str(char_tokens[ref]).strip() for ref in dict.fromkeys(char_refs) if isinstance(ref, str) and char_tokens.get(ref)
    )

    relight_lock = (
        "Strip all flat studio portrait lighting from reference faces; relight faces, damp skin texture, "
        "dust and uniforms strictly to the scene key light, contrast ratio, rim highlight, color spill and black level"
    )
    target_ar = spec.target_aspect_ratio
    if spec.is_same_aspect:
        anchor_detail = framing_en or expand_en
        if shot_meta.get("chain_from_prev"):
            first_delta = (
                f"REUSE_PREV_FINAL_LAST_FRAME: Directly reuse the finalized {target_ar} last frame from the preceding chained segment "
                "for seamless zero-flicker continuity"
            )
        else:
            first_parts = [
                f"Widescreen {target_ar} same-aspect 1:1 faithful framing (zero crop, zero stretch, no letterbox bars, preserve original framing, camera angle, horizon and subject positions) matching the 16:9 source starting frame",
                f"preserve all essential subjects and edge props: {must_keep_en}" if must_keep_en else "",
                anchor_detail,
                locks_en,
                relight_lock,
            ]
            first_delta = ", ".join(p for p in first_parts if p)

        tail_mode = str(prod.get("tail_anchor_mode") or "chained_from_first").strip()
        if tail_mode == "independent_with_scene_anchor":
            last_delta = (
                f"Anchor lighting, film grain and {target_ar} 1:1 lens perspective to the finalized {target_ar} scene anchor frame while "
                "matching the 16:9 source ending frame framing, subject placement and atmosphere; "
                + (anchor_detail + "; " if anchor_detail else "")
                + relight_lock
            )
        else:
            last_delta = (
                f"Anchor strictly to the finalized {target_ar} starting frame's lighting, wardrobe, identity and widescreen framing; "
                "match the 16:9 source ending frame only for subject displacement, posture/expression progression, camera shift and smoke/fire evolution"
            )
    else:
        if shot_meta.get("chain_from_prev"):
            first_delta = (
                "REUSE_PREV_FINAL_LAST_FRAME: Directly reuse the finalized 9:16 last frame from the preceding chained segment "
                "for seamless zero-flicker continuity"
            )
        else:
            first_parts = [
                "Vertical 9:16 zero-crop full-width framing (Strategy A vertical expansion) matching the 16:9 source starting frame",
                f"preserve all essential subjects and props: {must_keep_en}" if must_keep_en else "",
                expand_en,
                locks_en,
                relight_lock,
            ]
            first_delta = ", ".join(p for p in first_parts if p)

        tail_mode = str(prod.get("tail_anchor_mode") or "chained_from_first").strip()
        if tail_mode == "independent_with_scene_anchor":
            last_delta = (
                "Anchor lighting, film grain and vertical expansion to the finalized 9:16 scene anchor frame while "
                "matching the 16:9 source ending frame framing, subject placement and atmosphere; "
                + (expand_en + "; " if expand_en else "")
                + relight_lock
            )
        else:
            last_delta = (
                "Anchor strictly to the finalized 9:16 starting frame's lighting, wardrobe, identity and vertical expansion; "
                "match the 16:9 source ending frame only for subject displacement, posture/expression progression, camera shift and smoke/fire evolution"
            )

    def _join_full(delta: str) -> str:
        if delta.startswith("REUSE_PREV_FINAL_LAST_FRAME:"):
            return delta
        chunks = [style_en, light_en, chars_en, delta, neg_en]
        out: list[str] = []
        seen: set[str] = set()
        for c in chunks:
            if not c:
                continue
            key = " ".join(c.casefold().split())
            if key in seen:
                continue
            seen.add(key)
            out.append(c)
        return ", ".join(out)

    if spec.is_same_aspect:
        layout_detail = framing_en or expand_en
        layout_zh = (
            f"同画幅16:9 1:1忠实构图重制（{layout_detail[:60]}）" if layout_detail else "同画幅16:9 1:1忠实构图重制"
        )
        source_tag = "deterministic_python_same_aspect_16x9"
    else:
        layout_zh = (
            f"策略A零裁切全宽上下扩画（{expand_en[:60]}）" if expand_en else "策略A零裁切全宽上下扩画"
        )
        source_tag = "deterministic_python_strategy_a"
    return {
        "recomposition_layout_zh": layout_zh,
        "first_frame_delta_en": first_delta,
        "last_frame_delta_en": last_delta,
        "first_frame_prompt_en": _join_full(first_delta),
        "last_frame_prompt_en": _join_full(last_delta),
        "aspect_ratio": spec.target_aspect_ratio,
        "remake_profile": spec.profile_id,
        "_frame_prompt_source": source_tag,
    }


def _extract_narrative_intent_zh(prod: dict[str, Any], scr: dict[str, Any]) -> str:
    for candidate in (
        prod.get("narrative_intent_zh"),
        prod.get("narrative_intent"),
        prod.get("narrative_meaning_zh"),
        scr.get("narrative_intent_zh"),
        scr.get("beat_zh"),
    ):
        text = str(candidate or "").strip()
        if text:
            return text
    return ""


def _collect_shot_images(meta: dict[str, Any]) -> list[Path]:
    images: list[Path] = []
    for key in ("start_frame_png", "end_frame_png"):
        raw = meta.get(key)
        if raw and Path(raw).is_file():
            images.append(Path(raw).resolve())
    return images


def _build_static_frame_context(
    prod: dict[str, Any],
    meta: dict[str, Any],
    episode_bible: dict[str, Any],
    sc_light: dict[str, Any],
    scr: dict[str, Any],
    profile_spec: Any,
    images: list[Path],
) -> dict[str, Any]:
    sid = str(prod.get("shot_id") or "")
    sc_id = str(prod.get("_scene_id") or prod.get("scene_id") or scr.get("scene_id") or "").strip()
    char_tokens = episode_bible.get("char_tokens") or {}
    char_refs = prod.get("char_refs") or prod.get("characters") or []
    shot_char_tokens = {r: char_tokens[r] for r in char_refs if isinstance(r, str) and r in char_tokens}
    start_png = str(Path(meta["start_frame_png"]).resolve()) if meta.get("start_frame_png") else ""
    end_png = str(Path(meta["end_frame_png"]).resolve()) if meta.get("end_frame_png") else ""
    attached_order: list[str] = []
    if meta.get("start_frame_png") and Path(meta["start_frame_png"]).is_file():
        attached_order.append("16:9 原片首帧 PNG")
    if meta.get("end_frame_png") and Path(meta["end_frame_png"]).is_file():
        attached_order.append("16:9 原片尾帧 PNG")
    return {
        "shot_id": sid,
        "scene_id": sc_id,
        "profile": profile_spec.profile_id,
        "target_aspect_ratio": profile_spec.target_aspect_ratio,
        "chain_from_prev": bool(meta.get("chain_from_prev")),
        "recomposition_strategy": prod.get("recomposition_strategy", profile_spec.default_recomposition_strategy),
        "tail_anchor_mode": prod.get("tail_anchor_mode", "chained_from_first"),
        "must_keep_elements": prod.get("must_keep_elements") or scr.get("must_keep") or [],
        "director_beat_zh": str(scr.get("beat_zh") or "").strip(),
        "narrative_intent_zh": _extract_narrative_intent_zh(prod, scr),
        "video_prompt_en": str(prod.get("video_prompt_en") or "").strip(),
        "handoff": scr.get("handoff") or {},
        "style_anchor_en": str(episode_bible.get("style_anchor_en") or "").strip(),
        "negative_anchor_en": str(episode_bible.get("negative_anchor_en") or "").strip(),
        "scene_lighting_anchor_en": str(sc_light.get("scene_lighting_anchor_en") or "").strip(),
        "framing_anchor_en": str(sc_light.get("framing_anchor_en") or prod.get("framing_anchor_en") or "").strip(),
        "vertical_expansion_en": str(sc_light.get("vertical_expansion_en") or "").strip(),
        "consistency_locks_en": sc_light.get("consistency_locks_en") or [],
        "char_tokens": shot_char_tokens,
        "start_frame_png": start_png,
        "end_frame_png": end_png,
        "attached_images_order": attached_order,
    }


def _validate_static_frame_result(
    item: dict[str, Any],
    *,
    expected_shot_id: str | None = None,
    shot_meta: dict[str, Any] | None = None,
) -> dict[str, str]:
    if not isinstance(item, dict):
        raise ValueError(f"静态帧提示词结果必须为 JSON 对象，实际得到：{type(item).__name__}")
    sid = str(item.get("shot_id") or expected_shot_id or "").strip()
    if not sid:
        raise ValueError("静态帧提示词结果缺少 shot_id")
    if expected_shot_id and sid != expected_shot_id:
        raise ValueError(f"静态帧提示词 shot_id 不匹配：期望 {expected_shot_id!r}，实际 {sid!r}")
    layout_zh = str(item.get("recomposition_layout_zh") or "").strip()
    first_delta = str(item.get("first_frame_delta_en") or "").strip()
    last_delta = str(item.get("last_frame_delta_en") or "").strip()
    missing = [
        name
        for name, val in (
            ("recomposition_layout_zh", layout_zh),
            ("first_frame_delta_en", first_delta),
            ("last_frame_delta_en", last_delta),
        )
        if not val
    ]
    if missing:
        raise ValueError(f"镜头 {sid} 静态帧提示词缺少必填非空字段：{', '.join(missing)}")
    if shot_meta and shot_meta.get("chain_from_prev") and not first_delta.startswith("REUSE_PREV_FINAL_LAST_FRAME:"):
        raise ValueError(
            f"镜头 {sid} 为 chain_from_prev=true，first_frame_delta_en 必须以 'REUSE_PREV_FINAL_LAST_FRAME:' 开头"
        )
    for field_name, val in (("first_frame_delta_en", first_delta), ("last_frame_delta_en", last_delta)):
        leak = _LOCAL_IMAGE_FILE_RE.search(val)
        if leak:
            raise ValueError(f"镜头 {sid} 的 {field_name} 严禁包含本地图片文件名：{leak.group(0)!r}")
    return {
        "shot_id": sid,
        "recomposition_layout_zh": layout_zh,
        "first_frame_delta_en": first_delta,
        "last_frame_delta_en": last_delta,
    }


def _apply_frame_prompt_result(
    prod: dict[str, Any],
    res: dict[str, Any],
    episode_bible: dict[str, Any],
    scene_lightings: dict[str, dict[str, Any]],
) -> None:
    from ext_collab.historical_9x16 import _assemble_shot_prompts

    prod["recomposition_layout_zh"] = res["recomposition_layout_zh"]
    prod["first_frame_delta_en"] = res["first_frame_delta_en"]
    prod["last_frame_delta_en"] = res["last_frame_delta_en"]
    prod["_frame_prompt_source"] = res.get("_frame_prompt_source") or "agy_subagent_vision"
    sc_id = str(prod.get("_scene_id") or prod.get("scene_id") or "")
    assembled = _assemble_shot_prompts(prod, episode_bible, scene_lightings.get(sc_id) or {})
    prod.update(assembled)
    prod["first_frame_retouch_prompt_en"] = prod.get("first_frame_prompt_en") or prod.get("first_frame_delta_en") or ""
    prod["last_frame_delta_prompt_en"] = prod.get("last_frame_prompt_en") or prod.get("last_frame_delta_en") or ""


def export_agy_frame_prompt_packs(
    pending_jobs: list[tuple[int, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]],
    *,
    episode_bible: dict[str, Any],
    out_dir: str | Path,
    profile_spec: Any,
    vision_template: str,
    max_images_per_batch: int = AGY_FRAME_BATCH_MAX_IMAGES,
) -> dict[str, Any]:
    """Export scene-grouped AGY subagent vision-writing batches (<= 6 source PNG images per batch)."""
    odir = Path(out_dir).resolve()
    packs_dir = odir / "agy_frame_prompt_packs"
    results_dir = packs_dir / "results"
    packs_dir.mkdir(parents=True, exist_ok=True)
    results_dir.mkdir(parents=True, exist_ok=True)

    cap = max(2, int(max_images_per_batch))
    grouped_batches: list[tuple[str, list[dict[str, Any]], list[str]]] = []
    cur_scene: str | None = None
    cur_shots: list[dict[str, Any]] = []
    cur_images: list[str] = []

    def _flush() -> None:
        nonlocal cur_scene, cur_shots, cur_images
        if cur_shots:
            grouped_batches.append((cur_scene or "scene_unknown", cur_shots, cur_images))
        cur_scene = None
        cur_shots = []
        cur_images = []

    for _idx, prod, meta, sc_light, scr in pending_jobs:
        imgs = _collect_shot_images(meta)
        img_strs = [str(p) for p in imgs]
        ctx = _build_static_frame_context(prod, meta, episode_bible, sc_light, scr, profile_spec, imgs)
        sc_id = ctx["scene_id"] or "scene_unknown"
        img_cost = max(1, len(img_strs))
        if cur_shots and (sc_id != cur_scene or (len(cur_images) + img_cost > cap)):
            _flush()
        cur_scene = sc_id
        cur_shots.append(ctx)
        cur_images.extend(img_strs)
    _flush()

    batch_entries: list[dict[str, Any]] = []
    for b_idx, (sc_id, shot_ctxs, batch_imgs) in enumerate(grouped_batches, start=1):
        safe_sc = re.sub(r"[^A-Za-z0-9_-]+", "_", sc_id).strip("_") or "scene"
        batch_id = f"batch_{b_idx:02d}_{safe_sc}"
        ctx_path = packs_dir / f"{batch_id}.json"
        prompt_path = packs_dir / f"{batch_id}_prompt.md"
        result_path = results_dir / f"{batch_id}_out.json"
        shot_ids = [c["shot_id"] for c in shot_ctxs]

        batch_payload = {
            "batch_id": batch_id,
            "scene_id": sc_id,
            "profile": profile_spec.profile_id,
            "target_aspect_ratio": profile_spec.target_aspect_ratio,
            "shot_ids": shot_ids,
            "image_paths": batch_imgs,
            "expected_result_json": str(result_path),
            "shots": shot_ctxs,
        }
        _write_json(ctx_path, batch_payload)

        img_lines = "\n".join(f"- `{p}`" for p in batch_imgs) if batch_imgs else "- （无本地原帧 PNG，仅按上下文核验）"
        batch_schema = {
            "type": "object",
            "required": ["batch_id", "shots"],
            "properties": {
                "batch_id": {"type": "string"},
                "shots": {"type": "array", "items": STATIC_FRAME_PROMPT_SCHEMA},
            },
        }
        prompt_md = (
            f"# AGY 静态首尾帧写词子代理任务包 · `{batch_id}`（`{profile_spec.profile_id}` · `{profile_spec.target_aspect_ratio}`）\n\n"
            f"> 执行要求：请由独立 AGY 多模态子代理（`Gemini 4 Neon`，严禁根主控直接看图）使用 `read_file` 逐张查看下方本批 1080p 无损原帧 PNG，"
            f"结合每镜的 `narrative_intent_zh`（叙事表意）、`video_prompt_en`（动态视频词）、`director_beat_zh`、`must_keep_elements`、"
            f"`scene_lighting_anchor_en` 与 `char_tokens`，写出高精度、镜级特化的英文静态首尾帧重绘增量词，并将严格合法 JSON 写入：`{result_path}`。\n\n"
            f"## 1. 必须查看的 1080p 原帧 PNG（本批共 {len(batch_imgs)} 张，严格 ≤ {cap} 张）\n\n"
            f"{img_lines}\n\n"
            f"## 2. 写词铁律与规范\n\n"
            f"{vision_template}\n\n"
            f"## 3. 本批镜头上下文 JSON（同场连续，共 {len(shot_ctxs)} 镜：{', '.join(shot_ids)}）\n\n"
            f"```json\n{json.dumps(shot_ctxs, ensure_ascii=False, indent=2)}\n```\n\n"
            f"## 4. 输出落盘要求（只写入 JSON 文件，回复主控 ≤ 3 行状态）\n\n"
            f"将符合下方 Schema 的严格 JSON 写入 `{result_path}`（`shots` 数组必须 100% 覆盖本批全部 `shot_id`）：\n"
            f"```json\n{json.dumps(batch_schema, ensure_ascii=False, indent=2)}\n```\n"
        )
        prompt_path.write_text(prompt_md, encoding="utf-8")

        batch_entries.append({
            "batch_id": batch_id,
            "scene_id": sc_id,
            "shot_ids": shot_ids,
            "shot_count": len(shot_ids),
            "image_count": len(batch_imgs),
            "image_paths": batch_imgs,
            "context_json": str(ctx_path),
            "prompt_md": str(prompt_path),
            "expected_result_json": str(result_path),
        })

    work_root = odir.parent if odir.name == "l3_production" else odir
    manifest_payload = {
        "schema": "agy_frame_prompt_packs_v1",
        "channel": "agy",
        "profile": profile_spec.profile_id,
        "target_aspect_ratio": profile_spec.target_aspect_ratio,
        "max_images_per_batch": cap,
        "pending_shot_count": len(pending_jobs),
        "pending_shot_ids": [str(job[1].get("shot_id") or "") for job in pending_jobs],
        "batch_count": len(batch_entries),
        "packs_dir": str(packs_dir),
        "results_dir": str(results_dir),
        "ingest_command": (
            f'python -X utf8 tools/ext_collab/ext_bridge.py hist-ingest-frame-prompts --out-dir "{work_root}" --strict'
        ),
        "batches": batch_entries,
    }
    _write_json(packs_dir / "manifest.json", manifest_payload)
    return manifest_payload


def _load_frame_prompt_records(source_path: Path) -> list[dict[str, Any]]:
    raw = json.loads(source_path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        if isinstance(raw.get("shots"), list):
            return [x for x in raw["shots"] if isinstance(x, dict)]
        if raw.get("shot_id"):
            return [raw]
    raise ValueError(f"无法识别的静态帧提示词 JSON 结构：{source_path}")


def ingest_agy_frame_prompts(
    work_dir: str | Path,
    *,
    input_path: str | Path | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Validate AGY subagent-written static frame prompts, persist cache, and rebuild shots_l3.json + production_sheet.csv."""
    from ext_collab.historical_9x16 import _write_merged_production, export_production_csv

    wdir = Path(work_dir).resolve()
    manifest_path = wdir / "shots_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"未找到 shots_manifest.json：{manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    profile_spec = resolve_historical_profile(manifest=manifest)

    bible_path = wdir / "episode_bible.json"
    if not bible_path.is_file():
        raise FileNotFoundError(f"未找到 episode_bible.json：{bible_path}")
    episode_bible = json.loads(bible_path.read_text(encoding="utf-8"))

    l3_dir = wdir / "l3_production"
    shots_l3_path = l3_dir / "shots_l3.json"
    if not shots_l3_path.is_file():
        raise FileNotFoundError(f"未找到 l3_production/shots_l3.json：{shots_l3_path}")
    shots_l3_doc = json.loads(shots_l3_path.read_text(encoding="utf-8"))
    productions = list(shots_l3_doc.get("shots") or [])
    if not productions:
        raise ValueError(f"shots_l3.json 无镜头记录：{shots_l3_path}")

    shot_by_id = {str(s["shot_id"]): s for s in manifest.get("shots") or [] if s.get("shot_id")}
    scene_lightings: dict[str, dict[str, Any]] = {}
    for lp in sorted(wdir.glob("scene_*_lighting.json")):
        sc_id = lp.name.removeprefix("scene_").removesuffix("_lighting.json")
        scene_lightings[sc_id] = json.loads(lp.read_text(encoding="utf-8"))

    cache_dir = l3_dir / "frame_prompts_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    result_files: list[Path] = []
    if input_path is not None:
        p = Path(input_path).resolve()
        if p.is_file():
            result_files = [p]
        elif p.is_dir():
            result_files = sorted(f for f in p.glob("*.json") if f.name != "manifest.json")
        else:
            raise FileNotFoundError(f"指定的输入路径不存在：{p}")
    else:
        default_results_dir = l3_dir / "agy_frame_prompt_packs" / "results"
        if default_results_dir.is_dir():
            result_files = sorted(default_results_dir.glob("*.json"))

    ingested_by_id: dict[str, dict[str, str]] = {}
    for rf in result_files:
        for rec in _load_frame_prompt_records(rf):
            sid = str(rec.get("shot_id") or "").strip()
            validated = _validate_static_frame_result(rec, shot_meta=shot_by_id.get(sid))
            validated["_frame_prompt_source"] = "agy_subagent_vision"
            ingested_by_id[validated["shot_id"]] = validated
            _write_json(cache_dir / f"{validated['shot_id']}_frame_prompts.json", validated)

    completed_ids: list[str] = []
    pending_ids: list[str] = []
    for prod in productions:
        sid = str(prod.get("shot_id") or "")
        if not sid:
            continue
        record = ingested_by_id.get(sid)
        if record is None:
            cfile = cache_dir / f"{sid}_frame_prompts.json"
            if cfile.is_file():
                cached = json.loads(cfile.read_text(encoding="utf-8"))
                record = _validate_static_frame_result(cached, expected_shot_id=sid, shot_meta=shot_by_id.get(sid))
                record["_frame_prompt_source"] = str(cached.get("_frame_prompt_source") or "agy_subagent_vision")
        if record is not None:
            _apply_frame_prompt_result(prod, record, episode_bible, scene_lightings)
            completed_ids.append(sid)
        elif (
            (prod.get("first_frame_prompt_en") or prod.get("first_frame_retouch_prompt_en"))
            and (prod.get("last_frame_prompt_en") or prod.get("last_frame_delta_prompt_en"))
            and prod.get("_frame_prompt_source") != "agy_pending"
        ):
            completed_ids.append(sid)
        else:
            prod["_frame_prompt_source"] = "agy_pending"
            pending_ids.append(sid)

    _write_merged_production(
        l3_dir, shot_by_id, productions,
        scene_lightings=scene_lightings, episode_bible=episode_bible, manifest=manifest,
    )
    csv_path = export_production_csv(
        manifest, scene_lightings, productions, l3_dir / "production_sheet.csv",
        episode_bible=episode_bible,
    )
    summary = {
        "status": "complete" if not pending_ids else "partial",
        "profile": profile_spec.profile_id,
        "target_aspect_ratio": profile_spec.target_aspect_ratio,
        "source_files_count": len(result_files),
        "ingested_count": len(ingested_by_id),
        "completed_count": len(completed_ids),
        "pending_count": len(pending_ids),
        "pending_shot_ids": pending_ids,
        "shots_l3_json": str(shots_l3_path),
        "production_csv": str(csv_path),
    }
    if strict and pending_ids:
        raise RuntimeError(
            f"AGY 静态首尾帧提示词尚有 {len(pending_ids)} 镜未回填完成：{', '.join(pending_ids[:10])}"
        )
    return summary


def generate_static_frame_prompts(
    manifest: dict[str, Any],
    episode_bible: dict[str, Any],
    scene_lightings: dict[str, dict[str, Any]],
    productions: list[dict[str, Any]],
    *,
    out_dir: str | Path,
    profile: str | None = None,
    mode: str = DEFAULT_FRAME_PROMPTS_MODE,
    channel: str = DEFAULT_FRAME_PROMPTS_CHANNEL,
    codex_model: str = DEFAULT_CODEX_SOL_MODEL,
    api_model: str = DEFAULT_API_VISION_MODEL,
    reasoning_effort: str = DEFAULT_CODEX_REASONING,
    max_workers: int = 3,
    max_images_per_batch: int = AGY_FRAME_BATCH_MAX_IMAGES,
    resume: bool = True,
    runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Populate static 9:16 or 16:9 first/last-frame prompts completely outside official Gemini.

    - Default (`mode="all_vision"`, `channel="agy"`):
      - Both `historical_9x16` and `historical_16x9` inspect local 1080p lossless PNG frames via
        AGY `Gemini 4 Neon` subagents (scene-grouped batches <= 6 images/batch) with full L1/L2/L3
        context (`narrative_intent_zh` + `video_prompt_en`), reusing cached shots and exporting
        pending batches to `agy_frame_prompt_packs/` for `hist-ingest-frame-prompts`.
    - Explicit `mode="hybrid"`:
      - `historical_9x16`: Strategy A -> deterministic Python assembly; Strategy B -> `channel`.
      - `historical_16x9`: `S_same_aspect_1to1` -> deterministic 16:9 1:1 assembly.
    - Explicit `mode="skip"`: return productions unchanged.
    """
    if mode == "skip":
        return productions
    if mode not in {"all_vision", "hybrid"}:
        raise ValueError(f"不支持的 frame_prompts 模式：{mode!r}（可选 all_vision / hybrid / skip）")
    if channel not in {"agy", "codex_sol_bridge", "api_vision"}:
        raise ValueError(f"不支持的静态图词视觉通道：{channel!r}（可选 agy / codex_sol_bridge / api_vision）")

    from ext_collab.historical_9x16 import load_prompt_sections

    profile_spec = resolve_historical_profile(profile, manifest=manifest)
    odir = Path(out_dir).resolve()
    cache_dir = odir / "frame_prompts_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    shot_by_id = {s["shot_id"]: s for s in manifest.get("shots", [])}
    scripts_by_id = {
        str(item.get("shot_id")): item
        for item in (episode_bible.get("shot_scripts") or [])
        if isinstance(item, dict) and item.get("shot_id")
    }
    prompts_doc = load_prompt_sections(profile=profile_spec.profile_id)
    vision_template = prompts_doc.get("STATIC_FRAME_PROMPT_CODEX") or ""

    vision_jobs: list[tuple[int, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    updated = [dict(p) for p in productions]

    for idx, prod in enumerate(updated):
        sid = str(prod.get("shot_id") or "")
        if not sid:
            continue
        prod.setdefault("aspect_ratio", profile_spec.target_aspect_ratio)
        prod.setdefault("remake_profile", profile_spec.profile_id)
        has_existing = bool(
            (prod.get("first_frame_prompt_en") or prod.get("first_frame_retouch_prompt_en") or prod.get("first_frame_delta_en"))
            and (prod.get("last_frame_prompt_en") or prod.get("last_frame_delta_prompt_en") or prod.get("last_frame_delta_en"))
            and prod.get("_frame_prompt_source") != "agy_pending"
        )
        if has_existing:
            continue
        meta = shot_by_id.get(sid) or {}
        sc_id = str(prod.get("_scene_id") or prod.get("scene_id") or "")
        sc_light = scene_lightings.get(sc_id) or {}
        scr = scripts_by_id.get(sid) or {}
        strategy = str(prod.get("recomposition_strategy") or profile_spec.default_recomposition_strategy).strip()
        if profile_spec.profile_id == PROFILE_HISTORICAL_16X9 and not prod.get("recomposition_strategy"):
            prod["recomposition_strategy"] = profile_spec.default_recomposition_strategy

        need_vision = (mode == "all_vision") or (
            profile_spec.profile_id == PROFILE_HISTORICAL_9X16 and strategy == "B_depth_reblock"
        )
        has_local_png = bool(_collect_shot_images(meta))

        if need_vision and (channel == "agy" or has_local_png):
            vision_jobs.append((idx, prod, meta, sc_light, scr))
        elif mode == "all_vision":
            raise FileNotFoundError(
                f"镜头 {sid} 在 mode='all_vision'（channel={channel!r}）下缺少本地 1080p 原帧 PNG，禁止静默退回盲拼模板"
            )
        else:
            built = _assemble_strategy_a_frame_prompts(
                meta, prod, episode_bible, sc_light, scr, profile=profile_spec.profile_id
            )
            prod.update(built)
            prod.setdefault("first_frame_retouch_prompt_en", built["first_frame_prompt_en"])
            prod.setdefault("last_frame_delta_prompt_en", built["last_frame_prompt_en"])

    if not vision_jobs:
        return updated

    if channel == "agy":
        pending_jobs: list[tuple[int, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]] = []
        reused = 0
        for job in vision_jobs:
            idx, prod, meta, sc_light, scr = job
            sid = str(prod["shot_id"])
            cache_file = cache_dir / f"{sid}_frame_prompts.json"
            loaded: dict[str, Any] | None = None
            if resume and cache_file.is_file():
                try:
                    cached = json.loads(cache_file.read_text(encoding="utf-8"))
                    validated = _validate_static_frame_result(cached, expected_shot_id=sid, shot_meta=meta)
                    validated["_frame_prompt_source"] = str(cached.get("_frame_prompt_source") or "agy_subagent_vision")
                    loaded = validated
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    loaded = None
            if loaded is not None:
                _apply_frame_prompt_result(prod, loaded, episode_bible, scene_lightings)
                reused += 1
            else:
                pending_jobs.append(job)

        if not pending_jobs:
            _log(f"静态首尾帧图词（AGY）：全部 {reused}/{len(vision_jobs)} 镜已命中本地缓存，直接合流装配完成。")
            return updated

        if runner is not None:
            _log(f"静态首尾帧图词（AGY runner）：执行 {len(pending_jobs)}/{len(vision_jobs)} 镜...")
            for idx, prod, meta, sc_light, scr in pending_jobs:
                sid = str(prod["shot_id"])
                images = _collect_shot_images(meta)
                ctx = _build_static_frame_context(prod, meta, episode_bible, sc_light, scr, profile_spec, images)
                full_prompt = (
                    f"{vision_template}\n\n"
                    f"【镜头上下文 JSON】\n{json.dumps(ctx, ensure_ascii=False, indent=2)}"
                )
                raw_res = runner({
                    "channel": "agy",
                    "shot_id": sid,
                    "images": [str(p) for p in images],
                    "context": ctx,
                    "prompt": full_prompt,
                    "output_schema": STATIC_FRAME_PROMPT_SCHEMA,
                })
                validated = _validate_static_frame_result(raw_res, expected_shot_id=sid, shot_meta=meta)
                validated["_frame_prompt_source"] = "agy_subagent_vision"
                _write_json(cache_dir / f"{sid}_frame_prompts.json", validated)
                _apply_frame_prompt_result(prod, validated, episode_bible, scene_lightings)
            return updated

        pack_manifest = export_agy_frame_prompt_packs(
            pending_jobs,
            episode_bible=episode_bible,
            out_dir=odir,
            profile_spec=profile_spec,
            vision_template=vision_template,
            max_images_per_batch=max_images_per_batch,
        )
        for _idx, prod, _meta, _sc_light, _scr in pending_jobs:
            prod["_frame_prompt_source"] = "agy_pending"
        _log(
            f"静态首尾帧图词（AGY 子代理看图写词）：已复用 {reused} 镜，待 AGY 写词 {len(pending_jobs)} 镜"
            f"（共导出 {pack_manifest['batch_count']} 批任务包至 {pack_manifest['packs_dir']}，每批 ≤ {pack_manifest['max_images_per_batch']} 张原帧）。"
            f"写完落盘至 results/ 后运行：{pack_manifest['ingest_command']}"
        )
        return updated

    _log(
        f"静态首尾帧图词视觉撰写：{len(vision_jobs)}/{len(updated)} 镜 "
        f"（mode={mode}, channel={channel}, model={codex_model if channel == 'codex_sol_bridge' else api_model}）..."
    )

    slots = threading.BoundedSemaphore(max(1, min(int(max_workers), 6)))

    def _run_one_vision(
        idx: int,
        prod: dict[str, Any],
        meta: dict[str, Any],
        sc_light: dict[str, Any],
        scr: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        sid = prod["shot_id"]
        cache_file = cache_dir / f"{sid}_frame_prompts.json"
        if resume and cache_file.is_file():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and cached.get("shot_id") == sid and cached.get("first_frame_delta_en"):
                    return idx, cached
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass

        images = _collect_shot_images(meta)
        context_payload = _build_static_frame_context(
            prod, meta, episode_bible, sc_light, scr, profile_spec, images
        )
        full_prompt = (
            f"{vision_template}\n\n"
            f"【镜头上下文 JSON】\n{json.dumps(context_payload, ensure_ascii=False, indent=2)}"
        )

        with slots:
            if channel == "codex_sol_bridge":
                res = run_codex_sol_structured_vision(
                    prompt=full_prompt,
                    images=images,
                    output_schema=STATIC_FRAME_PROMPT_SCHEMA,
                    work_root=odir,
                    model=codex_model,
                    reasoning_effort=reasoning_effort,
                    runner=runner,
                )
            else:
                from ext_collab.adapters.base import AdapterRequest
                from ext_collab.adapters.openai_api_adapter import OpenAIApiAdapter

                adapter = OpenAIApiAdapter(
                    model_hint=api_model, reasoning_effort=reasoning_effort, emit_board_events=False,
                )
                try:
                    req = AdapterRequest(
                        task_id=f"hist_frame_prompt_{sid}",
                        stage="p1",
                        prompt_text=(
                            full_prompt
                            + "\n\n仅输出一个严格 JSON 代码块，符合 Schema：\n"
                            + json.dumps(STATIC_FRAME_PROMPT_SCHEMA, ensure_ascii=False)
                        ),
                        attachments=images,
                        model_hint=api_model,
                    )
                    ar = adapter.run(req)
                    res = ar.json_blocks[0] if ar.json_blocks else {}
                finally:
                    adapter.close()

        validated = _validate_static_frame_result(res, expected_shot_id=sid, shot_meta=meta)
        result_payload = {
            **validated,
            "_frame_prompt_source": f"{channel}_{mode}",
        }
        _write_json(cache_file, result_payload)
        return idx, result_payload

    workers = max(1, min(int(max_workers), len(vision_jobs)))
    if workers == 1:
        completed = [_run_one_vision(*job) for job in vision_jobs]
    else:
        completed = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_run_one_vision, *job) for job in vision_jobs]
            for f in as_completed(futs):
                completed.append(f.result())

    for idx, res in completed:
        _apply_frame_prompt_result(updated[idx], res, episode_bible, scene_lightings)

    return updated
