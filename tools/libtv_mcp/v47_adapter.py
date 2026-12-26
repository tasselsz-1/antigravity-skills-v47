"""V4.7 third-baton delivery manifest adapter for LibTV CLI / MCP.

Consumes `<project_root>/中间文件/在制工作区/<episode>/第三棒_视频推流投喂总表.json`
produced by `video-recreation-p3` (`batch_ops.py pack-delivery`) and converts
selected segments into standard `EpisodeBundle` / `EpisodeSegmentPlan` objects
so `LibTVClient`, `server.py`, and `libtv_runner.py` can submit them directly
after (or alongside) Jimeng Seedance 2.0 video generation.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Mapping

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.core.aspect_contract import detect_project_preference, normalize_aspect_ratio  # noqa: E402
from .episode_parser import (
    EpisodeBundle,
    EpisodeSegmentPlan,
    MixedSlot,
    _normalize_segment_id,
)
from .errors import EpisodeParseError

V47_MANIFEST_FILENAME = "第三棒_视频推流投喂总表.json"
VALID_V47_CHANNELS = ("seedance", "all", "flow")

_SEEDANCE_KEYWORDS = ("seedance", "即梦", "jimeng", "libtv")
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"})
_AUDIO_EXTS = frozenset({".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg"})
_VIDEO_EXTS = frozenset({".mp4", ".mov", ".webm", ".mkv"})
_EXEMPT_MARKERS = frozenset({"", "EXEMPTED_NO_TAIL_FRAME_NEEDED", "NONE", "N/A"})

_SEG_NO_RE = re.compile(r"(\d+)")
_JSON_FENCE_RE = re.compile(r"```json\s*.*?```", re.IGNORECASE | re.DOTALL)
_AT_IMAGE_RE = re.compile(r"@图片(\d+)|@图(\d+)")
_AT_AUDIO_RE = re.compile(r"@音频(\d+)|@音(\d+)")
_AT_VIDEO_RE = re.compile(r"@视频(\d+)")


def resolve_v47_paths(
    *,
    delivery_manifest: str | Path | None = None,
    project_root: str | Path | None = None,
    episode: str | None = None,
) -> tuple[Path, Path]:
    """Resolve V4.7 delivery manifest JSON path and its default workspace dir."""
    if delivery_manifest is not None and str(delivery_manifest).strip():
        cand = Path(delivery_manifest).expanduser().resolve()
        if cand.is_dir():
            cand = cand / V47_MANIFEST_FILENAME
        if not cand.is_file():
            raise EpisodeParseError(
                f"V4.7 delivery manifest not found: {cand}. "
                "Please complete video-recreation P3 (`batch_ops.py pack-delivery`) first.",
                details={"delivery_manifest": str(cand)},
            )
        return cand, cand.parent

    if project_root is not None and str(project_root).strip():
        ep_clean = str(episode or "").strip()
        if not ep_clean:
            raise EpisodeParseError(
                "Parameter 'episode' is required when using 'project_root' (e.g. '第01集').",
                details={"project_root": str(project_root)},
            )
        root = Path(project_root).expanduser().resolve()
        work_dir = root / "中间文件" / "在制工作区" / ep_clean
        manifest_path = work_dir / V47_MANIFEST_FILENAME
        if not manifest_path.is_file():
            raise EpisodeParseError(
                f"V4.7 delivery manifest not found: {manifest_path}. "
                "Please run P3 `batch_ops.py pack-delivery` for this episode first.",
                details={"project_root": str(root), "episode": ep_clean, "expected": str(manifest_path)},
            )
        return manifest_path, work_dir

    raise EpisodeParseError(
        "Either 'delivery_manifest' or ('project_root' + 'episode') must be provided."
    )


def is_seedance_segment_dict(seg: Mapping[str, Any]) -> bool:
    """Return True if a V4.7 manifest segment is routed to Seedance/Jimeng/LibTV."""
    probe = " ".join(
        str(seg.get(k) or "")
        for k in ("model_route", "engine_channel", "input_paradigm")
    ).lower()
    return any(kw in probe for kw in _SEEDANCE_KEYWORDS)


def _infer_media_kind(path: Path) -> str | None:
    ext = path.suffix.lower()
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _AUDIO_EXTS:
        return "audio"
    if ext in _VIDEO_EXTS:
        return "video"
    return None


def _resolve_asset_path(raw: str, project_root: Path, work_dir: Path) -> Path:
    text = raw.strip()
    p = Path(text)
    if p.is_absolute():
        return p
    cand_root = (project_root / p).resolve()
    if cand_root.exists():
        return cand_root
    cand_work = (work_dir / p).resolve()
    if cand_work.exists():
        return cand_work
    return cand_root


def _classify_slot_role(path: Path, media_kind: str, kind_pos: int) -> tuple[str, str]:
    name = path.name
    if media_kind == "audio":
        if "心声" in name:
            return "voice_os", "角色心声声线参考"
        if "说话" in name or "声线" in name:
            return "voice", "角色说话声线母本"
        return "audio", f"音频参考{kind_pos}"
    if media_kind == "video":
        return "video", f"参考视频{kind_pos}"
    if "首帧" in name or kind_pos == 1:
        return "keyframe", "首帧画面"
    if "尾帧" in name:
        return "keyframe", "尾帧画面"
    if "肖像" in name or "主体" in name or "人物" in str(path.parent):
        return "character", "角色形象参考"
    return "reference", f"参考图{kind_pos}"


def _strip_video_assets_fence(text: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        block = match.group(0)
        if "video_assets" in block or "ingredient_refs" in block:
            return ""
        return block

    cleaned = _JSON_FENCE_RE.sub(_repl, text)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _render_v47_prompt(
    raw_body: str,
    slots: list[MixedSlot],
    img_map: dict[int, str],
    aud_map: dict[int, str],
    vid_map: dict[int, str],
    warnings: list[str],
) -> str:
    body = _strip_video_assets_fence(raw_body or "")

    def _repl_img(match: re.Match[str]) -> str:
        idx = int(match.group(1) or match.group(2))
        tag = img_map.get(idx)
        if tag is None:
            warnings.append(f"Prompt references {match.group(0)} but only {len(img_map)} image slot(s) exist.")
            return match.group(0)
        return tag

    def _repl_aud(match: re.Match[str]) -> str:
        idx = int(match.group(1) or match.group(2))
        tag = aud_map.get(idx)
        if tag is None:
            warnings.append(f"Prompt references {match.group(0)} but only {len(aud_map)} audio slot(s) exist.")
            return match.group(0)
        return tag

    def _repl_vid(match: re.Match[str]) -> str:
        idx = int(match.group(1))
        tag = vid_map.get(idx)
        if tag is None:
            warnings.append(f"Prompt references {match.group(0)} but only {len(vid_map)} video slot(s) exist.")
            return match.group(0)
        return tag

    rendered = _AT_IMAGE_RE.sub(_repl_img, body)
    rendered = _AT_AUDIO_RE.sub(_repl_aud, rendered)
    rendered = _AT_VIDEO_RE.sub(_repl_vid, rendered)

    unreferenced = [slot for slot in slots if slot.slot_tag not in rendered]
    if unreferenced:
        refs = "；".join(f"{slot.label}参考 {slot.slot_tag}" for slot in unreferenced)
        header = f"【参考素材绑定】{refs}。"
        rendered = f"{header}\n{rendered}".strip() if rendered else header
    return rendered


def _extract_segment_no(seg_id_raw: str, fallback_idx: int) -> int:
    m = _SEG_NO_RE.search(seg_id_raw or "")
    return int(m.group(1)) if m else fallback_idx


def _infer_project_root(data: Mapping[str, Any], manifest_path: Path) -> Path:
    raw = str(data.get("project_root") or "").strip()
    if raw:
        return Path(raw)
    work_dir = manifest_path.parent
    # Standard V4.7 layout: <project_root>/中间文件/在制工作区/<episode>/第三棒_视频推流投喂总表.json
    if work_dir.parent.name == "在制工作区" and work_dir.parent.parent.name == "中间文件":
        return work_dir.parent.parent.parent
    return work_dir


def parse_v47_delivery_manifest(
    manifest_path: str | Path,
    *,
    channel: str = "seedance",
    include_pending: bool = False,
) -> EpisodeBundle:
    """Parse V4.7 P3 delivery manifest JSON into an EpisodeBundle."""
    del include_pending  # Filtering is applied by bundle.get_runnable_segments / get_segment
    chan = str(channel or "seedance").strip().lower()
    if chan not in VALID_V47_CHANNELS:
        raise EpisodeParseError(
            f"Unsupported V4.7 channel {channel!r}; expected one of {VALID_V47_CHANNELS}."
        )

    mpath = Path(manifest_path).expanduser().resolve()
    if mpath.is_dir():
        mpath = mpath / V47_MANIFEST_FILENAME
    if not mpath.is_file():
        raise EpisodeParseError(f"V4.7 delivery manifest not found: {mpath}")

    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except Exception as exc:
        raise EpisodeParseError(
            f"Failed to read V4.7 delivery manifest JSON {mpath}: {exc}"
        ) from exc

    if not isinstance(data, Mapping) or not isinstance(data.get("segments"), list):
        raise EpisodeParseError(
            f"Invalid V4.7 delivery manifest format (missing 'segments' list): {mpath}"
        )

    work_dir = mpath.parent
    project_root = _infer_project_root(data, mpath)
    episode_name = str(data.get("episode") or work_dir.name).strip()
    raw_manifest_aspect = data.get("aspect_ratio")
    explicit_aspect: str | None = (
        normalize_aspect_ratio(raw_manifest_aspect, allow_auto=True)
        if raw_manifest_aspect not in (None, "")
        else None
    )
    project_pref = detect_project_preference(project_root, work_dir)
    placeholders_check = data.get("placeholders_check") if isinstance(data.get("placeholders_check"), Mapping) else {}
    placeholders_ready = bool(placeholders_check.get("ready_for_push", True))

    bundle_warnings: list[str] = list(project_pref.warnings)
    if raw_manifest_aspect not in (None, "") and explicit_aspect is None:
        bundle_warnings.append(
            f"UNPARSEABLE_MANIFEST_ASPECT: 无法解析投喂总表 aspect_ratio={raw_manifest_aspect!r}，将按项目偏好或默认回退。"
        )
    if not placeholders_ready:
        bundle_warnings.append(
            "PLACEHOLDERS_UNFILLED: 第三棒投喂总表仍有未回填占位符（placeholders_check.ready_for_push=false），默认已标记为 pending 阻断提交。"
        )

    plans: list[EpisodeSegmentPlan] = []
    ready_segments: list[str] = []
    pending_segments: list[str] = []
    filtered_out: list[str] = []

    for idx, raw_seg in enumerate(data["segments"], start=1):
        if not isinstance(raw_seg, Mapping):
            continue
        seg_raw = str(raw_seg.get("segment") or raw_seg.get("segment_id") or f"segment_{idx:02d}").strip()
        seg_no = _extract_segment_no(seg_raw, idx)
        seg_id = f"segment_{seg_no:02d}"
        is_sd = is_seedance_segment_dict(raw_seg)

        if chan == "seedance" and not is_sd:
            filtered_out.append(seg_id)
            continue
        if chan == "flow" and is_sd:
            filtered_out.append(seg_id)
            continue

        route_display = str(
            raw_seg.get("model_route") or raw_seg.get("engine_channel") or ("Seedance" if is_sd else "Flow")
        ).strip()
        paradigm = str(raw_seg.get("input_paradigm") or "").strip()
        seg_warnings: list[str] = []
        missing_assets: list[dict[str, Any]] = []

        raw_ingredients = raw_seg.get("multimodal_ingredients_list")
        candidate_paths: list[str] = []
        if isinstance(raw_ingredients, list) and raw_ingredients:
            candidate_paths.extend(str(item) for item in raw_ingredients if item)
        else:
            for key in ("first_frame_path", "second_frame_path"):
                val = str(raw_seg.get(key) or "").strip()
                if val:
                    candidate_paths.append(val)
            matched_chars = raw_seg.get("matched_character_refs")
            if isinstance(matched_chars, list) and matched_chars:
                candidate_paths.append(str(matched_chars[0]))

        slots: list[MixedSlot] = []
        seen_resolved: set[str] = set()
        img_map: dict[int, str] = {}
        aud_map: dict[int, str] = {}
        vid_map: dict[int, str] = {}
        img_cnt = aud_cnt = vid_cnt = 0

        for raw_p in candidate_paths:
            cleaned_p = raw_p.strip()
            if not cleaned_p or cleaned_p.upper() in _EXEMPT_MARKERS:
                continue
            resolved = _resolve_asset_path(cleaned_p, project_root, work_dir)
            norm_key = str(resolved).lower()
            if norm_key in seen_resolved:
                continue
            seen_resolved.add(norm_key)

            kind = _infer_media_kind(resolved)
            if kind is None:
                seg_warnings.append(f"Skipped unsupported ingredient extension: {resolved.name}")
                continue
            if not resolved.is_file():
                missing_assets.append({"media_kind": kind, "raw_path": cleaned_p, "resolved_path": str(resolved)})
                seg_warnings.append(f"Missing V4.7 {kind} asset: {resolved}")
                continue

            if kind == "image":
                img_cnt += 1
                kind_pos = img_cnt
            elif kind == "audio":
                aud_cnt += 1
                kind_pos = aud_cnt
            else:
                vid_cnt += 1
                kind_pos = vid_cnt

            slot_idx = len(slots) + 1
            slot_tag = f"{{{{Mixed {slot_idx}}}}}"
            slot_type, label = _classify_slot_role(resolved, kind, kind_pos)
            slots.append(
                MixedSlot(
                    index=slot_idx,
                    slot_tag=slot_tag,
                    slot_type=slot_type,
                    file_path=str(resolved),
                    filename=resolved.name,
                    media_kind=kind,
                    label=label,
                    selection_reason=f"v47_delivery_manifest:{route_display}",
                )
            )
            if kind == "image":
                img_map[img_cnt] = slot_tag
            elif kind == "audio":
                aud_map[aud_cnt] = slot_tag
            else:
                vid_map[vid_cnt] = slot_tag

        raw_body = str(raw_seg.get("raw_body") or raw_seg.get("prompt") or "")
        rendered_prompt = _render_v47_prompt(raw_body, slots, img_map, aud_map, vid_map, seg_warnings)
        if not rendered_prompt:
            seg_warnings.append("Empty rendered prompt in V4.7 delivery manifest segment.")

        raw_dur = raw_seg.get("gen_duration_sec") or raw_seg.get("duration_sec") or 5
        try:
            duration = max(1, int(round(float(raw_dur))))
        except (TypeError, ValueError):
            duration = 5

        pending_reasons: list[str] = []
        if not placeholders_ready:
            pending_reasons.append("第三棒投喂总表仍有未回填占位符（placeholders_check.ready_for_push=false）")
        if missing_assets:
            pending_reasons.append(f"缺失 {len(missing_assets)} 项本地素材文件")
        if not rendered_prompt:
            pending_reasons.append("分段提示词正文为空")

        is_pending = bool(pending_reasons)
        # Support per-segment aspect_ratio/ratio overriding manifest-level explicit_aspect
        raw_seg_aspect = raw_seg.get("aspect_ratio") or raw_seg.get("ratio")
        seg_explicit_aspect: str | None = None
        if raw_seg_aspect not in (None, ""):
            seg_explicit_aspect = normalize_aspect_ratio(raw_seg_aspect, allow_auto=True)
            if seg_explicit_aspect is None:
                seg_warnings.append(
                    f"UNPARSEABLE_SEGMENT_ASPECT: 无法解析分段 {seg_id} aspect_ratio={raw_seg_aspect!r}，回退至总表/项目设置。"
                )
        eff_manifest_aspect = seg_explicit_aspect or explicit_aspect

        visual_style_parts: list[str] = []
        if eff_manifest_aspect:
            visual_style_parts.append(f"画幅比例：{eff_manifest_aspect}")
        visual_style_parts.append(f"路由：{route_display}")
        visual_style_parts.append(f"投喂模式：{paradigm}")
        plan = EpisodeSegmentPlan(
            segment_id=seg_id,
            segment_no=seg_no,
            title=f"{seg_id} ({route_display})",
            duration=duration,
            is_pending=is_pending,
            pending_reason="；".join(pending_reasons),
            visual_style=" | ".join(visual_style_parts),
            global_settings_raw={
                "source": "v47_delivery_manifest",
                "channel_filter": chan,
                "model_route": route_display,
                "engine_channel": str(raw_seg.get("engine_channel") or ""),
                "input_paradigm": paradigm,
                "explicit_aspect": eff_manifest_aspect or "",
                "aspect_ratio": eff_manifest_aspect or "",
                "segment_explicit_aspect": seg_explicit_aspect or "",
                "manifest_explicit_aspect": explicit_aspect or "",
                "project_preference_aspect": project_pref.aspect_ratio or "",
                "project_preference_source": project_pref.source,
                "project_root": str(project_root),
                "work_dir": str(work_dir),
                "actual_duration_sec": str(raw_seg.get("duration_sec") or ""),
                "gen_duration_sec": str(raw_seg.get("gen_duration_sec") or ""),
            },
            mixed_slots=slots,
            rendered_prompt=rendered_prompt,
            missing_assets=missing_assets,
            warnings=seg_warnings,
        )
        plans.append(plan)
        if is_pending:
            pending_segments.append(seg_id)
        else:
            ready_segments.append(seg_id)

    if filtered_out:
        bundle_warnings.append(
            f"Channel filter '{chan}' excluded {len(filtered_out)} segment(s): {', '.join(filtered_out)}"
        )

    return EpisodeBundle(
        episode_dir=str(work_dir),
        episode_name=episode_name,
        prompt_file=str(mpath),
        characters={},
        segments=plans,
        ready_segments=ready_segments,
        pending_segments=pending_segments,
        warnings=bundle_warnings,
    )


def get_v47_segment_plan(
    manifest_path: str | Path,
    segment_id: str | int,
    *,
    channel: str = "seedance",
    include_pending: bool = False,
) -> EpisodeSegmentPlan:
    """Fetch a single segment plan from a V4.7 delivery manifest with clear channel errors."""
    bundle = parse_v47_delivery_manifest(manifest_path, channel=channel, include_pending=include_pending)
    norm_id = _normalize_segment_id(segment_id)
    try:
        return bundle.get_segment(norm_id, include_pending=include_pending)
    except EpisodeParseError as exc:
        if channel != "all":
            full_bundle = parse_v47_delivery_manifest(manifest_path, channel="all", include_pending=True)
            for seg in full_bundle.segments:
                if seg.segment_id == norm_id:
                    route = seg.global_settings_raw.get("model_route") or "unknown"
                    raise EpisodeParseError(
                        f"Segment {norm_id} exists in V4.7 manifest (route={route!r}) "
                        f"but was excluded by channel={channel!r}. Pass channel='all' to include it.",
                        details={"segment_id": norm_id, "route": route, "channel": channel},
                    ) from exc
        raise


__all__ = [
    "V47_MANIFEST_FILENAME",
    "VALID_V47_CHANNELS",
    "is_seedance_segment_dict",
    "resolve_v47_paths",
    "parse_v47_delivery_manifest",
    "get_v47_segment_plan",
]
