"""P1 external collaboration packers: pack-w2, pack-w3, and pack-p1-audit."""

from __future__ import annotations

import csv
import json
import math
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable, Sequence

from ext_collab.board_render import render_p1_audit_boards
from ext_collab.common import (
    EpisodePaths,
    build_aspect_ratio_framing_guidance,
    read_json,
    resolve_project_aspect_ratio,
    sha256_file,
    write_json_atomic,
    write_text_atomic,
)
from ext_collab.p1_sources import clean_frame_sources, cut_ranges, cut_rows, cuts_path, in_part_cuts

_PKG_DIR = Path(__file__).resolve().parent
_TPL_W2 = _PKG_DIR / "templates" / "01_aistudio_w2_director_bible.md"
_TPL_W3 = _PKG_DIR / "templates" / "02_aistudio_w2_w3_prompts.md"
_REF_P1_AUDIT = _PKG_DIR / "gemini_skills" / "video-recreation-qc" / "references" / "03_p1_audit.md"


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _rel_to_proj(paths: EpisodePaths, fp: Path) -> str:
    try:
        return fp.resolve().relative_to(paths.project_dir.resolve()).as_posix()
    except ValueError:
        return fp.as_posix()


def _find_asr(paths: EpisodePaths) -> Path | None:
    for cand in (paths.analysis_dir / "asr_transcript.json", paths.work_dir / "asr_transcript.json"):
        if cand.is_file():
            return cand
    return None


def _find_cuts_csv(paths):
    return cuts_path(paths)


def _read_cuts_rows(paths: EpisodePaths, seg_ids: set[str]) -> list[dict[str, str]]:
    fp = _find_cuts_csv(paths)
    if not fp:
        return []
    rows: list[dict[str, str]] = []
    with fp.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if not seg_ids or row.get("segment") in seg_ids:
                rows.append(dict(row))
    return rows


def _char_lookup(style_cast: dict[str, Any], bible: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Build ordered character metadata lookup by key / role_id / new_name."""
    by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    sc_chars = style_cast.get("characters")
    if isinstance(sc_chars, dict):
        for k, v in sc_chars.items():
            if isinstance(v, dict):
                by_key[k] = v
                order.append(k)
    b_chars = bible.get("characters")
    if isinstance(b_chars, list):
        for v in b_chars:
            if isinstance(v, dict):
                k = f"{v.get('role_id', '')}_{v.get('new_name', '')}".strip("_")
                if k and k not in by_key:
                    by_key[k] = v
                    order.append(k)
    return by_key, order


def _resolve_new_name(raw: str, by_key: dict[str, dict[str, Any]]) -> str:
    if raw in by_key and by_key[raw].get("new_name"):
        return str(by_key[raw]["new_name"])
    for k, v in by_key.items():
        if raw in (k, str(v.get("role_id") or ""), str(v.get("new_name") or "")):
            return str(v.get("new_name") or raw)
    return raw.split("_", 1)[1] if "_" in raw else raw


def _multi_char_composite_paths(
    ep: str,
    raw_chars: list[str],
    by_key: dict[str, dict[str, Any]],
    order: list[str],
) -> list[str]:
    if len(raw_chars) < 2:
        return []
    order_idx = {k: i for i, k in enumerate(order)}
    names_seen: list[tuple[int, str]] = []
    seen: set[str] = set()
    for rc in raw_chars:
        new_name = _resolve_new_name(str(rc), by_key)
        if not new_name or new_name in seen:
            continue
        seen.add(new_name)
        idx = order_idx.get(rc, 999)
        for k, v in by_key.items():
            if str(v.get("new_name") or "") == new_name:
                idx = min(idx, order_idx.get(k, 999))
        names_seen.append((idx, new_name))
    names_seen.sort(key=lambda x: (x[0], x[1]))
    joined = "_".join(n for _, n in names_seen)
    if len(names_seen) < 2:
        return []
    base = f"中间文件/在制工作区/{ep}/角色合集缓存/合集_{joined}"
    return [f"{base}_肖像.png", f"{base}_主体.png"]



def _match_clean_frames(paths, seg_ids, shot_ids, *, segments=(), all_frames=False):
    frames, _ = clean_frame_sources(paths.analysis_dir / "ref_clean_frames", segments=segments,
                                    segment_ids=seg_ids, shot_ids=shot_ids, all_frames=all_frames)
    return frames


def collect_stage_a_units(paths: EpisodePaths) -> list[dict[str, Any]]:
    units: list[dict[str, Any]] = []
    seen: set[str] = set()
    sa_doc = read_json(paths.work_dir / "stage_a_prompts.json")
    if isinstance(sa_doc, dict) and isinstance(sa_doc.get("units"), list):
        for u in sa_doc["units"]:
            if isinstance(u, dict):
                uid = str(u.get("unit_id") or u.get("unit") or "")
                if uid and uid not in seen:
                    seen.add(uid)
                    units.append(u)
    for fp in sorted(list(paths.work_dir.glob("scene_prompts_s*.json")) + list(paths.work_dir.glob("ms_*.json"))):
        doc = read_json(fp)
        if isinstance(doc, dict) and isinstance(doc.get("stage_a_units"), list):
            for u in doc["stage_a_units"]:
                if isinstance(u, dict):
                    uid = str(u.get("unit_id") or u.get("unit") or "")
                    if uid and uid not in seen:
                        seen.add(uid)
                        units.append(u)
    return units


def _discover_ms_files(paths: EpisodePaths) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for fp in sorted(list(paths.work_dir.glob("scene_prompts_s*.json")) + list(paths.work_dir.glob("ms_*.json"))):
        doc = read_json(fp, {})
        mid = str(doc.get("micro_scene_id") or "") if isinstance(doc, dict) else ""
        if not mid:
            m = re.search(r"scene_prompts_s(\d+)", fp.stem)
            mid = f"ms_{m.group(1)}" if m else fp.stem
        found[mid] = fp
    return found


def pack_w2(paths: EpisodePaths, *, force: bool = False) -> dict[str, Any]:
    shots_fp = paths.analysis_dir / "物理切点清单.json"
    asr_fp = _find_asr(paths)
    if not shots_fp.is_file() or not asr_fp:
        raise FileNotFoundError(f"缺少 W1 必需文件: shots={shots_fp.is_file()}, asr={bool(asr_fp)}")

    bible_exists = (paths.work_dir / "episode_director_bible.json").is_file()
    cast_exists = (paths.work_dir / "style_and_cast.json").is_file()
    stage_a_exists = (paths.work_dir / "stage_a_prompts.json").is_file()
    if bible_exists and cast_exists and stage_a_exists and not force:
        return {"stage": "pack-w2", "skipped": True, "reason": "W2 三件套（圣经、style_and_cast、stage_a_prompts）已存在（传 --force 强制重打）"}

    cfr_fp = paths.analysis_dir / "正片母本_CFR.mp4"
    reg_fp = paths.project_dir / "全局设定" / "全剧世界观与角色注册表.json"
    upload_files = [
        {"role": "source_video", "path": str(cfr_fp), "exists": cfr_fp.is_file()},
        {"role": "shots_json", "path": str(shots_fp), "exists": True},
        {"role": "asr_json", "path": str(asr_fp), "exists": True},
    ]
    if reg_fp.is_file():
        upload_files.append({"role": "global_cast_registry", "path": str(reg_fp), "exists": True})

    shots_json = read_json(shots_fp, [])
    asr_json = read_json(asr_fp, {})
    reg_json = read_json(reg_fp) if reg_fp.is_file() else None
    target_ar = resolve_project_aspect_ratio(paths, reg_json=reg_json)
    ar_guidance = build_aspect_ratio_framing_guidance(target_ar, for_audit=False)
    tpl_text = _read_text(_TPL_W2)

    sections = [
        f"# P1-W2 AI Studio 投喂包 — {paths.episode}",
        "",
        f"- **必传视频**：`{cfr_fp}`（exists=`{cfr_fp.is_file()}`）",
        f"- **目标画幅**：`{target_ar}`",
        f"- **落盘目标**：将 AI Studio 返回的 3 个 JSON 分别保存至 `{paths.work_dir}` 下的 `episode_director_bible.json`、`style_and_cast.json`、`stage_a_prompts.json`。",
        "",
        "## 本集目标画幅与构图硬锁",
        ar_guidance,
        "",
        "---",
        tpl_text.strip(),
        "",
        "---",
        "## 附：本集只读数据（已内嵌）",
        "### `物理切点清单.json`",
        "```json",
        json.dumps(shots_json, ensure_ascii=False, indent=2),
        "```",
        "### `asr_transcript.json`",
        "```json",
        json.dumps(asr_json, ensure_ascii=False, indent=2),
        "```",
    ]
    if reg_json is not None:
        sections.extend([
            "### `全剧世界观与角色注册表.json`",
            "```json",
            json.dumps(reg_json, ensure_ascii=False, indent=2),
            "```",
        ])

    out_dir = paths.handoff_dir / "w2"
    pack_md = write_text_atomic(out_dir / "w2_pack.md", "\n".join(sections) + "\n")
    manifest = {
        "episode": paths.episode,
        "stage": "P1-W2",
        "target_aspect_ratio": target_ar,
        "pack_md": str(pack_md),
        "files_to_upload": upload_files,
        "expected_outputs": [
            str(paths.work_dir / "episode_director_bible.json"),
            str(paths.work_dir / "style_and_cast.json"),
            str(paths.work_dir / "stage_a_prompts.json"),
        ],
    }
    manifest_fp = write_json_atomic(out_dir / "upload_list.json", manifest)
    return {"stage": "pack-w2", "skipped": False, "pack_md": str(pack_md), "upload_list": str(manifest_fp)}


def build_strict_output_contract(
    *,
    scope_note: str,
    top_keys: list[str] | None = None,
    extra_checks: list[str] | None = None,
) -> str:
    """Append a uniform, machine-verifiable JSON output contract for web-page runs."""
    lines = [
        "---",
        "## 本块严格输出契约（违反任一条将被本地门禁自动拦截）",
        f"- **本块边界**：{scope_note}",
        "- **格式硬锁**：**只输出 1 个 ```` ```json ... ``` ```` 代码块**；代码块外**严禁**出现任何寒暄、解释、总结、Markdown 表格；JSON 内部严禁注释、尾逗号、重复键、`NaN`/`Infinity` 或省略号 `...`。",
    ]
    if top_keys:
        joined = "、".join(f"`{k}`" for k in top_keys)
        lines.append(f"- **顶层键硬锁**：顶层必须且仅包含：{joined}。")
    for item in extra_checks or []:
        lines.append(f"- **红线核对**：{item}")
    return "\n".join(lines) + "\n"


def normalize_shots_list(raw_shots: Any) -> list[dict[str, Any]]:
    """Normalize 物理切点清单.json into an ordered list of shot dicts with timestamps."""
    items = raw_shots.get("shots") if isinstance(raw_shots, dict) else raw_shots
    if not isinstance(items, list) or not items:
        raise ValueError("物理切点清单.json 为空或格式非法")
    normalized: list[dict[str, Any]] = []
    cursor = 0.0
    seen = set()
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"物理切点清单第 {idx} 项不是对象")
        sid = str(item.get("shot_id") or f"shot_{idx:02d}").strip()
        raw_start = item.get("start_sec")
        raw_end = item.get("end_sec")
        raw_dur = item.get("duration") if item.get("duration") is not None else item.get("duration_sec")
        start = float(raw_start) if isinstance(raw_start, (int, float)) and not isinstance(raw_start, bool) else cursor
        if isinstance(raw_end, (int, float)) and not isinstance(raw_end, bool):
            end = float(raw_end)
        elif isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool):
            end = start + float(raw_dur)
        else:
            end = start
        if not sid or sid in seen or not all(map(math.isfinite, (start, end))) or start < 0 or start < cursor - .001 or end <= start:
            raise ValueError(f"物理镜头重复、乱序或时间无效：{sid} {start}–{end}")
        seen.add(sid)
        dur = round(end - start, 3)
        cursor = max(cursor, end)
        normalized.append({
            **item,
            "shot_id": sid,
            "start_sec": round(start, 3),
            "end_sec": round(end, 3),
            "duration": dur,
        })
    return normalized


def plan_w2_video_parts(
    raw_shots: Any,
    *,
    max_part_sec: float | None = None,
    max_shots_per_part: int | None = None,
    locked_cuts=(),
) -> list[dict[str, Any]]:
    """Partition episode shots along physical cut boundaries so watching video and Stage A writing stay unified."""
    shots = normalize_shots_list(raw_shots)
    ep_origin = round(min((s["start_sec"] for s in shots), default=0.0), 3)
    ep_end = round(max((s["end_sec"] for s in shots), default=0.0), 3)
    ep_total = round(max(0.0, ep_end - ep_origin), 3)
    if max_part_sec is not None and (isinstance(max_part_sec, bool) or not math.isfinite(max_part_sec) or max_part_sec <= 0):
        raise ValueError("w2_max_part_sec 必须为正数")
    if max_shots_per_part is not None and (isinstance(max_shots_per_part, bool) or max_shots_per_part < 1):
        raise ValueError("w2_max_shots_per_part 必须为 >= 1 的整数")

    locked_ranges = list(cut_ranges(locked_cuts).values())
    groups: list[list[dict[str, Any]]] = []
    if max_part_sec is None and max_shots_per_part is None:
        groups = [shots]
    else:
        current: list[dict[str, Any]] = []
        for shot in shots:
            if not current:
                current.append(shot)
                continue
            cand_count = len(current) + 1
            cand_span = shot["end_sec"] - current[0]["start_sec"]
            too_many = max_shots_per_part is not None and cand_count > max_shots_per_part
            too_long = max_part_sec is not None and cand_span > max_part_sec + 1e-6
            inside_locked = any(start + .001 < shot["start_sec"] < end - .001 for start, end in locked_ranges)
            if (too_many or too_long) and not inside_locked:
                groups.append(current)
                current = [shot]
            else:
                current.append(shot)
        if current:
            groups.append(current)

    total = len(groups)
    parts: list[dict[str, Any]] = []
    for idx, grp in enumerate(groups, start=1):
        p_start = grp[0]["start_sec"]
        p_end = grp[-1]["end_sec"]
        if ((max_part_sec is not None and p_end - p_start > max_part_sec + .001)
                or (max_shots_per_part is not None and len(grp) > max_shots_per_part)):
            raise ValueError(f"W2 存在不可拆的物理镜头或预锁段超限：{p_start:g}–{p_end:g}s，{len(grp)} 镜")
        if total == 1:
            pos_label = "整集单块"
        elif idx == 1:
            pos_label = "开端段"
        elif idx == total:
            pos_label = "尾声段"
        else:
            pos_label = "中段"
        parts.append({
            "part_index": idx,
            "part_total": total,
            "start_sec": round(p_start, 3),
            "end_sec": round(p_end, 3),
            "duration_sec": round(max(0.0, p_end - p_start), 3),
            "episode_start_sec": ep_origin,
            "episode_end_sec": ep_end,
            "episode_total_sec": ep_total,
            "shot_ids": [s["shot_id"] for s in grp],
            "shots": grp,
            "position_label": pos_label,
        })
    return parts


def _probe_video_info(video_path: Path) -> tuple[bool, float | None]:
    """Probe whether a media file has a video stream and return (has_video, duration_sec)."""
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-show_entries", "stream=codec_type",
                "-of", "json",
                str(video_path),
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", shell=False,
        )
    except OSError:
        return False, None
    if proc.returncode != 0 or not proc.stdout.strip():
        return False, None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return False, None
    streams = data.get("streams") if isinstance(data, dict) else None
    has_video = isinstance(streams, list) and any(
        isinstance(s, dict) and s.get("codec_type") == "video" for s in streams
    )
    raw_dur = (data.get("format") or {}).get("duration") if isinstance(data, dict) else None
    try:
        dur = float(raw_dur)
    except (TypeError, ValueError):
        dur = None
    if dur is not None and (not math.isfinite(dur) or dur <= 0):
        dur = None
    return has_video, dur


def resolve_cfr_time_offset(
    src_video: Path,
    shots: list[dict[str, Any]],
    *,
    duration_fn: Callable[[Path], float | None] | None = None,
) -> float:
    """Detect whether src_video is an episode-local CFR (0..span) while shots use global timestamps (origin..end)."""
    if not shots:
        return 0.0
    ep_origin = min(float(s["start_sec"]) for s in shots)
    ep_end = max(float(s["end_sec"]) for s in shots)
    ep_span = max(0.0, ep_end - ep_origin)
    if ep_origin <= 0.5:
        return 0.0
    src_dur = duration_fn(src_video) if duration_fn is not None else _probe_video_info(src_video)[1]
    if src_dur is None:
        return 0.0
    tol = max(2.0, ep_span * 0.02)
    if abs(src_dur - ep_span) <= tol and src_dur < ep_end - 1.0:
        return round(ep_origin, 3)
    if src_dur >= ep_end - 1.0:
        return 0.0
    raise ValueError(
        f"正片母本时长 ({src_dur:.2f}s) 与物理切点区间 ({ep_origin:.2f}s~{ep_end:.2f}s，净长 {ep_span:.2f}s) 不匹配，无法安全切分"
    )


def cut_w2_video_part(
    src_video: Path,
    out_video: Path,
    start_sec: float,
    end_sec: float,
    *,
    time_offset: float | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> Path:
    """Cut a frame-accurate CFR video part locally on CPU with ffmpeg (zero GPU) and hash-cache it."""
    src_video = Path(src_video)
    out_video = Path(out_video)
    if not src_video.is_file() or src_video.stat().st_size == 0:
        raise FileNotFoundError(f"切分视频失败，源母本缺失或为空：{src_video}")
    if end_sec <= start_sec:
        raise ValueError(f"切分时间区间无效：{start_sec} -> {end_sec}")

    eff_offset = 0.0 if time_offset is None else float(time_offset)
    if time_offset is None and runner is None:
        sibling_shots = src_video.parent / "物理切点清单.json"
        if sibling_shots.is_file():
            try:
                norm_shots = normalize_shots_list(read_json(sibling_shots, []))
            except ValueError:
                norm_shots = []
            if norm_shots:
                detected = resolve_cfr_time_offset(src_video, norm_shots)
                if detected > 0.5 and float(start_sec) >= detected - 0.05:
                    eff_offset = detected
    cut_start = round(max(0.0, float(start_sec) - eff_offset), 3)
    cut_end = round(max(cut_start, float(end_sec) - eff_offset), 3)
    if cut_end <= cut_start:
        raise ValueError(f"应用偏移 {eff_offset:.3f}s 后切分时间区间无效：{start_sec} -> {end_sec}")

    out_video.parent.mkdir(parents=True, exist_ok=True)
    meta_fp = out_video.with_suffix(".meta.json")
    src_hash = sha256_file(src_video)
    desired_meta = {
        "encoding_version": 2,
        "src_sha256": src_hash,
        "start_sec": cut_start,
        "end_sec": cut_end,
    }
    min_valid_bytes = 1024 if runner is None else 1
    if out_video.is_file() and out_video.stat().st_size >= min_valid_bytes and meta_fp.is_file():
        cached = read_json(meta_fp, {})
        if isinstance(cached, dict) and cached == {**desired_meta, "output_sha256": sha256_file(out_video)}:
            return out_video

    if runner is None:
        _, src_dur = _probe_video_info(src_video)
        if src_dur is not None and cut_start >= src_dur - 0.05:
            raise ValueError(
                f"切分起点 {cut_start:.3f}s 超出源母本总时长 {src_dur:.3f}s（{src_video.name}），"
                "请核查是否遗漏分集时间偏移"
            )
        if src_dur is not None and cut_end > src_dur + 1.0:
            raise ValueError(
                f"切分终点 {cut_end:.3f}s 超出源母本总时长 {src_dur:.3f}s（{src_video.name}），"
                "请核查是否遗漏分集时间偏移或切点越界"
            )

    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{out_video.stem}.",
        suffix=f".tmp{out_video.suffix}",
        dir=str(out_video.parent),
    )
    os.close(fd)
    tmp_out = Path(tmp_name)
    argv = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{cut_start:.3f}", "-to", f"{cut_end:.3f}",
        "-i", str(src_video),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        str(tmp_out),
    ]
    try:
        if runner is not None:
            proc = runner(argv)
        else:
            proc = subprocess.run(
                argv, capture_output=True, text=True, encoding="utf-8", errors="replace", shell=False,
            )
        out_size = tmp_out.stat().st_size if tmp_out.is_file() else 0
        bad_output = proc.returncode != 0 or out_size == 0
        bad_detail = ""
        if not bad_output and runner is None:
            expected_dur = max(0.0, cut_end - cut_start)
            min_dur = max(0.1, expected_dur - max(1.5, expected_dur * 0.15))
            has_video, out_dur = _probe_video_info(tmp_out)
            if out_size < 1024 or not has_video or out_dur is None or out_dur < min_dur:
                bad_output = True
                bad_detail = (
                    f"切出片段异常（bytes={out_size}, has_video={has_video}, "
                    f"duration={out_dur}, expected={expected_dur:.2f}s）"
                )
        if bad_output:
            detail = bad_detail or (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"ffmpeg 切分 W2 视频片段失败（exit={proc.returncode}）：{detail}")
        os.replace(tmp_out, out_video)
    except Exception:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass
        raise
    write_json_atomic(meta_fp, {**desired_meta, "output_sha256": sha256_file(out_video)})
    return out_video


_GUNFIRE_BLAST_RE = re.compile(
    r"(枪战|交火|开火|扫射|炮击|炮火|轰炸|空袭|爆破|爆炸|火海|弹雨|炸弹|炸毁|机枪扫射|炮弹|激战)"
)
_MARTIAL_ACTION_RE = re.compile(
    r"(武戏|打斗|搏斗|格斗|肉搏|追逐|追击|逃难|奔逃|冲锋|突袭|厮杀|翻滚|飞车|飙车|交手|剑斗|刀光|攀爬|混战|围攻|近战)"
)


def default_video_fps_advice(stage: str = "w2") -> dict[str, Any]:
    """Fallback AI Studio FPS advice when shot/dialogue telemetry is unavailable."""
    scene_type = "文戏/常规叙事" if stage == "w3" else "常规叙事"
    return {
        "scene_type": scene_type,
        "fps": 2,
        "label": f"{scene_type}，FPS 建议 2 帧",
        "detail": "视频设置填 2（纯文戏可设 1，武戏/枪战可设 3–4，勿设 24）；关闭 Agentic video understanding",
    }


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def recommend_video_fps(
    *,
    shots: Sequence[dict[str, Any]] = (),
    asr_lines: Sequence[dict[str, Any]] = (),
    segments: Sequence[dict[str, Any]] = (),
    stage: str = "w2",
    duration_sec: float | None = None,
) -> dict[str, Any]:
    """Classify clip pacing/content (offline, 0-LLM) and recommend an AI Studio video FPS (1-4)."""
    shot_list = [s for s in shots if isinstance(s, dict)]
    seg_list = [s for s in segments if isinstance(s, dict)]
    if not shot_list and not seg_list:
        return default_video_fps_advice(stage)

    durs: list[float] = []
    sims: list[float] = []
    for sh in shot_list:
        d = _finite_float(sh.get("duration") if sh.get("duration") is not None else sh.get("duration_sec"))
        if d is None or d <= 0:
            st, ed = _finite_float(sh.get("start_sec")), _finite_float(sh.get("end_sec"))
            if st is not None and ed is not None and ed > st:
                d = ed - st
        if d is not None and d > 0:
            durs.append(d)
        sim_pair = [
            v for v in (_finite_float(sh.get("hsv_sim_first_mid")), _finite_float(sh.get("hsv_sim_mid_last")))
            if v is not None
        ]
        if sim_pair:
            sims.append(min(sim_pair))

    dur = sum(durs)
    if dur <= 0 and seg_list:
        seg_durs = []
        for seg in seg_list:
            sd = _finite_float(seg.get("duration_sec") if seg.get("duration_sec") is not None else seg.get("duration"))
            if sd is None or sd <= 0:
                st, ed = _finite_float(seg.get("start_sec")), _finite_float(seg.get("end_sec"))
                if st is not None and ed is not None and ed > st:
                    sd = ed - st
            if sd is not None and sd > 0:
                seg_durs.append(sd)
        dur = sum(seg_durs)
    if dur <= 0:
        dur = _finite_float(duration_sec) or 0.0

    shots_count = len(durs)
    spm = (shots_count / (dur / 60.0)) if (shots_count > 0 and dur > 0) else 0.0
    short_ratio = (sum(1 for d in durs if d <= 3.5) / shots_count) if shots_count > 0 else 0.0
    vshort_ratio = (sum(1 for d in durs if d <= 2.0) / shots_count) if shots_count > 0 else 0.0
    min_sim = min(sims) if sims else 1.0
    avg_sim = (sum(sims) / len(sims)) if sims else 1.0
    low_sim_count = sum(1 for v in sims if v < 0.85)

    asr_chars = sum(
        len(re.sub(r"\s+", "", str(item.get("text") or "")))
        for item in asr_lines
        if isinstance(item, dict)
    )
    cps = (asr_chars / dur) if dur > 0 else 0.0
    has_spoken = any(bool(seg.get("has_spoken_dialogue")) for seg in seg_list)

    # Visual-action cues come ONLY from bible visual descriptions (never raw ASR speech,
    # because characters talking about weapons in a calm room are still 文戏).
    visual_bits: list[str] = []
    for seg in seg_list:
        for key in ("beat_summary_zh", "summary", "scene_name", "scene", "title", "action"):
            val = seg.get(key)
            if isinstance(val, str) and val.strip():
                visual_bits.append(val.strip())
    visual_text = " ".join(visual_bits)
    gunfire_hit = bool(_GUNFIRE_BLAST_RE.search(visual_text))
    action_hit = bool(_MARTIAL_ACTION_RE.search(visual_text))
    is_climax = any(bool(seg.get("is_climax")) for seg in seg_list)
    is_dialogue_rich = cps >= 1.0 or has_spoken

    if (
        spm >= 24.0
        or (spm >= 18.0 and vshort_ratio >= 0.45)
        or (gunfire_hit and (spm >= 12.0 or short_ratio >= 0.45 or min_sim < 0.80 or is_climax))
        or (action_hit and spm >= 18.0 and short_ratio >= 0.50)
    ):
        fps = 4
        scene_type = "枪战/爆破" if gunfire_hit else ("高密武戏/动作" if action_hit else "极密动作/枪战")
        trait = "极密快切" if spm >= 20.0 else "高密爆破/动作"
    elif (
        gunfire_hit
        or action_hit
        or (spm >= 12.0 and short_ratio >= 0.40)
        or min_sim < 0.72
        or (avg_sim < 0.90 and low_sim_count >= 1)
        or (is_climax and (spm >= 10.0 or short_ratio >= 0.35 or min_sim < 0.85))
    ):
        fps = 3
        if gunfire_hit:
            scene_type = "枪战/爆破"
            trait = "枪战/炮火场面"
        elif action_hit:
            scene_type = "武戏/动作"
            trait = "动作/打斗场面"
        elif min_sim < 0.72 or (avg_sim < 0.90 and low_sim_count >= 2):
            scene_type = "战火/动作穿插" if cps >= 1.2 else "武戏/爆破动作"
            trait = "画面剧变"
        else:
            scene_type = "武戏/快切动作"
            trait = "快切动作"
    elif (
        stage != "w3"
        and shots_count >= 1
        and spm <= 5.2
        and short_ratio == 0.0
        and min_sim >= 0.88
        and low_sim_count == 0
        and not is_climax
    ):
        fps = 1
        scene_type = "纯文戏" if is_dialogue_rich else "静态长镜/空镜"
        trait = "镜头平稳、对白密集" if is_dialogue_rich else "慢镜平稳"
    else:
        fps = 2
        scene_type = "文戏" if is_dialogue_rich else "常规叙事"
        trait = "对白为主" if is_dialogue_rich else "中速叙事"

    label = f"{scene_type}，FPS 建议 {fps} 帧"
    setting_tip = "留空或填 1" if fps == 1 else f"填 {fps}"
    summary_bits: list[str] = []
    if shots_count > 0 and dur > 0:
        summary_bits.append(f"{shots_count} 镜 / {dur:.1f}s")
    elif dur > 0:
        summary_bits.append(f"{dur:.1f}s")
    summary_bits.append(trait)
    detail = f"{' · '.join(summary_bits)}；视频设置{setting_tip}，关闭 Agentic video understanding，勿设 24"
    return {
        "scene_type": scene_type,
        "fps": fps,
        "label": label,
        "detail": detail,
        "metrics": {
            "shots_count": shots_count,
            "duration_sec": round(dur, 2),
            "shots_per_min": round(spm, 1),
            "short_ratio": round(short_ratio, 2),
            "min_hsv_sim": round(min_sim, 3),
            "chars_per_sec": round(cps, 2),
        },
    }


def infer_task_video_fps_advice(
    paths: EpisodePaths,
    *,
    task_id: str,
    stage: str,
    prompt_text: str = "",
    attachments: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Derive video FPS advice from episode artifacts when legacy handoffs omit it."""
    norm_stage = "w3" if str(stage).lower() == "w3" or str(task_id).startswith("w3.") else "w2"
    raw_shots = read_json(paths.analysis_dir / "物理切点清单.json", None)
    all_shots: list[dict[str, Any]] = []
    if raw_shots:
        try:
            all_shots = normalize_shots_list(raw_shots)
        except ValueError:
            all_shots = []
    shots_by_id = {str(s["shot_id"]): s for s in all_shots}
    asr_fp = _find_asr(paths)
    asr_json = read_json(asr_fp, {}) if asr_fp else {}

    matched_shots: list[dict[str, Any]] = []
    matched_segs: list[dict[str, Any]] = []

    if norm_stage == "w3":
        seg_ids: list[str] = []
        for att in attachments:
            if isinstance(att, dict) and att.get("kind") == "video":
                m = re.match(r"^(segment_\d+)\.", str(att.get("name") or ""))
                if m and m.group(1) not in seg_ids:
                    seg_ids.append(m.group(1))
        if not seg_ids and prompt_text:
            m_seg = re.search(r"精确覆盖段号：`\[([^\]]+)\]`", prompt_text)
            if m_seg:
                seg_ids = [s.strip() for s in m_seg.group(1).split(",") if s.strip()]
        bible = read_json(paths.work_dir / "episode_director_bible.json", {}) or {}
        if isinstance(bible, dict) and seg_ids:
            seg_map = {str(s.get("segment")): s for s in (bible.get("segments") or []) if isinstance(s, dict)}
            ms_by_seg: dict[str, dict[str, Any]] = {}
            for ms_item in (bible.get("micro_scenes") or []):
                if isinstance(ms_item, dict):
                    for sid in (ms_item.get("segments") or []):
                        ms_by_seg[str(sid)] = ms_item
            matched_segs = []
            for sid in seg_ids:
                if sid not in seg_map:
                    continue
                seg_copy = dict(seg_map[sid])
                parent_ms = ms_by_seg.get(sid)
                if isinstance(parent_ms, dict):
                    if parent_ms.get("title") and not seg_copy.get("title"):
                        seg_copy["title"] = parent_ms["title"]
                    if parent_ms.get("is_climax") and not seg_copy.get("is_climax"):
                        seg_copy["is_climax"] = bool(parent_ms["is_climax"])
                matched_segs.append(seg_copy)
            seen_sh: set[str] = set()
            for seg in matched_segs:
                for sh_id in (seg.get("shot_ids") or []):
                    key = str(sh_id)
                    if key in shots_by_id and key not in seen_sh:
                        seen_sh.add(key)
                        matched_shots.append(shots_by_id[key])
    else:
        shot_ids: list[str] = []
        if prompt_text:
            m_sh = re.search(r"本段负责物理镜头\*{0,2}：[^\n]*?：`([^`]+)`", prompt_text) or re.search(
                r"本段\s+`物理切点清单`\s+切片（`([^`]+)`）", prompt_text
            )
            if m_sh:
                shot_ids = [s.strip() for s in m_sh.group(1).split(",") if s.strip()]
        if shot_ids:
            matched_shots = [shots_by_id[sid] for sid in shot_ids if sid in shots_by_id]
        elif all_shots and task_id == "w2":
            matched_shots = all_shots

    if not matched_shots and not matched_segs:
        return default_video_fps_advice(norm_stage)

    starts = [
        v for v in (
            *(_finite_float(s.get("start_sec")) for s in matched_shots),
            *(_finite_float(s.get("start_sec")) for s in matched_segs),
        ) if v is not None
    ]
    ends = [
        v for v in (
            *(_finite_float(s.get("end_sec")) for s in matched_shots),
            *(_finite_float(s.get("end_sec")) for s in matched_segs),
        ) if v is not None
    ]
    asr_lines = (
        _extract_asr_window(asr_json, min(starts), max(ends), context_lines=0)["current"]
        if (starts and ends and max(ends) > min(starts))
        else []
    )
    return recommend_video_fps(
        shots=matched_shots,
        asr_lines=asr_lines,
        segments=matched_segs,
        stage=norm_stage,
    )


def _normalize_asr_entries(asr_json: Any) -> list[dict[str, Any]]:
    raw = asr_json.get("segments") if isinstance(asr_json, dict) else asr_json
    if not isinstance(raw, list):
        return []
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        start = item.get("start") if item.get("start") is not None else item.get("start_sec", 0.0)
        end = item.get("end") if item.get("end") is not None else item.get("end_sec", start)
        try:
            s_val, e_val = float(start), float(end)
        except (TypeError, ValueError):
            s_val, e_val = 0.0, 0.0
        entries.append({"start": round(s_val, 2), "end": round(e_val, 2), "text": text})
    entries.sort(key=lambda x: (x["start"], x["end"]))
    return entries


def _extract_asr_window(
    asr_json: Any,
    start_sec: float,
    end_sec: float,
    *,
    context_lines: int = 2,
) -> dict[str, list[dict[str, Any]]]:
    entries = _normalize_asr_entries(asr_json)
    if not entries:
        return {"prev": [], "current": [], "next": []}
    if end_sec <= start_sec:
        return {"prev": [], "current": entries, "next": []}
    prev_list: list[dict[str, Any]] = []
    curr_list: list[dict[str, Any]] = []
    next_list: list[dict[str, Any]] = []
    for e in entries:
        if e["end"] <= start_sec + 0.12:
            prev_list.append(e)
        elif e["start"] >= end_sec - 0.12:
            next_list.append(e)
        else:
            curr_list.append(e)
    return {
        "prev": prev_list[-context_lines:] if context_lines > 0 else [],
        "current": curr_list,
        "next": next_list[:context_lines] if context_lines > 0 else [],
    }


def _fmt_asr_lines(lines: list[dict[str, Any]], empty_label: str) -> list[str]:
    if not lines:
        return [f"  - {empty_label}"]
    return [f"  - `[{e['start']:.2f}s–{e['end']:.2f}s]` {e['text']}" for e in lines]


def _w2_rules_without_legacy_output(tpl_text: str) -> str:
    """Keep W2 rule sections (一 & 二) while removing the legacy 3-block output section to avoid conflicts."""
    marker = "\n## 三、"
    if marker in tpl_text:
        return tpl_text.split(marker, 1)[0].strip()
    return tpl_text.strip()


def build_w2_part_brief(
    paths: EpisodePaths,
    part: dict[str, Any],
    *,
    all_shots: list[dict[str, Any]],
    asr_json: Any,
    reg_json: dict[str, Any] | None = None,
    prior_state: dict[str, Any] | None = None,
) -> str:
    """Render standardized '当前部分介绍' (Current Part Brief) for a W2 video part."""
    idx = int(part["part_index"])
    total = int(part["part_total"])
    p_start = float(part["start_sec"])
    p_end = float(part["end_sec"])
    p_dur = float(part["duration_sec"])
    ep_total = float(part["episode_total_sec"])
    pos = str(part["position_label"])
    shot_ids = list(part["shot_ids"])
    pct_str = f"{(p_dur / ep_total * 100.0):.0f}%" if ep_total > 0 else "100%"
    shot_range = f"`{shot_ids[0]}` ~ `{shot_ids[-1]}`" if len(shot_ids) > 1 else f"`{shot_ids[0]}`"

    asr_win = _extract_asr_window(asr_json, p_start, p_end, context_lines=2)
    lines = [
        "## 当前部分介绍（请先通读，再结合本段上传视频执笔）",
        "",
        "### 1. 本部分片源与时间轴定位",
        f"- **分块进度**：第 **{idx} / {total}** 部分（{pos}）；**AI Studio 系统指令请保持空白**（本稿已全量自包含）。",
        f"- **本段覆盖区间**：`{p_start:.2f}s ~ {p_end:.2f}s`（本段 `{p_dur:.2f}s` / 全集 `{ep_total:.2f}s`，占比约 `{pct_str}`）。",
        f"- **本段负责物理镜头**：{shot_range}（共 `{len(shot_ids)}` / 全集 `{len(all_shots)}` 镜：`{', '.join(shot_ids)}`）。",
    ]
    ep_origin = float(part.get("episode_start_sec") or 0.0)
    if ep_origin > 0.5:
        ep_end = float(part.get("episode_end_sec") or (ep_origin + ep_total))
        lines.append(
            f"- **分集时间轴口径**：本集原片全局区间为 `{ep_origin:.2f}s ~ {ep_end:.2f}s`（净长 `{ep_total:.2f}s`）；"
            f"上传视频文件内部从 `0.00s` 起播（时长 `{p_dur:.2f}s`），对应原片全局 `{p_start:.2f}s ~ {p_end:.2f}s`。"
            f"**输出 JSON 中的 `start_sec` / `end_sec` 必须严格沿用下方物理切点与 cuts.csv 的全局秒数（`{p_start:.2f}s ~ {p_end:.2f}s`），严禁归零改写**。"
        )
    lines.append(
        "- **看片与生图合一铁律**：本窗直接观看上传的本段视频，同步完成本段导演规划，并**趁看着真实画面立刻为本段首次登场的角色与新时态场景写出完整 `stage_a_prompts.json` 5 槽英文生图词**（严禁脱离画面盲写）。"
    )
    if isinstance(reg_json, dict):
        title = reg_json.get("series_title") or ""
        sid = reg_json.get("style_id") or ""
        sname = reg_json.get("style_name") or ""
        wv = str(reg_json.get("worldview") or "").strip()
        lines.extend([
            "",
            "### 2. 全剧背景与视觉总定调（只读继承）",
            f"- **剧名与画风**：`{title}` · `{sid}` {sname}".strip(),
        ])
        if wv:
            lines.append(f"- **世界观与本集前情**：{wv}")

    lines.extend([
        "",
        "### 3. 剧情台词脉络（前情衔接 → 本段台词 → 后文承接）",
        "- **前段衔接台词**：",
        *_fmt_asr_lines(asr_win["prev"], "（本段为全集开头，无前序台词）" if idx == 1 else "（前段紧邻区间无语音台词）"),
        "- **本段台词全文（重点对应本段上传视频）**：",
        *_fmt_asr_lines(asr_win["current"], "（本段无语音台词，侧重纯动作/环境/音效描写）"),
        "- **后段承接台词（仅作上下文预知，严禁提前编入本段 `segments`）**：",
        *_fmt_asr_lines(asr_win["next"], "（本段为全集结尾，无后续台词）" if idx == total else "（后段紧邻区间无语音台词）"),
    ])

    if idx > 1 and isinstance(prior_state, dict):
        lines.extend([
            "",
            "### 4. 前序已锁定设定与滚动摘要（只读继承，替代 `/compact`）",
            f"- **已锁定画风（严禁修改）**：`{prior_state.get('style_id', '')}` {prior_state.get('style_name', '')}",
            f"- **已锁定英文画风母词（第 5 槽逐字复用）**：`{prior_state.get('visual_style_en', '')}`",
        ])
        summaries = prior_state.get("part_summaries") or []
        if summaries:
            lines.append("- **前序各段剧情与视觉衔接摘要**：")
            for item in summaries:
                lines.append(f"  - Part {item.get('part_index')} (`{item.get('range', '')}`): {item.get('summary', '')}")
        existing_chars = prior_state.get("existing_characters") or []
        lines.append("- **已建卡角色（旧角色直接复用，严禁重复建卡或重写 Stage A）**：")
        if existing_chars:
            for ch in existing_chars:
                lines.append(
                    f"  - `{ch.get('role_id', '')}_{ch.get('new_name', '')}`"
                    f"（原名 `{ch.get('original_name', '')}`；肖像 `{ch.get('portrait_ref', '')}`；主体 `{ch.get('subject_ref', '')}`）"
                )
        else:
            lines.append("  - （前序暂无建卡角色）")
        existing_scenes = prior_state.get("existing_scenes") or []
        lines.append("- **已建卡场景（同状态直接复用；仅同一地点出现昼夜/战损等新时态时增量建新卡并写 Stage A）**：")
        if existing_scenes:
            for sc in existing_scenes:
                lines.append(
                    f"  - `{sc.get('scene_id', '')}_{sc.get('scene_name', '')}`"
                    f"（state=`{sc.get('scene_state', '')}`；母图 `{sc.get('master_ref', '')}`）"
                )
        else:
            lines.append("  - （前序暂无建卡场景）")
        lines.append(
            "- **本段编号续接水位（严禁与前序撞号）**："
            f"下个段号 `{prior_state.get('next_segment_id', 'segment_01')}`、"
            f"下个微场次 `{prior_state.get('next_ms_id', 'ms_01')}`、"
            f"下个新角色 `{prior_state.get('next_role_id', '角色01')}`、"
            f"下个新场景 `{prior_state.get('next_scene_id', '场景01')}`。"
        )
    return "\n".join(lines) + "\n"


def _w2_single_block_schema_example(
    episode: str,
    *,
    include_part_summary: bool,
    incremental: bool,
    aspect_ratio: str = "16:9",
) -> str:
    if incremental:
        return (
            "## 本块唯一 JSON 输出结构（增量合流格式 · 单代码块）\n"
            "仅填写本段负责的 `micro_scenes` / `segments`，以及**本段首次登场的新角色、新时态场景及其 Stage A 生图单元**（若本段全部复用旧角色与旧场景，则对应数组/映射留空 `[]` / `{}`，严禁重复旧卡）：\n"
            "```json\n"
            "{\n"
            '  "part_summary_zh": "<2-3句本段剧情节拍、人物情绪与结尾画面状态摘要，供下一部分无缝衔接>",\n'
            '  "episode_director_bible.json": {\n'
            f'    "episode": "{episode}",\n'
            '    "characters": [],\n'
            '    "scenes": [],\n'
            '    "props_and_continuity_locks": [],\n'
            '    "micro_scenes": [\n'
            '      { "micro_scene_id": "ms_XX", "title": "...", "scene_name": "...", "segments": ["segment_XX"], "is_golden_15s": false, "is_climax": false }\n'
            '    ],\n'
            '    "segments": [\n'
            '      {\n'
            '        "segment": "segment_XX", "shot_ids": ["shot_XX"], "start_sec": 0.0, "end_sec": 6.0,\n'
            '        "duration_sec": 6.0, "gen_duration_sec": 7, "handles_sec": 1.0,\n'
            '        "video_model": "Omni Flash 1.2", "video_mode": "Ingredients", "need_tail_frame": false,\n'
            '        "scene_name": "<地点_时态>", "characters": ["角色XX_<新名>"], "has_spoken_dialogue": true, "beat_summary_zh": "..."\n'
            '      }\n'
            '    ]\n'
            '  },\n'
            '  "style_and_cast.json": {\n'
            f'    "episode": "{episode}",\n'
            '    "characters": {},\n'
            '    "scenes": {}\n'
            '  },\n'
            '  "stage_a_prompts.json": {\n'
            f'    "schema_version": "4.9", "episode": "{episode}", "author_agent": "aistudio-gemini", "author_run_id": "aistudio_w2_part",\n'
            '    "units": []\n'
            '  }\n'
            "}\n"
            "```\n"
            "### 新增实体必填字段规范（仅当本段出现首次登场新角色或新时态场景时适用；若无新增则保持 `[]` / `{}`）\n"
            "- `episode_director_bible.json.characters[]` 每项必填：`role_id`、`original_name`、`new_name`、`gender`、`age`、"
            f"`portrait_ref`（`分集/{episode}/人物/角色XX_<新名>_肖像.png`）、`subject_ref`（`分集/{episode}/人物/角色XX_<新名>_主体.png`）、"
            f"`appearance_lock_en`、`voice_ref_speech`（`分集/{episode}/声线/角色XX_<新名>_说话.wav`）、`voice_ref_inner`（`分集/{episode}/声线/角色XX_<新名>_心声.wav`）。\n"
            "- `episode_director_bible.json.scenes[]` 每项必填：`scene_id`、`scene_name`、`scene_state`、`master_ref`（`场景参考/场景XX_<地点_时态>_母图.png`）、`spatial_continuity_lock`。\n"
            "- `style_and_cast.json.characters[\"角色XX_<新名>\"]` 必填：`role_id`、`original_name`、`new_name`、`gender`、`age`、`portrait_path`、`subject_path`、`appearance_zh`、`appearance_en`。\n"
            "- `style_and_cast.json.scenes[\"场景XX_<地点_时态>\"]` 必填：`scene_id`、`scene_name`、`scene_state`、`master_path`、`description_zh`、`description_en`。\n"
            "- **`stage_a_prompts.json.units[]` 每项必填键**（新角色须同时产出 `character_portrait` Wave 1 与 `character_subject` Wave 2；新场景须产出 `scene` Wave 1）：\n"
            f"  - 顶层键：`unit_id`、`type`（`\"character_portrait\"` | `\"character_subject\"` | `\"scene\"`）、`wave`（`1` 或 `2`）、`wave_label`（`\"Wave 1\"` 或 `\"Wave 2\"`）、`target_path`、`aspect_ratio`（`\"{aspect_ratio}\"`）、`exact_person_count`（角色 `1` / 场景 `0`）、`image_refs`（Wave 1 为 `[]`，Wave 2 角色主体仅填对应 `_肖像.png` 路径）；\n"
            "  - `visual_spec` 对象**必须严格包含以下 5 个英文键名（严禁自造键名）**：`camera_and_horizon`（字符串）、`spatial_layers`（对象，含 `foreground` / `midground` / `background`）、`lighting_vector`（字符串）、`exact_person_count`（整数 `1` 或 `0`）、`subjects_inventory`（数组，场景为 `[]`，角色含 `identity_or_garment` / `grid_pos` / `torso_angle` / `left_hand` / `right_hand` / `gaze_target`），可附 `ref_roles`；\n"
            "  - `image_prompt` 纯英文 5 槽字符串，**必须包含 `1)`、`2)`、`3)`、`4)`、`5)` 五个槽位编号**，且第 5 槽内嵌完整 `visual_style_en` 与零水印句。\n"
        )
    summary_line = (
        '  "part_summary_zh": "<2-3句本段剧情节拍、人物情绪与结尾画面状态摘要，供下一部分无缝衔接>",\n'
        if include_part_summary
        else ""
    )
    return (
        "## 本块唯一 JSON 输出结构（单代码块包含全部键，严禁拆成多个代码块）\n"
        "```json\n"
        "{\n"
        f"{summary_line}"
        '  "episode_director_bible.json": {\n'
        f'    "schema": "episode_director_bible_v49", "episode": "{episode}", "episode_title": "<中文标题>",\n'
        '    "source_range_sec": "0-<总时长>s", "flow_tier": "paid", "p4_profile": "anime_1k", "target_fps": 24,\n'
        '    "era_and_setting": { "era": "...", "location": "...", "time_of_day": "...", "atmosphere": "..." },\n'
        '    "story_synopsis_three_act": { "act1_setup": "...", "act2_turn": "...", "act3_hook": "..." },\n'
        '    "visual_style_constitution": {\n'
        '      "style_id": "SXXX", "style_name": "...", "is_2d_anime": true,\n'
        '      "style_prompt_zh": "...", "visual_style_en": "<完整英文画风母词+零水印干净度>"\n'
        '    },\n'
        '    "lighting_and_color_bible": {\n'
        '      "key_light": "...", "fill_and_shadow": "...", "color_anchors": ["..."], "forbidden_elements": ["..."]\n'
        '    },\n'
        '    "characters": [\n'
        '      {\n'
        '        "role_id": "角色01", "original_name": "...", "new_name": "...", "gender": "female|male", "age": 20,\n'
        f'        "portrait_ref": "分集/{episode}/人物/角色01_<新名>_肖像.png",\n'
        f'        "subject_ref": "分集/{episode}/人物/角色01_<新名>_主体.png",\n'
        '        "appearance_lock_en": "<差异化骨相、发型、瞳色、服饰全英文锚点>",\n'
        f'        "voice_ref_speech": "分集/{episode}/声线/角色01_<新名>_说话.wav",\n'
        f'        "voice_ref_inner": "分集/{episode}/声线/角色01_<新名>_心声.wav"\n'
        '      }\n'
        '    ],\n'
        '    "scenes": [\n'
        '      {\n'
        '        "scene_id": "场景01", "scene_name": "<地点_时态>", "scene_state": "normal|damaged|night",\n'
        '        "master_ref": "场景参考/场景01_<地点_时态>_母图.png", "spatial_continuity_lock": "..."\n'
        '      }\n'
        '    ],\n'
        '    "props_and_continuity_locks": ["..."],\n'
        '    "routing_policy": {\n'
        '      "flow_tier": "paid", "sunset_cutoff_date": "2026-12-05",\n'
        '      "retired_models_banned": ["Veo 3.1 Quality", "Veo 3.1 Fast", "Omni Flash 1.1"],\n'
        '      "long_term_main_models": ["Omni Flash 1.2", "Veo 3.1 Lite", "Seedance 2.0"],\n'
        '      "rationale": "<逐段路由理由>"\n'
        '    },\n'
        '    "micro_scenes": [\n'
        '      { "micro_scene_id": "ms_01", "title": "...", "scene_name": "...", "segments": ["segment_01"], "is_golden_15s": true, "is_climax": false }\n'
        '    ],\n'
        '    "segments": [\n'
        '      {\n'
        '        "segment": "segment_01", "shot_ids": ["shot_01"], "start_sec": 0.0, "end_sec": 6.0,\n'
        '        "duration_sec": 6.0, "gen_duration_sec": 7, "handles_sec": 1.0,\n'
        '        "video_model": "Omni Flash 1.2", "video_mode": "Ingredients", "need_tail_frame": false,\n'
        '        "scene_name": "<地点_时态>", "characters": ["角色01_<新名>"], "has_spoken_dialogue": true, "beat_summary_zh": "..."\n'
        '      }\n'
        '    ]\n'
        '  },\n'
        '  "style_and_cast.json": {\n'
        f'    "episode": "{episode}", "style_id": "SXXX", "is_2d_anime": true, "p4_profile": "anime_1k",\n'
        '    "style_name": "...", "style_prompt_zh": "...", "visual_style_en": "...",\n'
        '    "visual_genes": { "笔": "...", "光": "...", "色": "...", "质": "...", "镜": "..." }, "palette": ["#XXXXXX"],\n'
        '    "cleanliness_constraints": ["严禁水印/Logo/字幕残留", "场景母图 STRICTLY 0 PERSON(S) 与净空三禁"],\n'
        '    "characters": { "角色01_<新名>": { "role_id": "角色01", "original_name": "...", "new_name": "...", "gender": "...", "age": 20, "portrait_path": "...", "subject_path": "...", "appearance_zh": "...", "appearance_en": "..." } },\n'
        '    "scenes": { "场景01_<地点_时态>": { "scene_id": "场景01", "scene_name": "...", "scene_state": "...", "master_path": "...", "description_zh": "...", "description_en": "..." } }\n'
        '  },\n'
        '  "stage_a_prompts.json": {\n'
        f'    "schema_version": "4.9", "episode": "{episode}", "author_agent": "aistudio-gemini", "author_run_id": "aistudio_w2_run01",\n'
        '    "units": [\n'
        '      {\n'
        '        "unit_id": "角色01_<新名>_肖像", "type": "character_portrait", "wave": 1, "wave_label": "Wave 1",\n'
        f'        "target_path": "分集/{episode}/人物/角色01_<新名>_肖像.png", "aspect_ratio": "{aspect_ratio}", "exact_person_count": 1, "image_refs": [],\n'
        '        "visual_spec": {\n'
        '          "ref_roles": [], "camera_and_horizon": "...",\n'
        '          "spatial_layers": { "foreground": "...", "midground": "...", "background": "100% solid pure #FFFFFF white backdrop" },\n'
        '          "lighting_vector": "...", "exact_person_count": 1,\n'
        '          "subjects_inventory": [{ "identity_or_garment": "...", "grid_pos": "...", "torso_angle": "...", "left_hand": "...", "right_hand": "...", "gaze_target": "..." }]\n'
        '        },\n'
        '        "image_prompt": "1) Reference Mapping & Format: ... 2) Camera & Horizon: ... 3) Subject Identity, Bone Structure & Pose: ... 4) Spatial Layers & Cleanliness: ... 5) Lighting & Style: <完整英文画风母词 + Clean crisp rendering... Strictly no watermarks...>"\n'
        '      }\n'
        '    ]\n'
        '  }\n'
        "}\n"
        "```\n"
    )


def pack_w2_part(
    paths: EpisodePaths,
    part: dict[str, Any],
    *,
    all_shots: list[dict[str, Any]],
    asr_json: Any,
    reg_json: dict[str, Any] | None = None,
    prior_state: dict[str, Any] | None = None,
    video_path: Path,
    locked_cuts=None,
) -> dict[str, Any]:
    """Pack one W2 video part (watching video + Stage A writing kept together) with Current Part Brief."""
    idx = int(part["part_index"])
    total = int(part["part_total"])
    incremental = total > 1 and idx > 1
    part_shots = part["shots"]
    shot_ids = list(part["shot_ids"])
    shot_list_str = ", ".join(shot_ids)

    target_ar = resolve_project_aspect_ratio(paths, reg_json=reg_json)
    ar_guidance = build_aspect_ratio_framing_guidance(target_ar, for_audit=False)
    tpl_rules = _w2_rules_without_legacy_output(_read_text(_TPL_W2))
    brief = build_w2_part_brief(
        paths, part, all_shots=all_shots, asr_json=asr_json, reg_json=reg_json, prior_state=prior_state,
    )
    schema_block = _w2_single_block_schema_example(
        paths.episode, include_part_summary=(total > 1), incremental=incremental, aspect_ratio=target_ar,
    )
    top_keys = (
        ["part_summary_zh", "episode_director_bible.json", "style_and_cast.json", "stage_a_prompts.json"]
        if total > 1
        else ["episode_director_bible.json", "style_and_cast.json", "stage_a_prompts.json"]
    )
    extra_checks = [
        f"三份子对象的 `episode` 必须精确等于 `{paths.episode}`。",
        ar_guidance,
        f"本段 `episode_director_bible.json.segments` 必须 100% 精确覆盖本段物理镜头：`[{shot_list_str}]`（不得漏镜、不得越界写其他分段镜头）。",
        "凡路由至 `Veo 3.1 Lite` 的段，`gen_duration_sec` 仅限离散档位 `4` / `6` / `8`（严禁 `3/5/7/>8`），且 `4s`/`6s` 档位严禁 `video_mode: \"Ingredients\"` 或挂载具名角色卡（须 `video_mode: \"Frames\"` 且 `characters: []`；需要角色/对话/Ingredients/其他时长一律用 `Omni Flash 1.2`）。",
        "严禁在模型路由和生成提示词使用停服模型（`Veo 3.1 Quality` / `Veo 3.1 Fast` / `Omni Flash 1.1`）；`retired_models_banned` 字段用于登记禁用名单。",
        "凡 `handles_sec > 0` 的段，`need_tail_frame` 必须为 `false`（两者严格互斥）。",
        "所有 `stage_a_prompts.json.units` 须使用纯英文 5 槽 `image_prompt`（第 5 槽含完整 `visual_style_en` 与零水印句），并精确复用 `style_and_cast.json` 路径；严禁公众人物真名泄露与占位符；防风控误杀：严禁 `<18` 岁年龄词（如 `17-year-old`）及 `teenage girl` / `underage` / `high school girl` / `childlike`，统一改用 `young noblewoman` / `petite young woman` / `youthful anime woman`。",
    ]
    if incremental:
        extra_checks.extend([
            "本段为增量分块：`characters`、`scenes`、`stage_a_prompts.json.units` 仅填本段首次出现的新角色（肖像+主体）与新场景/新时态场景（母图）；全员均为前序旧角色旧场景时留空 `[]` / `{}`。",
            "本段 `segment` / `micro_scene_id` / `role_id` / `scene_id` 必须紧接上方「编号续接水位」，严禁与前序撞号。",
        ])
    else:
        extra_checks.append(
            "为 `style_and_cast.json` 中的每位角色产出 `character_portrait`（Wave 1，`image_refs: []`）与 `character_subject`（Wave 2，`image_refs` 精确引用该角色肖像路径）；为每个场景产出 `scene`（Wave 1，`image_refs: []`，`STRICTLY 0 PERSON(S)`）。"
        )
    scope_note = (
        f"本块为 P1-W2 视频切分第 {idx}/{total} 部分（`{part['start_sec']:.2f}s ~ {part['end_sec']:.2f}s`，镜头 `[{shot_list_str}]`），"
        "边看本段视频边同步完成本段导演圣经、角色场景表与本段新增母图的 Stage A 英文生图词。"
    )
    contract = build_strict_output_contract(scope_note=scope_note, top_keys=top_keys, extra_checks=extra_checks)

    rows = in_part_cuts(cut_rows(cuts_path(paths)) if locked_cuts is None else locked_cuts, part)
    cut_lock = ("\n\n### 既有 cuts.csv 段界（只读，保留段号、顺序和起止秒）\n\n"
                + json.dumps([{k: row[k] for k in ("segment", "start_sec", "end_sec")} for row in rows], ensure_ascii=False)) if rows else ""
    asr_win = _extract_asr_window(asr_json, float(part["start_sec"]), float(part["end_sec"]), context_lines=2)
    sections = [
        f"# P1-W2 看片定调与 Stage A 生图词（第 {idx}/{total} 部分 · {part['position_label']}）— {paths.episode}",
        "",
        brief.strip() + cut_lock,
        "",
        "---",
        tpl_rules,
        "",
        "---",
        schema_block.strip(),
        "",
        "---",
        "## 附：本部分只读切点与台词数据",
        f"### 本段 `物理切点清单` 切片（`{shot_list_str}`）",
        "```json",
        json.dumps(part_shots, ensure_ascii=False, indent=2),
        "```",
        "### 本段与前后衔接 ASR 台词",
        "```json",
        json.dumps(asr_win, ensure_ascii=False, indent=2),
        "```",
    ]
    if reg_json is not None and not incremental:
        sections.extend([
            "### `全剧世界观与角色注册表.json`",
            "```json",
            json.dumps(reg_json, ensure_ascii=False, indent=2),
            "```",
        ])
    sections.append(contract)

    # Episode-wide byte-identical prefix for Gemini 4 implicit prefix caching (system_instruction).
    # Both schema references depend only on the episode, never on this part's state.
    w2_cache_prefix_parts = [
        f"# P1-W2 全集公共写词规范与输出 Schema（系统级只读前缀 · {paths.episode}）",
        "",
        "## 本集目标画幅与构图硬锁",
        ar_guidance,
        "",
        tpl_rules,
        "",
        "---",
        "## 全集共享静态 JSON Schema 参考（只读）",
        "以下两套 Schema 为全集公共参考；仅按当前用户指令指定的一套输出，不要同时输出两套。",
        "### Part 1 全量 Schema",
        _w2_single_block_schema_example(paths.episode, incremental=False, include_part_summary=True, aspect_ratio=target_ar).strip(),
        "",
        "### Part 2+ 增量 Schema",
        _w2_single_block_schema_example(paths.episode, incremental=True, include_part_summary=True, aspect_ratio=target_ar).strip(),
        "",
        "`part_summary_zh` 是否必填由当前用户指令决定；单部分任务不输出该字段。",
    ]
    if reg_json is not None:
        w2_cache_prefix_parts.extend([
            "",
            "---",
            "## 附：`全剧世界观与角色注册表.json`（全集共享只读）",
            "```json",
            json.dumps(reg_json, ensure_ascii=False, indent=2),
            "```",
        ])
    w2_cache_prefix_text = "\n".join(w2_cache_prefix_parts) + "\n"

    w2_dynamic_parts = [
        f"# P1-W2 看片定调与 Stage A 生图词（第 {idx}/{total} 部分 · {part['position_label']}）— {paths.episode}",
        "",
        "（全套 P1-W2 写词宪法与世界观注册表已置于系统指令中，请严格逐条遵守。）",
        "",
        brief.strip() + cut_lock,
        "",
        "---",
        "本部分使用系统指令中已定义的「"
        + ("Part 2+ 增量 Schema" if incremental else "Part 1 全量 Schema")
        + "」；"
        + ("`part_summary_zh` 必填。" if total > 1 else "本任务仅一部分，不输出 `part_summary_zh`。"),
        "",
        "---",
        "## 附：本部分只读切点与台词数据",
        f"### 本段 `物理切点清单` 切片（`{shot_list_str}`）",
        "```json",
        json.dumps(part_shots, ensure_ascii=False, indent=2),
        "```",
        "### 本段与前后衔接 ASR 台词",
        "```json",
        json.dumps(asr_win, ensure_ascii=False, indent=2),
        "```",
        contract,
    ]
    w2_dynamic_prompt_text = "\n".join(w2_dynamic_parts) + "\n"

    out_dir = paths.handoff_dir / "w2"
    stem = f"w2_part{idx:02d}of{total:02d}"
    pack_md = write_text_atomic(out_dir / f"{stem}_pack.md", "\n".join(sections) + "\n")
    video_fps_advice = recommend_video_fps(
        shots=part_shots,
        asr_lines=asr_win["current"],
        stage="w2",
        duration_sec=float(part.get("duration_sec") or 0.0),
    )
    manifest = {
        "episode": paths.episode,
        "stage": "P1-W2-PART",
        "target_aspect_ratio": target_ar,
        "part_index": idx,
        "part_total": total,
        "shot_ids": shot_ids,
        "start_sec": part["start_sec"],
        "end_sec": part["end_sec"],
        "pack_md": str(pack_md),
        "video_path": str(video_path),
        "video_fps_advice": video_fps_advice,
        "files_to_upload": [{"role": "source_video", "path": str(video_path), "exists": Path(video_path).is_file()}],
        "expected_keys": top_keys,
    }
    manifest_fp = write_json_atomic(out_dir / f"{stem}_upload_list.json", manifest)
    return {
        "stage": "pack-w2-part",
        "part_index": idx,
        "part_total": total,
        "pack_md": str(pack_md),
        "upload_list": str(manifest_fp),
        "video_path": str(video_path),
        "video_fps_advice": video_fps_advice,
        "cache_prefix_text": w2_cache_prefix_text,
        "dynamic_prompt_text": w2_dynamic_prompt_text,
    }


def build_w3_part_brief(
    paths: EpisodePaths,
    bible: dict[str, Any],
    ms: dict[str, Any],
    selected_ids: list[str],
    *,
    chunk_index: int,
    chunk_total: int,
    asr_json: Any = None,
    prior_chunk_summary: dict[str, Any] | None = None,
    target_aspect_ratio: str | None = None,
) -> str:
    """Render standardized '当前部分介绍' (Current Part Brief) for a W3 micro-scene chunk."""
    ms_id = str(ms.get("micro_scene_id") or ms.get("id") or "")
    ms_title = str(ms.get("title") or "").strip()
    chunk_label = f"第 {chunk_index}/{chunk_total} 块" if chunk_total > 1 else "整场单块"
    all_segs = [s for s in (bible.get("segments") or []) if isinstance(s, dict)]
    seg_index_map = {str(s.get("segment")): i for i, s in enumerate(all_segs)}
    sel_indices = [seg_index_map[sid] for sid in selected_ids if sid in seg_index_map]
    sel_objs = [all_segs[i] for i in sel_indices]

    starts = [float(s["start_sec"]) for s in sel_objs if isinstance(s.get("start_sec"), (int, float))]
    ends = [float(s["end_sec"]) for s in sel_objs if isinstance(s.get("end_sec"), (int, float))]
    c_start = min(starts) if starts else 0.0
    c_end = max(ends) if ends else c_start
    prev_seg = all_segs[sel_indices[0] - 1] if sel_indices and sel_indices[0] > 0 else None
    next_seg = all_segs[sel_indices[-1] + 1] if sel_indices and sel_indices[-1] + 1 < len(all_segs) else None

    scenes_used = sorted({str(s.get("scene_name") or s.get("scene") or "") for s in sel_objs if s.get("scene_name") or s.get("scene")})
    chars_used: list[str] = []
    for s in sel_objs:
        for ch in (s.get("characters") or s.get("characters_in_shot") or []):
            ch_s = str(ch)
            if ch_s and ch_s not in chars_used:
                chars_used.append(ch_s)
    flags = []
    if ms.get("is_golden_15s"):
        flags.append("黄金15秒刀刃块")
    if ms.get("is_climax"):
        flags.append("高潮刀刃块")
    flag_str = " / ".join(flags) if flags else "常规场次"

    ar_label = target_aspect_ratio or resolve_project_aspect_ratio(paths, bible=bible)
    lines = [
        "## 当前部分介绍（请先通读，再结合本块视频与净参考帧执笔）",
        "",
        "### 1. 本块微场次与时间轴定位",
        f"- **微场次与分块**：`{ms_id}`（{ms_title or '未命名微场次'}）· **{chunk_label}**（{flag_str}）；**AI Studio 系统指令请保持空白**。",
        f"- **目标画幅**：`{ar_label}`（按剧情重构图；若原片为横屏且目标为竖屏，严禁机械居中裁剪，亦严禁写回 `16:9`）。",
        f"- **本块负责段号**：`{', '.join(selected_ids)}`（覆盖时间 `{c_start:.2f}s ~ {c_end:.2f}s`，全集共 `{len(all_segs)}` 段）。",
        f"- **涉及场景与在场角色**：场景 `{', '.join(scenes_used) or '见圣经'}`；具名建卡角色 `{', '.join(chars_used) or '无（0人空镜或纯无名群演）'}`。",
    ]

    syn = bible.get("story_synopsis_three_act")
    if isinstance(syn, dict) and any(syn.values()):
        lines.extend([
            "",
            "### 2. 全集三幕脉络（防止只见局部丢全局）",
            f"- **起**：{syn.get('act1_setup', '')}",
            f"- **承转**：{syn.get('act2_turn', '')}",
            f"- **合/钩子**：{syn.get('act3_hook', '')}",
        ])

    lines.extend(["", "### 3. 前后衔接与本块逐段节拍"])
    if prior_chunk_summary:
        lines.append(
            f"- **上一块已落盘衔接（`{prior_chunk_summary.get('last_segment', '')}`）**："
            f"场景 `{prior_chunk_summary.get('scene', '')}`；尾段情绪/台词：{prior_chunk_summary.get('last_dialogue', '无台词')}；"
            f"画面状态：{prior_chunk_summary.get('visual_tail', '')}"
        )
    elif prev_seg is not None:
        lines.append(
            f"- **上一段衔接（`{prev_seg.get('segment', '')}`）**：{prev_seg.get('beat_summary_zh', '见前段')}"
        )
    else:
        lines.append("- **上一段衔接**：（本块为全集开场第一段）")

    lines.append("- **本块逐段节拍（必须逐段落实）**：")
    for s in sel_objs:
        lines.append(
            f"  - `{s.get('segment')}` (`{s.get('start_sec', '?')}s–{s.get('end_sec', '?')}s`, "
            f"`{s.get('video_model', '')}`, handles=`{s.get('handles_sec', 0)}s`, tail=`{s.get('need_tail_frame', False)}`): "
            f"{s.get('beat_summary_zh', '')}"
        )

    if asr_json is not None and c_end > c_start:
        asr_win = _extract_asr_window(asr_json, c_start, c_end, context_lines=1)
        lines.append("- **本块时间区间原片 ASR 台词参考**：")
        lines.extend(_fmt_asr_lines(asr_win["current"], "（本块区间无语音台词）"))

    if next_seg is not None:
        lines.append(
            f"- **下一段承接预告（仅作衔接参考，严禁提前写入本块）**：`{next_seg.get('segment', '')}` — {next_seg.get('beat_summary_zh', '')}"
        )
    else:
        lines.append("- **下一段承接预告**：（本块为全集尾声）")

    return "\n".join(lines) + "\n"


def pack_w3_chunk(
    paths: EpisodePaths,
    ms_id: str,
    segment_ids: list[str] | None = None,
    *,
    chunk_index: int = 1,
    chunk_total: int = 1,
    prior_chunk_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pack a single W3 micro-scene or a bounded segment sub-chunk for web AI Studio."""
    bible = read_json(paths.work_dir / "episode_director_bible.json")
    style_cast = read_json(paths.work_dir / "style_and_cast.json")
    if not isinstance(bible, dict) or not isinstance(style_cast, dict):
        raise FileNotFoundError("缺少 episode_director_bible.json 或 style_and_cast.json，请先完成 P1-W2")
    ms_list = bible.get("micro_scenes")
    if not isinstance(ms_list, list) or not ms_list:
        raise ValueError("episode_director_bible.json 中 micro_scenes 为空")
    ms = next(
        (m for idx, m in enumerate(ms_list, start=1)
         if isinstance(m, dict) and str(m.get("micro_scene_id") or m.get("id") or f"ms_{idx:02d}") == ms_id),
        None,
    )
    if ms is None:
        raise ValueError(f"episode_director_bible.json 中未找到微场次 {ms_id}")

    by_key, char_order = _char_lookup(style_cast, bible)
    tpl_text = _read_text(_TPL_W3)
    segs_by_id = {str(s.get("segment")): s for s in (bible.get("segments") or []) if isinstance(s, dict)}
    all_seg_ids = [str(s) for s in (ms.get("segments") or [])]
    selected_ids = list(all_seg_ids) if segment_ids is None else [s for s in all_seg_ids if s in set(segment_ids)]
    if not selected_ids or (segment_ids is not None and (len(selected_ids) != len(segment_ids) or set(selected_ids) != set(segment_ids))):
        raise ValueError(f"{ms_id} 分块段号为空：{segment_ids}")
    seg_objs = [segs_by_id[s] for s in selected_ids if s in segs_by_id]
    shot_ids = {str(sh) for s in seg_objs for sh in (s.get("shot_ids") or [])}
    cuts_rows = _read_cuts_rows(paths, set(selected_ids))
    asr_fp = _find_asr(paths)
    asr_json = read_json(asr_fp, {}) if asr_fp else {}
    seg_videos = [
        paths.delivery_dir / "原视频段落" / f"{sid}.mp4"
        for sid in selected_ids
        if (paths.delivery_dir / "原视频段落" / f"{sid}.mp4").is_file()
    ]
    clean_frames, aliases = clean_frame_sources(paths.analysis_dir / "ref_clean_frames", segments=seg_objs,
                                               segment_ids=selected_ids, shot_ids=shot_ids)

    scene_whitelist: list[str] = []
    sc_scenes = style_cast.get("scenes")
    scene_items = sc_scenes.values() if isinstance(sc_scenes, dict) and sc_scenes else (bible.get("scenes") or [])
    for sc in scene_items:
        if isinstance(sc, dict):
            mp = sc.get("master_path") or sc.get("master_ref")
            if mp:
                scene_whitelist.append(str(mp).replace("\\", "/"))

    char_single_wl: list[str] = []
    for k in char_order:
        info = by_key[k]
        for pk in ("portrait_path", "subject_path", "portrait_ref", "subject_ref"):
            if info.get(pk):
                p = str(info[pk]).replace("\\", "/")
                if p not in char_single_wl:
                    char_single_wl.append(p)

    composite_wl: list[str] = []
    for s in seg_objs:
        raw_chars = s.get("characters_in_shot") if isinstance(s.get("characters_in_shot"), list) else (s.get("characters") or [])
        for cp in _multi_char_composite_paths(paths.episode, list(raw_chars), by_key, char_order):
            if cp not in composite_wl:
                composite_wl.append(cp)

    m_num = re.search(r"(\d+)$", ms_id)
    target_name = f"scene_prompts_s{m_num.group(1)}.json" if m_num else f"{ms_id}.json"
    whitelist_obj = {
        "image1_ref_clean_frames": [_rel_to_proj(paths, f) for f in clean_frames],
        "image1_legal_aliases": [_rel_to_proj(paths, f) for f in aliases if f not in clean_frames],
        "image2_scene_masters": sorted(set(scene_whitelist)),
        "image3_single_characters": char_single_wl,
        "image3_multi_char_composites": composite_wl,
    }
    target_ar = resolve_project_aspect_ratio(paths, bible=bible, style_cast=style_cast)
    ar_guidance = build_aspect_ratio_framing_guidance(target_ar, for_audit=False)
    bible_excerpt = {
        "episode": paths.episode,
        "episode_title": bible.get("episode_title"),
        "target_aspect_ratio": target_ar,
        "flow_tier": bible.get("flow_tier", "paid"),
        "p4_profile": bible.get("p4_profile", style_cast.get("p4_profile")),
        "visual_style_en": style_cast.get("visual_style_en") or (bible.get("visual_style_constitution") or {}).get("visual_style_en"),
        "lighting_and_color_bible": bible.get("lighting_and_color_bible"),
        "routing_policy": bible.get("routing_policy"),
        "characters": style_cast.get("characters") or bible.get("characters"),
        "micro_scene": {**ms, "segments": selected_ids},
        "segments": seg_objs,
    }

    chunk_label = f"分块 {chunk_index}/{chunk_total}" if chunk_total > 1 else "整场单块"
    seg_list_str = ", ".join(selected_ids)
    brief = build_w3_part_brief(
        paths, bible, ms, selected_ids,
        chunk_index=chunk_index, chunk_total=chunk_total,
        asr_json=asr_json, prior_chunk_summary=prior_chunk_summary,
        target_aspect_ratio=target_ar,
    )
    contract = build_strict_output_contract(
        scope_note=f"本块为 `{ms_id}` {chunk_label}，**仅输出且精确覆盖段号：`[{seg_list_str}]`**（严禁多写本块以外的段号，也严禁输出 `stage_a_units`）。",
        extra_checks=[
            f"`episode` 必须等于 `{paths.episode}`，`micro_scene_id` 必须等于 `{ms_id}`。",
            ar_guidance,
            "每段必须逐项继承圣经锁定的 `shot_ids`、`handles_sec`、`need_tail_frame`（以及同镜链的 `parent_shot_id`、`chain_from_prev`、`lock_end_frame`）；普通独立镜头有 `handles_sec > 0` 时 `video_assets.end_frame` 必须为 `null`，但同镜连续长镜（`chain_from_prev=true` 或 `lock_end_frame=true` 且 `handles_sec <= 1.0`）允许保留 `need_tail_frame=true` 与 `video_assets.end_frame` 以锁定首尾帧防跳帧。",
            "同镜/同场防跳帧硬锁：凡属同一连续长镜（`chain_from_prev=true` 或共享同一 `parent_shot_id`），① 续段首帧必须标记 `reuse_prev_end: true`（零成本字节级复用前段已定稿尾帧，禁止从空场景母图独立重画首帧）并确保前段 `need_tail_frame: true`；② 静态固定机位长镜须通过 `camera_anchor_unit_id` 锁定全镜唯一 9:16 机位锚点帧（星形编辑，最大跳数=1），各尾帧与转场帧直接锚定该成帧修改动作而不重绘背景；③ 同一 `parent_shot_id` 且同卡司段严禁在 `_主体.png` 与 `_肖像.png` 间混切。",
            "所有 `image_refs` 路径必须逐字复制上方 3 槽白名单（`Image 1` 净参考、`Image 2` 场景母图或同段首帧/同镜锚点帧、`Image 3` 按本段圣经 `characters` 具名建卡角色数决定而非总群演数：`characters` 为 `[]` 时不论是否含无名群演均省略 `Image 3` 仅保留 2 项，`characters` 仅 1 人时即使含群演也只绑该角色单人卡，`characters` ≥ 2 人时绑 `image3_multi_char_composites` 合集卡；`exact_person_count` 始终如实填写画面实际总人数）。",
            "`image_prompt` 必须为纯英文 5 槽结构，第 5 槽完整含 `visual_style_en` 与零水印句；禁停服模型、禁 `Hold posture`、禁真实公众人物姓名；防风控误杀：严禁 `<18` 岁数字及 `teenage girl` / `underage` / `high school girl` / `childlike`，改用 `young noblewoman` / `petite young woman` / `youthful anime woman`。",
        ],
    )
    md_lines = [
        f"# P1-W3 AI Studio 微场次投喂包 — {paths.episode} / {ms_id}（{chunk_label}）",
        "",
        brief.strip(),
        "",
        "---",
        tpl_text.strip(),
        "",
        "---",
        "## 附：本块 V4.9 强命名 3 槽路径白名单（仅允许逐字复用）",
        "```json",
        json.dumps(whitelist_obj, ensure_ascii=False, indent=2),
        "```",
        "## 附：本块圣经锁与分镜定义",
        "```json",
        json.dumps(bible_excerpt, ensure_ascii=False, indent=2),
        "```",
    ]
    if cuts_rows:
        md_lines.extend([
            "## 附：本块 `cuts.csv` 切片",
            "```json",
            json.dumps(cuts_rows, ensure_ascii=False, indent=2),
            "```",
        ])
    md_lines.append(contract)

    # Episode-wide byte-identical prefix across all W3 micro-scenes for Gemini 4 implicit caching.
    w3_shared_bible = {
        "episode": paths.episode,
        "episode_title": bible.get("episode_title"),
        "target_aspect_ratio": target_ar,
        "flow_tier": bible.get("flow_tier", "paid"),
        "p4_profile": bible.get("p4_profile", style_cast.get("p4_profile")),
        "visual_style_en": style_cast.get("visual_style_en") or (bible.get("visual_style_constitution") or {}).get("visual_style_en"),
        "lighting_and_color_bible": bible.get("lighting_and_color_bible"),
        "routing_policy": bible.get("routing_policy"),
        "characters": style_cast.get("characters") or bible.get("characters"),
    }
    w3_shared_whitelist = {
        "image2_scene_masters": sorted(set(scene_whitelist)),
        "image3_single_characters": char_single_wl,
    }
    w3_cache_prefix_text = "\n".join([
        f"# P1-W3 全集共享写词宪法与母图白名单（系统级只读前缀 · {paths.episode}）",
        "",
        "## 本集目标画幅与构图硬锁",
        ar_guidance,
        "",
        tpl_text.strip(),
        "",
        "---",
        "## 附：全集共享 V4.9 场景/单人母图白名单（`Image 2` / `Image 3` 单人卡，仅允许逐字复用）",
        "```json",
        json.dumps(w3_shared_whitelist, ensure_ascii=False, indent=2),
        "```",
        "## 附：全集共享导演圣经宪法与角色定义",
        "```json",
        json.dumps(w3_shared_bible, ensure_ascii=False, indent=2),
        "```",
    ]) + "\n"

    w3_dynamic_whitelist = {
        "image1_ref_clean_frames": [_rel_to_proj(paths, f) for f in clean_frames],
        "image1_legal_aliases": [_rel_to_proj(paths, f) for f in aliases if f not in clean_frames],
        "image3_multi_char_composites": composite_wl,
    }
    w3_dynamic_bible = {
        "episode": paths.episode,
        "micro_scene": {**ms, "segments": selected_ids},
        "segments": seg_objs,
    }
    w3_dynamic_lines = [
        f"# P1-W3 微场次投喂包 — {paths.episode} / {ms_id}（{chunk_label}）",
        "",
        "（全套 P1-W3 写词模板、全集视觉宪法、角色卡及 `image2_scene_masters`/`image3_single_characters` 白名单已置于系统指令中，请严格逐条遵守。）",
        "",
        brief.strip(),
        "",
        "---",
        "## 附：本块动态槽位路径白名单（`Image 1` 净参考帧与多人合集卡，仅允许逐字复用）",
        "```json",
        json.dumps(w3_dynamic_whitelist, ensure_ascii=False, indent=2),
        "```",
        "## 附：本块微场次与分镜定义",
        "```json",
        json.dumps(w3_dynamic_bible, ensure_ascii=False, indent=2),
        "```",
    ]
    if cuts_rows:
        w3_dynamic_lines.extend([
            "## 附：本块 `cuts.csv` 切片",
            "```json",
            json.dumps(cuts_rows, ensure_ascii=False, indent=2),
            "```",
        ])
    w3_dynamic_lines.append(contract)
    w3_dynamic_prompt_text = "\n".join(w3_dynamic_lines) + "\n"

    out_dir = paths.handoff_dir / "w3"
    stem = f"{ms_id}_c{chunk_index:02d}of{chunk_total:02d}" if chunk_total > 1 else ms_id
    pack_md = write_text_atomic(out_dir / f"{stem}_pack.md", "\n".join(md_lines) + "\n")
    w3_shots: list[dict[str, Any]] = []
    raw_shots_w3 = read_json(paths.analysis_dir / "物理切点清单.json", None)
    if raw_shots_w3:
        try:
            shots_map = {str(s["shot_id"]): s for s in normalize_shots_list(raw_shots_w3)}
            seen_w3: set[str] = set()
            for seg in seg_objs:
                for sh_id in (seg.get("shot_ids") or []):
                    key = str(sh_id)
                    if key in shots_map and key not in seen_w3:
                        seen_w3.add(key)
                        w3_shots.append(shots_map[key])
        except ValueError:
            w3_shots = []
    w3_starts = [v for v in (_finite_float(s.get("start_sec")) for s in seg_objs) if v is not None]
    w3_ends = [v for v in (_finite_float(s.get("end_sec")) for s in seg_objs) if v is not None]
    w3_asr = (
        _extract_asr_window(asr_json, min(w3_starts), max(w3_ends), context_lines=0)["current"]
        if (w3_starts and w3_ends and max(w3_ends) > min(w3_starts))
        else []
    )
    enriched_segs = [
        {
            **seg,
            "title": seg.get("title") or ms.get("title"),
            "is_climax": bool(seg.get("is_climax") or ms.get("is_climax")),
        }
        for seg in seg_objs
    ]
    video_fps_advice = recommend_video_fps(
        shots=w3_shots,
        asr_lines=w3_asr,
        segments=enriched_segs,
        stage="w3",
    )
    upload_json = write_json_atomic(out_dir / f"{stem}_upload_list.json", {
        "episode": paths.episode,
        "micro_scene_id": ms_id,
        "target_aspect_ratio": target_ar,
        "chunk_index": chunk_index,
        "chunk_total": chunk_total,
        "segment_ids": selected_ids,
        "pack_md": str(pack_md),
        "expected_output": str(paths.work_dir / target_name),
        "segment_videos": [str(p) for p in seg_videos],
        "ref_clean_frames": [str(p) for p in clean_frames],
        "whitelist": whitelist_obj,
        "video_fps_advice": video_fps_advice,
    })
    return {
        "micro_scene_id": ms_id,
        "chunk_index": chunk_index,
        "chunk_total": chunk_total,
        "segment_ids": selected_ids,
        "pack_md": str(pack_md),
        "upload_list": str(upload_json),
        "video_fps_advice": video_fps_advice,
        "cache_prefix_text": w3_cache_prefix_text,
        "dynamic_prompt_text": w3_dynamic_prompt_text,
    }



def pack_w3(paths: EpisodePaths, *, micro_scene: str | None = None, force: bool = False) -> dict[str, Any]:
    bible = read_json(paths.work_dir / "episode_director_bible.json")
    if not isinstance(bible, dict) or not isinstance(bible.get("micro_scenes"), list) or not bible["micro_scenes"]:
        raise ValueError("缺少含 micro_scenes 的导演圣经，请先完成 P1-W2")
    scopes = [str(item.get("micro_scene_id") or item.get("id") or f"ms_{idx:02d}")
              for idx, item in enumerate(bible["micro_scenes"], 1) if isinstance(item, dict)]
    if micro_scene and micro_scene not in scopes:
        raise ValueError(f"圣经中查不到微场次 {micro_scene}")
    existing = _discover_ms_files(paths)
    packed, skipped = [], []
    for scope in [micro_scene] if micro_scene else scopes:
        if scope in existing and not force:
            doc = read_json(existing[scope], {})
            if isinstance(doc, dict) and isinstance(doc.get("segments"), list) and doc["segments"]:
                skipped.append(scope)
                continue
        packed.append(pack_w3_chunk(paths, scope))
    return {"stage": "pack-w3", "packed": packed, "skipped": skipped}


def _scope_audit_passed(paths: EpisodePaths, scope: str) -> bool:
    cands = [paths.handoff_dir / "p1_audit" / f"audit_{scope}.json"]
    if scope == "stage_a":
        cands.extend([paths.work_dir / "stage_a_visual_audit.json", paths.work_dir / "audit" / "stage_a_visual_audit.json"])
    for fp in cands:
        doc = read_json(fp)
        if isinstance(doc, dict) and str(doc.get("status", "")).upper() == "PASS":
            return True
    return False


def _resolve_clean_ref_file(paths: EpisodePaths, ref_str: str) -> Path | None:
    if not ref_str:
        return None
    norm = ref_str.replace("\\", "/")
    cand = paths.project_dir / norm
    if cand.is_file():
        return cand
    by_name = paths.analysis_dir / "ref_clean_frames" / Path(norm).name
    return by_name if by_name.is_file() else None


def _compact_cast_and_scene_bible(style_cast: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    cast_out: dict[str, dict[str, Any]] = {}
    raw_chars = style_cast.get("characters")
    char_items: list[tuple[str, Any]] = []
    if isinstance(raw_chars, dict):
        char_items = [(str(k), v) for k, v in raw_chars.items()]
    elif isinstance(raw_chars, list):
        for idx, v in enumerate(raw_chars, 1):
            if isinstance(v, dict):
                key = str(v.get("character_key") or f"{v.get('role_id', f'角色{idx:02d}')}_{v.get('new_name') or v.get('name') or ''}").strip("_")
                char_items.append((key, v))
    for key, val in char_items:
        if not isinstance(val, dict):
            continue
        entry = {
            k: val[k]
            for k in (
                "role_id", "new_name", "name", "original_name", "role_zh", "gender", "age",
                "portrait_path", "subject_path", "appearance_zh", "appearance_en", "visual_spec",
            )
            if val.get(k) not in (None, "", [])
        }
        if entry:
            cast_out[key] = entry

    scene_out: dict[str, dict[str, Any]] = {}
    raw_scenes = style_cast.get("scenes")
    scene_items: list[tuple[str, Any]] = []
    if isinstance(raw_scenes, dict):
        scene_items = [(str(k), v) for k, v in raw_scenes.items()]
    elif isinstance(raw_scenes, list):
        for idx, v in enumerate(raw_scenes, 1):
            if isinstance(v, dict):
                key = str(v.get("scene_name") or v.get("scene_id") or f"场景{idx:02d}")
                scene_items.append((key, v))
    for key, val in scene_items:
        if not isinstance(val, dict):
            continue
        entry = {
            k: val[k]
            for k in ("scene_id", "scene_name", "scene_state", "master_path", "description_zh", "description_en", "visual_spec")
            if val.get(k) not in (None, "", [])
        }
        if entry:
            scene_out[key] = entry
    return cast_out, scene_out


def _sample_evenly(items: list[Path], limit: int) -> list[Path]:
    dedup = list(dict.fromkeys(items))
    if limit <= 0 or len(dedup) <= limit:
        return dedup
    if limit == 1:
        return [dedup[0]]
    idxs = [round(i * (len(dedup) - 1) / (limit - 1)) for i in range(limit)]
    return list(dict.fromkeys(dedup[i] for i in idxs))


def _stage_a_entity_key(unit: dict[str, Any]) -> tuple[str, str]:
    target = str(unit.get("target_path") or "").replace("\\", "/")
    uid = str(unit.get("unit_id") or unit.get("unit") or "")
    stem = Path(target).stem if target else uid
    norm_lower = f"{target} {uid}".lower()
    is_scene = (
        "/场景" in f"/{target}"
        or target.startswith("场景")
        or stem.endswith("_母图")
        or "scene" in norm_lower
        or "场景" in stem
    )
    if is_scene:
        base = re.sub(r"_母图$", "", stem)
        return "scene", base or uid
    base = re.sub(r"(_肖像|_主体|_portrait|_subject)$", "", stem, flags=re.IGNORECASE)
    return "character", base or uid


def _resolve_stage_a_unit_ref_frames(
    paths: EpisodePaths,
    stage_a_units: list[dict[str, Any]],
    bible: dict[str, Any],
    ms_files: dict[str, Path],
    all_clean_frames: list[Path],
    cast_bible: dict[str, dict[str, Any]],
    scene_bible: dict[str, dict[str, Any]],
    *,
    max_char_frames: int = 2,
    max_scene_frames: int = 4,
) -> dict[str, list[Path]]:
    frame_order = {fp.resolve(): idx for idx, fp in enumerate(all_clean_frames)}
    seg_to_frames: dict[str, list[Path]] = {}
    for fp in all_clean_frames:
        m = re.match(r"^(seg(?:ment)?_\d+)", fp.stem, flags=re.IGNORECASE)
        if m:
            num = re.search(r"\d+", m.group(1))
            if num:
                seg_to_frames.setdefault(f"seg_{int(num.group(0)):02d}", []).append(fp)
    # Prefer _first_ frames when indexing from bible segments because _last_ frames sit on
    # cut boundaries and can land in the following scene; explicit W3 tail_frame refs above
    # still include _last_ frames whenever a segment genuinely needs a tail frame.
    seg_to_first_frames: dict[str, list[Path]] = {}
    for skey, fps in seg_to_frames.items():
        firsts = [fp for fp in fps if "_last_" not in fp.stem.lower() and not fp.stem.lower().endswith("_last")]
        seg_to_first_frames[skey] = firsts or fps

    token_to_frames: dict[str, list[Path]] = {}

    def _add_token(tok: str, fps: list[Path]) -> None:
        t = str(tok or "").strip()
        if not t or not fps:
            return
        bucket = token_to_frames.setdefault(t, [])
        for fp in fps:
            if fp not in bucket:
                bucket.append(fp)

    # 1) Index from W3 scene_prompts_s*.json image_refs / scene / characters
    for ms_fp in sorted(ms_files.values()):
        doc = read_json(ms_fp, {}) or {}
        for seg in doc.get("segments") or []:
            if not isinstance(seg, dict):
                continue
            frames_for_seg: list[Path] = []
            refs = seg.get("image_refs") if isinstance(seg.get("image_refs"), list) else []
            if refs:
                rf = _resolve_clean_ref_file(paths, str(refs[0]))
                if rf is not None:
                    frames_for_seg.append(rf)
            if seg.get("need_tail_frame") and isinstance(seg.get("tail_frame"), dict):
                trefs = seg["tail_frame"].get("image_refs") or []
                if trefs:
                    trf = _resolve_clean_ref_file(paths, str(trefs[0]))
                    if trf is not None and trf not in frames_for_seg:
                        frames_for_seg.append(trf)
            if not frames_for_seg:
                continue
            for r in refs[1:]:
                rs = Path(str(r).replace("\\", "/")).stem
                _add_token(rs, frames_for_seg)
                _add_token(re.sub(r"(_肖像|_主体|_母图)$", "", rs), frames_for_seg)
                for m_role in re.findall(r"角色\d+", rs):
                    _add_token(m_role, frames_for_seg)
                for m_scene in re.findall(r"场景\d+", rs):
                    _add_token(m_scene, frames_for_seg)
            if seg.get("scene"):
                _add_token(str(seg["scene"]), frames_for_seg)
            for ch in seg.get("characters") or []:
                _add_token(str(ch), frames_for_seg)

    # 2) Cross-index from episode_director_bible.json segments
    for seg in bible.get("segments") or []:
        if not isinstance(seg, dict):
            continue
        seg_raw = str(seg.get("segment") or seg.get("segment_id") or "")
        m_num = re.search(r"\d+", seg_raw)
        if not m_num:
            continue
        fps = seg_to_first_frames.get(f"seg_{int(m_num.group(0)):02d}", [])
        if not fps:
            continue
        for key_name in ("scene", "scene_name", "scene_id"):
            val = seg.get(key_name)
            if val:
                _add_token(str(val), fps)
                for m_sc in re.findall(r"场景\d+", str(val)):
                    _add_token(m_sc, fps)
        for ch in seg.get("characters") or []:
            cs = str(ch)
            _add_token(cs, fps)
            for m_rl in re.findall(r"角色\d+", cs):
                _add_token(m_rl, fps)

    entity_cache: dict[tuple[str, str], list[Path]] = {}
    out: dict[str, list[Path]] = {}
    for unit in stage_a_units:
        uid = str(unit.get("unit_id") or unit.get("unit") or "")
        kind, ent = _stage_a_entity_key(unit)
        cache_key = (kind, ent)
        if cache_key not in entity_cache:
            target = str(unit.get("target_path") or "").replace("\\", "/")
            stem = Path(target).stem if target else uid
            candidates: list[str] = [stem, ent]
            if kind == "character":
                for m_rl in re.findall(r"角色\d+", f"{stem} {uid}"):
                    candidates.append(m_rl)
                for ck, cv in cast_bible.items():
                    paths_str = " ".join(str(cv.get(k) or "") for k in ("portrait_path", "subject_path", "role_id", "new_name", "name"))
                    if ent in ck or ent in paths_str or (target and target in paths_str) or any(
                        cv.get("role_id") and str(cv.get("role_id")) in f"{stem} {ent}" for _ in (0,)
                    ):
                        candidates.extend(
                            str(cv.get(k) or "")
                            for k in ("role_id", "new_name", "name", "original_name")
                            if cv.get(k)
                        )
                        candidates.append(ck)
            else:
                for m_sc in re.findall(r"场景\d+", f"{stem} {uid}"):
                    candidates.append(m_sc)
                for sk, sv in scene_bible.items():
                    mp = str(sv.get("master_path") or "")
                    if ent in sk or ent in mp or (target and target in mp) or (
                        sv.get("scene_id") and str(sv.get("scene_id")) in f"{stem} {ent}"
                    ):
                        candidates.extend(
                            str(sv.get(k) or "")
                            for k in ("scene_id", "scene_name")
                            if sv.get(k)
                        )
                        candidates.append(sk)

            matched: list[Path] = []
            seen_cand: set[str] = set()
            for cand in candidates:
                c = cand.strip()
                if not c or c in seen_cand:
                    continue
                seen_cand.add(c)
                for tok, fps in token_to_frames.items():
                    if c == tok or (len(c) >= 3 and (c in tok or tok in c)):
                        matched.extend(fps)
            matched = sorted(
                dict.fromkeys(matched),
                key=lambda fp: frame_order.get(fp.resolve(), 10**9),
            )
            limit = max_char_frames if kind == "character" else max_scene_frames
            if matched:
                entity_cache[cache_key] = _sample_evenly(matched, limit)
            else:
                entity_cache[cache_key] = _sample_evenly(all_clean_frames, min(2, limit))
        out[uid] = list(entity_cache[cache_key])
    return out


def _filter_bible_for_segments(
    segs: list[dict[str, Any]],
    cast_bible: dict[str, dict[str, Any]],
    scene_bible: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    blob = json.dumps(segs, ensure_ascii=False)
    matched_cast: dict[str, dict[str, Any]] = {}
    for k, v in cast_bible.items():
        needles = [
            k,
            str(v.get("role_id") or ""),
            str(v.get("new_name") or ""),
            str(v.get("name") or ""),
            Path(str(v.get("portrait_path") or "")).stem,
            Path(str(v.get("subject_path") or "")).stem,
        ]
        if any(n and n in blob for n in needles):
            matched_cast[k] = v
    matched_scenes: dict[str, dict[str, Any]] = {}
    for k, v in scene_bible.items():
        needles = [
            k,
            str(v.get("scene_id") or ""),
            str(v.get("scene_name") or ""),
            Path(str(v.get("master_path") or "")).stem,
        ]
        if any(n and n in blob for n in needles):
            matched_scenes[k] = v
    return matched_cast, matched_scenes


def pack_p1_audit(
    paths: EpisodePaths,
    *,
    scope: str = "all",
    inline_rules: bool = False,
    force: bool = False,
    raw_frames: bool = False,
) -> dict[str, Any]:
    style_cast = read_json(paths.work_dir / "style_and_cast.json", {}) or {}
    bible = read_json(paths.work_dir / "episode_director_bible.json", {}) or {}
    cast_bible, scene_bible = _compact_cast_and_scene_bible(style_cast)
    target_ar = resolve_project_aspect_ratio(paths, bible=bible, style_cast=style_cast)
    ar_audit_guidance = build_aspect_ratio_framing_guidance(target_ar, for_audit=True)
    ms_files = _discover_ms_files(paths)
    stage_a_units = collect_stage_a_units(paths)

    targets: list[str] = []
    if scope == "all":
        if stage_a_units:
            targets.append("stage_a")
        targets.extend(sorted(ms_files.keys()))
    else:
        targets.append(scope)

    audit_root = paths.handoff_dir / "p1_audit"
    rules_text = _read_text(_REF_P1_AUDIT) if inline_rules else ""
    packed: list[dict[str, Any]] = []
    skipped: list[str] = []

    for sc in targets:
        if _scope_audit_passed(paths, sc) and not force:
            skipped.append(sc)
            continue

        scope_dir = audit_root / sc
        board_items: list[dict[str, Any]] = []
        payload_units: list[dict[str, Any]] = []
        scope_cast_bible: dict[str, dict[str, Any]] = {}
        scope_scene_bible: dict[str, dict[str, Any]] = {}
        unit_ref_files: dict[str, list[str]] = {}
        unit_ref_names: dict[str, list[str]] = {}

        if sc == "stage_a":
            payload_units = stage_a_units
            scope_cast_bible = cast_bible
            scope_scene_bible = scene_bible
            all_clean = _match_clean_frames(paths, (), (), segments=bible.get("segments", []), all_frames=True)
            if raw_frames:
                ref_map = _resolve_stage_a_unit_ref_frames(
                    paths, stage_a_units, bible, ms_files, all_clean, cast_bible, scene_bible,
                )
                frame_order = {fp.resolve(): idx for idx, fp in enumerate(all_clean)}
                unique_raw = sorted(
                    dict.fromkeys(fp for fps in ref_map.values() for fp in fps),
                    key=lambda fp: frame_order.get(fp.resolve(), 10**9),
                )
                for fp in unique_raw:
                    board_items.append({"label": fp.stem, "sublabel": "原分辨率高清原片参考图", "path": str(fp)})
                unit_ref_files = {uid: [str(fp) for fp in fps] for uid, fps in ref_map.items()}
                unit_ref_names = {uid: [fp.name for fp in fps] for uid, fps in ref_map.items()}
            else:
                for fp in all_clean:
                    board_items.append({
                        "label": fp.stem,
                        "sublabel": "原片净参考（核对时代语境与场景架构；角色骨相以 cast_bible 为准）",
                        "path": str(fp),
                    })
        else:
            fp = ms_files.get(sc)
            if not fp:
                raise FileNotFoundError(f"未找到微场次提示词文件: {sc}")
            doc = read_json(fp, {}) or {}
            segs = doc.get("segments") if isinstance(doc.get("segments"), list) else []
            payload_units = segs
            scope_cast_bible, scope_scene_bible = _filter_bible_for_segments(segs, cast_bible, scene_bible)
            for seg in segs:
                if not isinstance(seg, dict):
                    continue
                uid = str(seg.get("first_frame_unit_id") or f"{seg.get('segment', 'seg')}_{seg.get('shot', 'shot')}_首帧")
                shots = ",".join(str(x) for x in (seg.get("shot_ids") or [seg.get("shot", "")]))
                ref0 = (seg.get("image_refs") or [""])[0] if isinstance(seg.get("image_refs"), list) and seg.get("image_refs") else seg.get("source_clean_ref", "")
                rf = _resolve_clean_ref_file(paths, str(ref0))
                if rf is None:
                    raise ValueError(f"{uid} 对应净参考帧缺失")
                board_items.append({
                    "label": f"{uid} | {shots}",
                    "sublabel": f"{seg.get('scene', '')} | p={seg.get('exact_person_count', '?')} | {seg.get('model_route', '')}",
                    "path": str(rf) if rf else "",
                })
                if seg.get("need_tail_frame") and isinstance(seg.get("tail_frame"), dict):
                    tf = seg["tail_frame"]
                    tuid = str(tf.get("unit_id") or uid.replace("_首帧", "_尾帧"))
                    tref0 = (tf.get("image_refs") or [""])[0] if isinstance(tf.get("image_refs"), list) and tf.get("image_refs") else ""
                    trf = _resolve_clean_ref_file(paths, str(tref0))
                    if trf is None:
                        raise ValueError(f"{tuid} 对应净参考帧缺失")
                    board_items.append({
                        "label": f"{tuid} | {shots}(尾帧)",
                        "sublabel": f"尾帧核验 | p={tf.get('exact_person_count', '?')}",
                        "path": str(trf) if trf else "",
                    })

        if raw_frames:
            scope_dir.mkdir(parents=True, exist_ok=True)
            by_path: dict[str, dict[str, Any]] = {}
            boards: list[dict[str, Any]] = []
            for item in board_items:
                item_path = str(Path(item["path"]))
                if item_path not in by_path:
                    rec = {
                        "board_index": len(boards) + 1,
                        "filename": Path(item_path).name,
                        "file": item_path,
                        "labels": [item["label"]],
                    }
                    by_path[item_path] = rec
                    boards.append(rec)
                else:
                    if item["label"] not in by_path[item_path]["labels"]:
                        by_path[item_path]["labels"].append(item["label"])
        else:
            boards = render_p1_audit_boards(
                board_items,
                scope_dir,
                title_prefix=f"{paths.episode} P1 盲审 [{sc}]",
                file_prefix=f"p1_audit_{sc}_board",
                max_boards=9,
            )

        expected_out = audit_root / f"audit_{sc}.json"
        audit_input: dict[str, Any] = {
            "schema_version": "4.9",
            "episode": paths.episode,
            "scope": sc,
            "target_aspect_ratio": target_ar,
            "aspect_ratio_audit_guidance": ar_audit_guidance,
            "expected_output_path": str(expected_out),
            "style_summary": {
                "style_id": style_cast.get("style_id"),
                "style_name": style_cast.get("style_name"),
                "aspect_ratio": target_ar,
                "visual_style_en": style_cast.get("visual_style_en"),
            },
            "boards": [{"board_index": b["board_index"], "filename": b["filename"], "labels": b["labels"]} for b in boards],
            "units_to_audit": payload_units,
        }
        if raw_frames:
            audit_input["image_mode"] = "raw_frames"
            if unit_ref_names:
                audit_input["unit_ref_frames"] = unit_ref_names
        if scope_cast_bible:
            audit_input["cast_bible"] = scope_cast_bible
        if scope_scene_bible:
            audit_input["scene_bible"] = scope_scene_bible

        input_json_fp = write_json_atomic(scope_dir / "audit_input.json", audit_input)

        attachments = [b["file"] for b in boards] + [str(input_json_fp)]
        inline_fp: Path | None = None
        if inline_rules:
            inline_md = "\n".join([
                f"# P1 盲审内联投喂包 — {paths.episode} / {sc}",
                "",
                rules_text.strip(),
                "",
                "---",
                "## 本集目标画幅与构图审校口径",
                ar_audit_guidance,
                "",
                "---",
                "## 本次待审数据 (`audit_input.json`)",
                "```json",
                json.dumps(audit_input, ensure_ascii=False, indent=2),
                "```",
            ]) + "\n"
            inline_fp = write_text_atomic(scope_dir / "audit_pack_inline.md", inline_md)
            attachments = [b["file"] for b in boards] + [str(inline_fp)]

        img_desc = (
            f"已直附 {len(boards)} 张未拼接原分辨率高清原片参考图（按附件顺序 1-based 与提示词清单一一对应，无拼板缩图损精度）"
            if raw_frames
            else f"已附带 {len(boards)} 张 Pillow 合成审图拼板（每格顶部已印 `Unit_ID / shot_id` 横幅，请直接看图板标签，勿按文件名猜序）"
        )
        trigger_md = "\n".join([
            f"请执行 **P1 盲审**（剧集：`{paths.episode}`，范围：`{sc}`，目标画幅：`{target_ar}`）。",
            "",
            f"- **画幅审校口径**：{ar_audit_guidance}",
            f"- {img_desc} + 1 份待审数据（总附件 **{len(attachments)}**）。",
            "- 请调用已挂载的 `video-recreation-qc` Skill（`references/03_p1_audit.md`）逐单元盲审，仅输出 1 个合法 JSON 代码块。",
            f"- 返回 JSON 请保存至：`{expected_out}`",
        ]) + "\n"
        trigger_fp = write_text_atomic(scope_dir / "prompt_trigger.md", trigger_md)
        manifest_obj: dict[str, Any] = {
            "episode": paths.episode,
            "scope": sc,
            "mode": "inline_rules" if inline_rules else "skill_lightweight",
            "total_attachments": len(attachments),
            "attachments_within_limit_10": len(attachments) <= 10,
            "attachments": attachments,
            "prompt_trigger": str(trigger_fp),
            "expected_output": str(expected_out),
        }
        if raw_frames:
            manifest_obj["image_mode"] = "raw_frames"
            if unit_ref_files:
                manifest_obj["unit_ref_files"] = unit_ref_files
        manifest_fp = write_json_atomic(scope_dir / "upload_manifest.json", manifest_obj)
        packed.append({
            "scope": sc,
            "image_mode": "raw_frames" if raw_frames else "boards",
            "boards_count": len(boards),
            "total_attachments": len(attachments),
            "input_json": str(input_json_fp),
            "inline_md": str(inline_fp) if inline_fp else None,
            "prompt_trigger": str(trigger_fp),
            "upload_manifest": str(manifest_fp),
        })

    return {"stage": "pack-p1-audit", "packed": packed, "skipped": skipped}
