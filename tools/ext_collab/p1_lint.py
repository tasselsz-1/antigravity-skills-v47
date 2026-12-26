"""Offline V4.9 static linter for P1 director bible, Stage A, and micro-scene prompts."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from ext_collab.common import (
    EpisodePaths,
    normalize_aspect_ratio,
    read_json,
    resolve_explicit_project_aspect_ratio,
    resolve_project_aspect_ratio,
)

RETIRED_MODELS = ("Veo 3.1 Quality", "Veo 3.1 Fast", "Omni Flash 1.1")
PLACEHOLDER_PATTERNS = (
    r"\bsame as bible\b",
    r"\bsee above\b",
    r"\bTODO\b",
    r"\bTBD\b",
    r"沿用设定",
    r"同圣经",
    r"按首帧画面人物造型自然继承",
)
DEFAULT_PUBLIC_FIGURES = (
    "Donald Trump", "Joe Biden", "Barack Obama", "Elon Musk", "Vladimir Putin",
    "Adolf Hitler", "Winston Churchill", "Franklin Roosevelt", "Joseph Stalin",
    "Mao Zedong", "Chiang Kai-shek", "Napoleon Bonaparte", "Abraham Lincoln",
    "Albert Einstein", "Taylor Swift", "Xi Jinping",
    "特朗普", "拜登", "奥巴马", "马斯克", "普京", "希特勒", "丘吉尔", "罗斯福", "斯大林",
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_HOLD_POSTURE_RE = re.compile(r"\bhold\s+(?:final\s+)?(?:posture|pose)\b", re.IGNORECASE)
_UNDERAGE_RISK_RE = re.compile(
    r"\b(?:(?:[1-9]|1[0-7])[\s-]year[\s-]old|teenage(?:\s+girl|\s+boy)?|underage|high[\s-]school\s+girl|childlike|schoolgirl)\b",
    re.IGNORECASE,
)
_SLOT_MARKERS = ("1)", "2)", "3)", "4)", "5)")
_ASPECT_RATIO_TOKEN_RE = re.compile(r"(?<!\d)(\d{1,2})\s*[:：]\s*(\d{1,2})(?!\d)")
_STANDARD_ASPECT_RATIOS = frozenset({
    "16:9", "9:16", "4:3", "3:4", "1:1", "21:9", "2:3", "3:2", "4:5", "5:4",
})
_ONE_TO_ONE_ASPECT_RE = re.compile(
    r"(?:\b(?:square|aspect(?:\s+ratio)?|ratio|canvas|frame|framing|format|composition|crop|cropped|resolution)\b|画幅|比例|方图|正方形)",
    re.IGNORECASE,
)
_ONE_TO_ONE_FIDELITY_RE = re.compile(
    r"(?:\b(?:inherit(?:ing|ed|s)?|preserve(?:d|s|ing)?|exact|face|facial|likeness|identity|bone|match(?:es|ing|ed)?|scale|faithful|replica|copy|consistency|correspondence|reference|from\s+image)\b|还原|继承|一致|脸部|五官|骨相)",
    re.IGNORECASE,
)
_REQUIRED_VISUAL_SPEC_KEYS = (
    "camera_and_horizon",
    "spatial_layers",
    "lighting_vector",
    "exact_person_count",
    "subjects_inventory",
)


def _issue(level: str, code: str, scope: str, detail: str) -> dict[str, str]:
    return {"level": level, "code": code, "scope": scope, "detail": detail}


def _is_char_card_path(ref: str) -> bool:
    norm = ref.replace("\\", "/")
    return "/人物/" in norm or norm.endswith("_肖像.png") or norm.endswith("_主体.png")


def _extract_banned_names(bible: dict[str, Any]) -> list[str]:
    names = list(DEFAULT_PUBLIC_FIGURES)
    extra = bible.get("forbidden_public_figures")
    if isinstance(extra, list):
        names.extend(str(x).strip() for x in extra if str(x).strip())
    return names


def _check_text_common(
    text: str,
    scope: str,
    banned_names: list[str],
    issues: list[dict[str, str]],
    *,
    allow_cjk: bool = False,
) -> None:
    for model in RETIRED_MODELS:
        if model.lower() in text.lower():
            issues.append(_issue("ERROR", "RETIRED_MODEL_BANNED", scope, f"出现 2026-12-05 停服模型: {model}"))
    for pat in PLACEHOLDER_PATTERNS:
        if re.search(pat, text, flags=re.IGNORECASE):
            issues.append(_issue("ERROR", "PLACEHOLDER_FORBIDDEN", scope, f"存在禁止占位符/套话: {pat}"))
    if not allow_cjk and _CJK_RE.search(text):
        issues.append(_issue("ERROR", "NON_ENGLISH_IMAGE_PROMPT", scope, "5 槽英文 image_prompt 混入中文字符"))
    for name in banned_names:
        if _CJK_RE.search(name):
            if name in text:
                issues.append(_issue("ERROR", "PUBLIC_FIGURE_NAME_LEAK", scope, f"检测到高风险公众人物真名: {name}"))
        elif re.search(rf"\b{re.escape(name)}\b", text, flags=re.IGNORECASE):
            issues.append(_issue("ERROR", "PUBLIC_FIGURE_NAME_LEAK", scope, f"检测到高风险公众人物真名: {name}"))
    underage_hits = sorted({m.group(0) for m in _UNDERAGE_RISK_RE.finditer(text)})
    if underage_hits:
        issues.append(_issue(
            "WARN",
            "UNDERAGE_WORDING_RISK",
            scope,
            f"检测到易触发多模态风控误杀的未成年年龄/措辞词 {underage_hits}，建议改用 young noblewoman / petite young woman / youthful anime woman",
        ))


def _check_aspect_ratio(
    unit_id: str,
    obj: dict[str, Any],
    target_aspect_ratio: str | None,
    issues: list[dict[str, str]],
    *,
    require_field: bool = False,
    text_fields: tuple[str, ...] = ("image_prompt",),
) -> None:
    target = normalize_aspect_ratio(target_aspect_ratio)
    if not target:
        return
    raw_ar = obj.get("aspect_ratio")
    if raw_ar is not None and str(raw_ar).strip() != "":
        actual = normalize_aspect_ratio(raw_ar)
        if actual != target:
            issues.append(_issue(
                "ERROR",
                "ASPECT_RATIO_MISMATCH",
                unit_id,
                f"aspect_ratio 应为 {target}，实际为 {raw_ar!r}",
            ))
    elif require_field:
        issues.append(_issue(
            "ERROR",
            "ASPECT_RATIO_MISSING",
            unit_id,
            f"项目已显式锁定目标画幅 {target}，缺少必填字段 aspect_ratio",
        ))
    for field_name in text_fields:
        raw_text = obj.get(field_name)
        if not isinstance(raw_text, str) or not raw_text.strip():
            continue
        conflicts: set[str] = set()
        for match in _ASPECT_RATIO_TOKEN_RE.finditer(raw_text):
            g1, g2 = match.group(1), match.group(2)
            if g1.startswith("0") or g2.startswith("0"):
                continue
            token = f"{int(g1)}:{int(g2)}"
            if token not in _STANDARD_ASPECT_RATIOS or token == target:
                continue
            if token == "1:1":
                ctx = raw_text[max(0, match.start() - 32): min(len(raw_text), match.end() + 32)]
                if _ONE_TO_ONE_FIDELITY_RE.search(ctx) or not _ONE_TO_ONE_ASPECT_RE.search(ctx):
                    continue
            conflicts.add(token)
        if conflicts:
            issues.append(_issue(
                "ERROR",
                "ASPECT_RATIO_PROMPT_CONFLICT",
                unit_id,
                f"目标画幅为 {target}，但 {field_name} 中出现冲突画幅 {sorted(conflicts)}",
            ))


def _check_visual_spec_and_prompt(
    unit_id: str,
    obj: dict[str, Any],
    banned_names: list[str],
    issues: list[dict[str, str]],
    *,
    target_aspect_ratio: str | None = None,
    require_aspect_ratio_field: bool = False,
) -> None:
    vspec = obj.get("visual_spec")
    if not isinstance(vspec, dict) or not vspec:
        issues.append(_issue(
            "ERROR", "MISSING_VISUAL_SPEC", unit_id,
            f"缺少非空 5 维 visual_spec（必填键: {list(_REQUIRED_VISUAL_SPEC_KEYS)}）",
        ))
    else:
        missing = [k for k in _REQUIRED_VISUAL_SPEC_KEYS if k not in vspec]
        if missing:
            issues.append(_issue("ERROR", "INCOMPLETE_VISUAL_SPEC", unit_id, f"visual_spec 缺失键: {missing}"))
        else:
            empty_dims: list[str] = []
            for dim in ("camera_and_horizon", "lighting_vector"):
                val = vspec.get(dim)
                if val is None or (isinstance(val, str) and not val.strip()):
                    empty_dims.append(dim)
            sl = vspec.get("spatial_layers")
            if sl is None or (isinstance(sl, str) and not sl.strip()) or (isinstance(sl, dict) and not sl):
                empty_dims.append("spatial_layers")
            if vspec.get("subjects_inventory") is None:
                empty_dims.append("subjects_inventory")
            if empty_dims:
                issues.append(_issue("ERROR", "INVALID_VISUAL_SPEC_VALUE", unit_id, f"visual_spec 字段为空或无效: {empty_dims}"))
            vcount = vspec.get("exact_person_count")
            if type(vcount) is not int or vcount < 0:
                issues.append(_issue("ERROR", "INVALID_VISUAL_SPEC_PERSON_COUNT", unit_id, "visual_spec.exact_person_count 须为非负整数"))
            else:
                top_count = obj.get("exact_person_count")
                if type(top_count) is int and top_count >= 0 and top_count != vcount:
                    issues.append(_issue(
                        "ERROR",
                        "VISUAL_SPEC_PERSON_COUNT_MISMATCH",
                        unit_id,
                        f"顶层 exact_person_count({top_count}) 与 visual_spec.exact_person_count({vcount}) 不一致",
                    ))

    prompt = str(obj.get("image_prompt") or "").strip()
    if len(prompt) < 80:
        issues.append(_issue("ERROR", "SHORT_IMAGE_PROMPT", unit_id, f"image_prompt 过短({len(prompt)} 字符)"))
        return
    missing_slots = [m for m in _SLOT_MARKERS if m not in prompt]
    if missing_slots:
        issues.append(_issue("ERROR", "MISSING_5_SLOTS", unit_id, f"5 槽结构缺失标记: {missing_slots}"))
    else:
        positions: list[tuple[int, int]] = []
        cursor = 0
        ordered_ok = True
        for marker in _SLOT_MARKERS:
            pos = prompt.find(marker, cursor)
            if pos < 0:
                ordered_ok = False
                break
            positions.append((pos, pos + len(marker)))
            cursor = pos + len(marker)
        if not ordered_ok:
            issues.append(_issue("ERROR", "UNORDERED_5_SLOTS", unit_id, "5 槽结构标记顺序须为 1) -> 2) -> 3) -> 4) -> 5)"))
        else:
            empty_slots: list[str] = []
            for idx, (_, end_pos) in enumerate(positions):
                next_pos = positions[idx + 1][0] if idx + 1 < len(positions) else len(prompt)
                body = prompt[end_pos:next_pos].strip(" :\t\r\n-")
                if not body:
                    empty_slots.append(_SLOT_MARKERS[idx])
            if empty_slots:
                issues.append(_issue("ERROR", "EMPTY_5_SLOTS", unit_id, f"5 槽结构存在空槽: {empty_slots}"))
    _check_text_common(prompt, unit_id, banned_names, issues, allow_cjk=False)
    _check_aspect_ratio(
        unit_id,
        obj,
        target_aspect_ratio,
        issues,
        require_field=require_aspect_ratio_field,
        text_fields=("image_prompt",),
    )


def _is_same_shot_frame_anchor(ref_path: str) -> bool:
    norm = str(ref_path).replace("\\", "/")
    return "首尾及关键帧/" in norm and (norm.endswith("_首帧.png") or norm.endswith("_尾帧.png"))


def _seg_same_shot_flags(seg: dict[str, Any], bseg: dict[str, Any] | None = None) -> tuple[bool, bool, bool, str]:
    bseg = bseg or {}
    parent_shot_id = str(seg.get("parent_shot_id") or bseg.get("parent_shot_id") or "").strip()
    prompt = str(seg.get("image_prompt") or "").lstrip()
    is_chained = bool(
        seg.get("chain_from_prev")
        or bseg.get("chain_from_prev")
        or seg.get("reuse_prev_end")
        or prompt.startswith("REUSE_PREV_FINAL_LAST_FRAME")
    )
    has_camera_anchor = bool(
        seg.get("camera_anchor_unit_id")
        or seg.get("camera_anchor_path")
        or bseg.get("camera_anchor_unit_id")
        or bseg.get("camera_anchor_path")
    )
    lock_end = bool(seg.get("lock_end_frame") or bseg.get("lock_end_frame"))
    return is_chained, has_camera_anchor, lock_end, parent_shot_id


def _check_shot_image_refs(
    unit_id: str,
    seg: dict[str, Any],
    paths: EpisodePaths,
    whitelist: set[str],
    issues: list[dict[str, str]],
    *,
    is_tail: bool = False,
    named_chars: list[str] | None = None,
    allow_frame_anchor_in_image2: bool = False,
) -> None:
    refs = seg.get("image_refs")
    if not isinstance(refs, list) or not refs:
        issues.append(_issue("ERROR", "EMPTY_IMAGE_REFS", unit_id, "分镜帧缺少 image_refs"))
        return
    if len(refs) > 3:
        issues.append(_issue("ERROR", "TOO_MANY_IMAGE_REFS", unit_id, f"V4.9 最多 3 槽，当前 {len(refs)} 项"))

    ref0 = str(refs[0]).replace("\\", "/")
    if "ref_clean_frames/" not in ref0:
        issues.append(_issue("ERROR", "IMAGE1_NOT_CLEAN_REF", unit_id, f"Image 1 须为 ref_clean_frames 净参考: {ref0}"))
    elif not (paths.project_dir / ref0).is_file():
        issues.append(_issue("ERROR", "IMAGE1_FILE_MISSING", unit_id, f"Image 1 磁盘文件不存在: {ref0}"))

    if len(refs) < 2:
        issues.append(_issue("ERROR", "MISSING_IMAGE2_SLOT", unit_id, "缺少 Image 2（场景母图或同段首帧）"))
    else:
        ref1 = str(refs[1]).replace("\\", "/")
        is_frame_anchor = allow_frame_anchor_in_image2 and _is_same_shot_frame_anchor(ref1)
        if _is_char_card_path(ref1):
            issues.append(_issue("ERROR", "IMAGE2_CHARACTER_FORBIDDEN", unit_id, f"严禁角色卡占 Image 2: {ref1}"))
        elif is_tail and not (ref1.endswith("_首帧.png") or is_frame_anchor):
            issues.append(_issue("ERROR", "TAIL_IMAGE2_NOT_FIRST_FRAME", unit_id, f"尾帧 Image 2 须指同段首帧或同镜锚点帧: {ref1}"))
        elif not is_tail and not (ref1.endswith("_母图.png") or "场景参考/" in ref1 or is_frame_anchor):
            issues.append(_issue("ERROR", "FIRST_IMAGE2_NOT_SCENE_MASTER", unit_id, f"首帧 Image 2 须为场景母图（或链式/同镜锚点帧）: {ref1}"))
        elif whitelist and not is_tail and not is_frame_anchor and ref1 not in whitelist:
            issues.append(_issue("WARN", "IMAGE2_NOT_IN_WHITELIST", unit_id, f"Image 2 未在 style_and_cast 白名单中: {ref1}"))

    raw_count = seg.get("exact_person_count", 0)
    if type(raw_count) is not int or raw_count < 0:
        issues.append(_issue("ERROR", "INVALID_PERSON_COUNT", unit_id, "exact_person_count 须为非负整数"))
        return
    pcount = raw_count
    if pcount == 0:
        effective_named = 0
    elif named_chars is None:
        effective_named = pcount
    else:
        unique_named = {str(c).strip() for c in named_chars if str(c).strip()}
        effective_named = min(pcount, len(unique_named))

    if pcount == 0 and len(refs) >= 3:
        issues.append(_issue("ERROR", "ZERO_PERSON_HAS_IMAGE3", unit_id, "0 人空镜不应挂载 Image 3"))
    elif pcount > 0 and effective_named == 0:
        if len(refs) >= 3:
            issues.append(_issue(
                "ERROR",
                "UNNAMED_CROWD_HAS_IMAGE3",
                unit_id,
                "本镜无具名建卡角色（仅群演），image_refs 应仅保留 Image 1 净参考与 Image 2 场景母图，勿挂 Image 3",
            ))
    elif effective_named == 1:
        if len(refs) < 3:
            issues.append(_issue("ERROR", "SINGLE_PERSON_MISSING_IMAGE3", unit_id, "单具名角色镜头缺少 Image 3 角色卡"))
        else:
            ref2 = str(refs[2]).replace("\\", "/")
            if not _is_char_card_path(ref2) or "角色合集缓存/合集_" in ref2:
                issues.append(_issue("ERROR", "SINGLE_PERSON_IMAGE3_NOT_CHAR", unit_id, f"单具名角色镜头 Image 3 须为单人角色卡(_肖像/_主体): {ref2}"))
            elif whitelist and ref2 not in whitelist:
                issues.append(_issue("WARN", "IMAGE3_NOT_IN_WHITELIST", unit_id, f"Image 3 未在角色白名单中: {ref2}"))
    elif effective_named >= 2:
        if len(refs) < 3:
            issues.append(_issue("ERROR", "MULTI_PERSON_MISSING_IMAGE3", unit_id, "多具名角色镜头缺少 Image 3 角色合集图"))
        else:
            ref2 = str(refs[2]).replace("\\", "/")
            if "角色合集缓存/合集_" not in ref2:
                issues.append(_issue("ERROR", "MULTI_CHAR_MUST_USE_COMPOSITE", unit_id, f"多名具名角色同框 Image 3 须走角色合集缓存: {ref2}"))


def _check_video_track(
    unit_id: str,
    seg: dict[str, Any],
    banned_names: list[str],
    issues: list[dict[str, str]],
    *,
    target_aspect_ratio: str | None = None,
    allow_locked_small_handle: bool = False,
) -> None:
    model = str(seg.get("video_model") or "")
    route = str(seg.get("model_route") or "")
    vprompt = str(seg.get("video_prompt") or "")
    for retired in RETIRED_MODELS:
        if retired.lower() in model.lower() or retired.lower() in route.lower():
            issues.append(_issue("ERROR", "RETIRED_MODEL_BANNED", unit_id, f"路由命中停服模型: {retired}"))
    combined_model = f"{model} {route}".lower()
    if "veo 3.1" in combined_model:
        gen_dur = seg.get("gen_duration_sec")
        if gen_dur is not None:
            if not (
                type(gen_dur) in (int, float)
                and math.isfinite(gen_dur)
                and any(abs(float(gen_dur) - allowed) < 1e-6 for allowed in (4.0, 6.0, 8.0))
            ):
                issues.append(_issue("ERROR", "VEO_INVALID_DURATION", unit_id, f"Veo 3.1 生成时长 gen_duration_sec={gen_dur} 非法（仅限 4/6/8s，其余请改用 Omni Flash 1.2）"))
        if (
            isinstance(gen_dur, (int, float))
            and not isinstance(gen_dur, bool)
            and any(abs(float(gen_dur) - d) < 1e-6 for d in (4.0, 6.0))
        ):
            vmode = str(seg.get("video_mode") or "").lower()
            chars = seg.get("characters") or seg.get("characters_in_shot") or []
            if "ingredients" in vmode or (isinstance(chars, list) and any(chars)):
                issues.append(_issue("ERROR", "VEO_4S_6S_INGREDIENTS_FORBIDDEN", unit_id, f"Veo 3.1 {int(round(float(gen_dur)))}s 档位禁用 Ingredients 或具名角色卡（请改为 video_mode='Frames' 且 0 角色，或改路由 Omni Flash 1.2）"))
    raw_handles = seg.get("handles_sec", 0)
    if type(raw_handles) not in (int, float) or not math.isfinite(raw_handles) or raw_handles < 0:
        issues.append(_issue("ERROR", "INVALID_HANDLES", unit_id, "handles_sec 须为有限非负数"))
        return
    handles = raw_handles
    allow_handle_lock = allow_locked_small_handle and handles <= 1.0
    if handles > 0 and seg.get("need_tail_frame") is True and not allow_handle_lock:
        issues.append(_issue("ERROR", "W2_HANDLES_TAIL_CONFLICT", unit_id, "有 Handles 余量时不可同时要求尾帧"))
    vassets = seg.get("video_assets") if isinstance(seg.get("video_assets"), dict) else {}
    if handles > 0 and vassets.get("end_frame") and not allow_handle_lock:
        issues.append(_issue("ERROR", "HANDLES_END_FRAME_FORBIDDEN", unit_id, "有 Handles 余量时禁止挂载 end_frame"))
    if _HOLD_POSTURE_RE.search(vprompt):
        issues.append(_issue("ERROR", "HOLD_POSTURE_FORBIDDEN", unit_id, "Handles 尾段严禁 Hold posture / Hold final pose"))
    if vprompt:
        _check_text_common(vprompt, unit_id, banned_names, issues, allow_cjk=True)
        if target_aspect_ratio:
            _check_aspect_ratio(
                unit_id,
                seg,
                target_aspect_ratio,
                issues,
                require_field=False,
                text_fields=("video_prompt",),
            )
    dialogue = seg.get("dialogue_lines", [])
    if not isinstance(dialogue, list):
        issues.append(_issue("ERROR", "INVALID_DIALOGUE_LINES", unit_id, "dialogue_lines 须为列表"))
        return
    for idx, dl in enumerate(dialogue):
        if not isinstance(dl, dict):
            issues.append(_issue("ERROR", "INVALID_DIALOGUE_ITEM", unit_id, f"dialogue_lines[{idx}] 须为对象"))
            continue
        routing = dl.get("tts_routing")
        if routing is not None and not isinstance(routing, str):
            issues.append(_issue("ERROR", "INVALID_TTS_ROUTING", unit_id, f"dialogue_lines[{idx}].tts_routing 须为字符串"))
            continue
        if "latentsync" in str(routing or "").lower():
            issues.append(_issue("ERROR", "LATENTSYNC_FORBIDDEN", unit_id, f"V4.9 停用 LatentSync: {routing}"))


def _check_local_p1_warnings(
    unit_id: str,
    seg: dict[str, Any],
    bible_seg: dict[str, Any] | None,
    doc: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    """Run zero-quota deterministic checks; findings are warnings only."""
    scene_states: dict[str, str] = {}
    for root_key in ("style_and_cast", "bible"):
        root = doc.get(root_key)
        if not isinstance(root, dict):
            continue
        scenes = root.get("scenes")
        if isinstance(scenes, dict):
            for key, scene in scenes.items():
                if not isinstance(scene, dict):
                    continue
                state = str(scene.get("scene_state") or "").strip()
                if not state:
                    continue
                sid = str(scene.get("scene_id") or "").strip()
                sname = str(scene.get("scene_name") or "").strip()
                for alias in (str(key).strip(), sid, sname, f"{sid}_{sname}" if sid and sname and not sname.startswith(f"{sid}_") else ""):
                    if alias:
                        scene_states[alias] = state
        elif isinstance(scenes, list):
            for scene in scenes:
                if not isinstance(scene, dict):
                    continue
                state = str(scene.get("scene_state") or "").strip()
                if not state:
                    continue
                sid = str(scene.get("scene_id") or "").strip()
                sname = str(scene.get("scene_name") or scene.get("scene") or scene.get("id") or "").strip()
                for alias in (sid, sname, f"{sid}_{sname}" if sid and sname and not sname.startswith(f"{sid}_") else ""):
                    if alias:
                        scene_states[alias] = state
    scene = str((bible_seg or {}).get("scene") or (bible_seg or {}).get("scene_name") or seg.get("scene") or seg.get("scene_name") or "").strip()
    seg_state = str(seg.get("scene_state") or "").strip()
    master_state = scene_states.get(scene, "")
    if seg_state and master_state and seg_state != master_state:
        issues.append(_issue("WARN", "SCENE_STATE_MISMATCH", unit_id, f"段落 scene_state={seg_state} 与场景母图 scene_state={master_state} 不一致"))

    duration_values = [seg.get("duration_sec"), seg.get("gen_duration_sec")]
    durations = [float(x) for x in duration_values if type(x) in (int, float) and math.isfinite(x)]
    relative_upper = max(durations) + 0.5 if durations else 0.5
    global_start = seg.get("start_sec")
    global_end = seg.get("end_sec")
    global_bounds = None
    if type(global_start) in (int, float) and type(global_end) in (int, float):
        if math.isfinite(global_start) and math.isfinite(global_end):
            global_bounds = (float(global_start) - 0.5, float(global_end) + 0.5)
    dialogue = seg.get("dialogue_lines")
    if not isinstance(dialogue, list):
        return
    for index, line in enumerate(dialogue):
        if not isinstance(line, dict):
            continue
        start, end = line.get("start_sec"), line.get("end_sec")
        if type(start) not in (int, float) or type(end) not in (int, float):
            continue
        if not math.isfinite(start) or not math.isfinite(end):
            continue
        if end < start:
            issues.append(_issue("WARN", "DIALOGUE_TIME_OUT_OF_BOUNDS", unit_id, f"dialogue_lines[{index}] end_sec 小于 start_sec"))
            continue
        relative_ok = -0.5 <= start <= relative_upper and -0.5 <= end <= relative_upper
        global_ok = global_bounds is not None and global_bounds[0] <= start and end <= global_bounds[1]
        if not relative_ok and not global_ok:
            issues.append(_issue("WARN", "DIALOGUE_TIME_OUT_OF_BOUNDS", unit_id, f"dialogue_lines[{index}] 时间不在段内相对秒数或全集全局秒数范围"))


def registered_character_aliases(style_cast: dict[str, Any] | None) -> set[str]:
    """Return every registered character identifier/name from style_and_cast.json."""
    aliases: set[str] = set()
    if not isinstance(style_cast, dict):
        return aliases
    chars = style_cast.get("characters")
    if isinstance(chars, dict):
        for key, info in chars.items():
            if isinstance(key, str) and key.strip():
                aliases.add(key.strip())
            if isinstance(info, dict):
                for field in ("role_id", "character_id", "name", "new_name", "original_name"):
                    val = info.get(field)
                    if isinstance(val, str) and val.strip():
                        aliases.add(val.strip())
                rid = str(info.get("role_id") or info.get("character_id") or "").strip()
                cname = str(info.get("new_name") or info.get("name") or "").strip()
                if rid and cname:
                    aliases.add(f"{rid}_{cname}")
    elif isinstance(chars, list):
        for info in chars:
            if not isinstance(info, dict):
                continue
            for field in ("role_id", "character_id", "name", "new_name", "original_name"):
                val = info.get(field)
                if isinstance(val, str) and val.strip():
                    aliases.add(val.strip())
            rid = str(info.get("role_id") or info.get("character_id") or "").strip()
            cname = str(info.get("new_name") or info.get("name") or "").strip()
            if rid and cname:
                aliases.add(f"{rid}_{cname}")
    return aliases


def resolve_frame_named_chars(
    bible_seg: dict[str, Any] | None,
    seg: dict[str, Any] | None,
    frame: dict[str, Any] | None,
    *,
    is_tail: bool = False,
    registered_chars: set[str] | None = None,
) -> list[str] | None:
    """Resolve frame-level named cast without bypassing the bible/registered character lock."""
    def chars(obj: dict[str, Any] | None) -> list[str] | None:
        if not isinstance(obj, dict):
            return None
        for key in ("characters_in_shot", "characters"):
            value = obj.get(key)
            if isinstance(value, list):
                return value
        return None

    bible_chars = chars(bible_seg)
    frame_chars = chars(frame)
    if frame_chars is None and not is_tail:
        frame_chars = chars(seg)
    if is_tail:
        return frame_chars if frame_chars is not None else bible_chars
    if frame_chars is None:
        return bible_chars
    if bible_chars is None:
        return frame_chars
    bible_names = {x.strip() for x in bible_chars if isinstance(x, str) and x.strip()}
    frame_names = {x.strip() for x in frame_chars if isinstance(x, str) and x.strip()}
    if frame_names <= bible_names:
        return frame_chars
    if registered_chars is not None and frame_names and frame_names <= registered_chars:
        return frame_chars
    return bible_chars


def build_scene_master_index(
    style_cast: dict[str, Any],
    bible: dict[str, Any],
) -> tuple[dict[str, str], set[str]]:
    """Map scene_id, scene_name, style_cast dict key, and '<scene_id>_<scene_name>' to master_path.

    Returns (alias_to_master, ambiguous_aliases). Never silently picks one when aliases collide.
    """
    alias_paths: dict[str, set[str]] = {}

    def _register(alias: Any, master: Any) -> None:
        a = str(alias or "").strip()
        m = str(master or "").replace("\\", "/").strip()
        if a and m:
            alias_paths.setdefault(a, set()).add(m)

    sc_scenes = style_cast.get("scenes") if isinstance(style_cast, dict) else None
    if isinstance(sc_scenes, dict):
        for key, info in sc_scenes.items():
            if not isinstance(info, dict):
                continue
            mp = info.get("master_path") or info.get("master_ref")
            if not mp:
                continue
            _register(key, mp)
            sid = str(info.get("scene_id") or "").strip()
            sname = str(info.get("scene_name") or "").strip()
            _register(sid, mp)
            _register(sname, mp)
            if sid and sname and not sname.startswith(f"{sid}_"):
                _register(f"{sid}_{sname}", mp)
    b_scenes = bible.get("scenes") if isinstance(bible, dict) else None
    if isinstance(b_scenes, list):
        for info in b_scenes:
            if not isinstance(info, dict):
                continue
            mp = info.get("master_ref") or info.get("master_path")
            if not mp:
                continue
            sid = str(info.get("scene_id") or "").strip()
            sname = str(info.get("scene_name") or "").strip()
            _register(sid, mp)
            _register(sname, mp)
            if sid and sname and not sname.startswith(f"{sid}_"):
                _register(f"{sid}_{sname}", mp)

    resolved: dict[str, str] = {}
    ambiguous: set[str] = set()
    for alias, paths_set in alias_paths.items():
        if len(paths_set) == 1:
            resolved[alias] = next(iter(paths_set))
        elif len(paths_set) > 1:
            ambiguous.add(alias)
    return resolved, ambiguous


def _build_asset_whitelist(style_cast: dict[str, Any], bible: dict[str, Any]) -> set[str]:
    wl: set[str] = set()
    for src in (style_cast, bible):
        chars = src.get("characters")
        char_items = chars.values() if isinstance(chars, dict) else (chars if isinstance(chars, list) else [])
        for info in char_items:
            if isinstance(info, dict):
                for key in ("portrait_path", "subject_path", "portrait_ref", "subject_ref"):
                    if info.get(key):
                        wl.add(str(info[key]).replace("\\", "/"))
        scenes = src.get("scenes")
        scene_items = scenes.values() if isinstance(scenes, dict) else (scenes if isinstance(scenes, list) else [])
        for info in scene_items:
            if isinstance(info, dict):
                for key in ("master_path", "master_ref"):
                    if info.get(key):
                        wl.add(str(info[key]).replace("\\", "/"))
    return wl


def _check_stage_a_unit(
    unit: dict[str, Any],
    banned_names: list[str],
    issues: list[dict[str, str]],
    *,
    target_aspect_ratio: str | None = None,
    require_aspect_ratio_field: bool = False,
) -> str:
    uid = str(unit.get("unit_id") or unit.get("unit") or "stage_a_unknown")
    _check_visual_spec_and_prompt(
        uid,
        unit,
        banned_names,
        issues,
        target_aspect_ratio=target_aspect_ratio,
        require_aspect_ratio_field=require_aspect_ratio_field,
    )
    utype = str(unit.get("type") or unit.get("asset_type") or "")
    refs = unit.get("image_refs") if isinstance(unit.get("image_refs"), list) else []
    if utype in ("character_portrait", "scene") and refs:
        issues.append(_issue("ERROR", "STAGE_A_WAVE1_REFS_NONEMPTY", uid, f"Wave 1 {utype} 的 image_refs 须为空"))
    elif utype == "character_subject" and (len(refs) != 1 or not str(refs[0]).endswith("_肖像.png")):
        issues.append(_issue("ERROR", "STAGE_A_SUBJECT_BAD_REF", uid, f"角色主体须仅引用对应 _肖像.png: {refs}"))
    return uid


def lint_episode_p1(paths: EpisodePaths, *, allow_partial: bool = False) -> dict[str, Any]:
    issues: list[dict[str, str]] = []
    bible = read_json(paths.work_dir / "episode_director_bible.json")
    style_cast = read_json(paths.work_dir / "style_and_cast.json")
    if not isinstance(bible, dict):
        issues.append(_issue("ERROR", "MISSING_BIBLE", "episode", "缺少 episode_director_bible.json"))
        bible = {}
    if not isinstance(style_cast, dict):
        issues.append(_issue("ERROR", "MISSING_STYLE_CAST", "episode", "缺少 style_and_cast.json"))
        style_cast = {}

    banned_names = _extract_banned_names(bible)
    explicit_ar = resolve_explicit_project_aspect_ratio(paths, bible=bible, style_cast=style_cast)
    target_ar = explicit_ar
    whitelist = _build_asset_whitelist(style_cast, bible)
    scene_index, ambiguous_scenes = build_scene_master_index(style_cast, bible)
    bible_segs_by_id = {
        str(s.get("segment")): s
        for s in (bible.get("segments") or [])
        if isinstance(s, dict) and s.get("segment")
    }
    expected_ms_ids = [
        str(ms.get("micro_scene_id") or ms.get("id"))
        for ms in (bible.get("micro_scenes") or [])
        if isinstance(ms, dict) and (ms.get("micro_scene_id") or ms.get("id"))
    ]

    # Check Stage A units from standalone stage_a_prompts.json and embedded stage_a_units
    seen_stage_a: set[str] = set()
    stage_a_doc = read_json(paths.work_dir / "stage_a_prompts.json")
    if isinstance(stage_a_doc, dict) and isinstance(stage_a_doc.get("units"), list):
        for unit in stage_a_doc["units"]:
            if isinstance(unit, dict):
                uid = _check_stage_a_unit(
                    unit,
                    banned_names,
                    issues,
                    target_aspect_ratio=target_ar,
                    require_aspect_ratio_field=bool(explicit_ar),
                )
                seen_stage_a.add(uid)

    # Check micro-scene files
    ms_files = sorted(list(paths.work_dir.glob("scene_prompts_s*.json")) + list(paths.work_dir.glob("ms_*.json")))
    if not ms_files:
        issues.append(_issue("ERROR", "MISSING_MICRO_SCENES", "episode", "未找到任何 scene_prompts_s*.json / ms_*.json"))
    checked_segments = 0
    seen_ms_ids: dict[str, str] = {}
    seen_segments: dict[str, int] = {}
    checked_seg_records: list[tuple[str, str, dict[str, Any], dict[str, Any] | None, list[str]]] = []
    for fp in ms_files:
        doc = read_json(fp)
        if not isinstance(doc, dict):
            issues.append(_issue("ERROR", "INVALID_JSON", fp.name, "微场次文件不是合法 JSON 对象"))
            continue
        ms_id = str(doc.get("micro_scene_id") or "").strip()
        if ms_id:
            if ms_id in seen_ms_ids:
                issues.append(_issue("ERROR", "DUPLICATE_MICRO_SCENE_FILE", ms_id, f"同一微场次存在多份文件: {seen_ms_ids[ms_id]} vs {fp.name}"))
            else:
                seen_ms_ids[ms_id] = fp.name
        if isinstance(doc.get("stage_a_units"), list):
            for unit in doc["stage_a_units"]:
                if isinstance(unit, dict):
                    uid = str(unit.get("unit_id") or unit.get("unit") or "stage_a_unknown")
                    if uid not in seen_stage_a:
                        _check_stage_a_unit(
                            unit,
                            banned_names,
                            issues,
                            target_aspect_ratio=target_ar,
                            require_aspect_ratio_field=bool(explicit_ar),
                        )
                        seen_stage_a.add(uid)
        segs = doc.get("segments") if isinstance(doc.get("segments"), list) else []
        if not segs:
            issues.append(_issue("ERROR", "EMPTY_SEGMENTS", fp.name, "segments 为空"))
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            sid = str(seg.get("segment") or "").strip()
            uid = str(seg.get("first_frame_unit_id") or f"{sid or 'seg'}_{seg.get('shot', 'shot')}_首帧")
            checked_segments += 1
            if sid:
                seen_segments[sid] = seen_segments.get(sid, 0) + 1
                if seen_segments[sid] > 1:
                    issues.append(_issue("ERROR", "DUPLICATE_SEGMENT", sid, f"段号重复出现: {sid}"))
                if bible_segs_by_id and sid not in bible_segs_by_id:
                    issues.append(_issue("ERROR", "UNEXPECTED_SEGMENT", sid, f"段号不在圣经预期列表中: {sid}"))
            bseg = bible_segs_by_id.get(sid)
            is_chained, has_camera_anchor, lock_end, _ = _seg_same_shot_flags(seg, bseg)
            allow_frame_anchor = is_chained or has_camera_anchor
            _check_local_p1_warnings(uid, seg, bseg, {"style_and_cast": style_cast, "bible": bible}, issues)
            reg_char_set = registered_character_aliases(style_cast)
            named_chars = resolve_frame_named_chars(bseg, seg, seg, is_tail=False, registered_chars=reg_char_set)
            checked_seg_records.append((sid, uid, seg, bseg, named_chars))
            _check_visual_spec_and_prompt(
                uid,
                seg,
                banned_names,
                issues,
                target_aspect_ratio=target_ar,
                require_aspect_ratio_field=False,
            )
            _check_shot_image_refs(
                uid,
                seg,
                paths,
                whitelist,
                issues,
                is_tail=False,
                named_chars=named_chars,
                allow_frame_anchor_in_image2=allow_frame_anchor,
            )
            seg_scene = str((bseg or {}).get("scene") or (bseg or {}).get("scene_name") or seg.get("scene") or "").strip()
            refs = seg.get("image_refs")
            if seg_scene and isinstance(refs, list) and len(refs) >= 2:
                actual_ref1 = str(refs[1]).replace("\\", "/")
                if allow_frame_anchor and _is_same_shot_frame_anchor(actual_ref1):
                    pass
                elif seg_scene in ambiguous_scenes:
                    issues.append(_issue("ERROR", "AMBIGUOUS_SCENE_ALIAS", uid, f"场景标识存在歧义: {seg_scene}"))
                elif seg_scene in scene_index:
                    expected_master = scene_index[seg_scene]
                    if actual_ref1 != expected_master:
                        issues.append(_issue(
                            "ERROR",
                            "IMAGE2_SCENE_MISMATCH",
                            uid,
                            f"首帧 Image 2({actual_ref1}) 与本段场景母图({expected_master})不符",
                        ))
            _check_video_track(
                uid,
                seg,
                banned_names,
                issues,
                target_aspect_ratio=target_ar,
                allow_locked_small_handle=(lock_end or is_chained),
            )
            raw_tail_flag = seg.get("need_tail_frame")
            if "need_tail_frame" in seg and type(raw_tail_flag) is not bool:
                issues.append(_issue("ERROR", "TAIL_FLAG_TYPE", uid, "need_tail_frame 须为布尔值"))
            elif raw_tail_flag is True:
                tf = seg.get("tail_frame")
                if not isinstance(tf, dict):
                    issues.append(_issue("ERROR", "TAIL_MISSING", uid, "need_tail_frame=true 但缺少合法 tail_frame 对象"))
                else:
                    tuid = str(tf.get("unit_id") or uid.replace("_首帧", "_尾帧"))
                    t_named = resolve_frame_named_chars(bseg, seg, tf, is_tail=True, registered_chars=reg_char_set)
                    _check_visual_spec_and_prompt(
                        tuid,
                        tf,
                        banned_names,
                        issues,
                        target_aspect_ratio=target_ar,
                        require_aspect_ratio_field=False,
                    )
                    _check_shot_image_refs(
                        tuid,
                        tf,
                        paths,
                        whitelist,
                        issues,
                        is_tail=True,
                        named_chars=t_named,
                        allow_frame_anchor_in_image2=(allow_frame_anchor or bool(tf.get("camera_anchor_unit_id") or tf.get("camera_anchor_path"))),
                    )

    # Cross-segment same-shot & chained-continuity checks
    parent_shot_char_tier: dict[tuple[str, tuple[str, ...]], tuple[str, str]] = {}
    for idx_rec, (sid, uid, seg, bseg, named_chars) in enumerate(checked_seg_records):
        is_chained, has_camera_anchor, _, parent_shot_id = _seg_same_shot_flags(seg, bseg)
        if is_chained and idx_rec > 0:
            prev_sid, _, prev_seg, _, _ = checked_seg_records[idx_rec - 1]
            if prev_seg.get("need_tail_frame") is False:
                issues.append(_issue(
                    "ERROR",
                    "CHAIN_PREV_MISSING_TAIL",
                    uid,
                    f"链式续镜 {sid} 依赖前段 {prev_sid} 尾帧，但前段 need_tail_frame=false",
                ))
            refs = seg.get("image_refs") if isinstance(seg.get("image_refs"), list) else []
            ref1 = str(refs[1]).replace("\\", "/") if len(refs) >= 2 else ""
            prompt_str = str(seg.get("image_prompt") or "").lstrip()
            locked_reuse = bool(
                seg.get("reuse_prev_end")
                or has_camera_anchor
                or _is_same_shot_frame_anchor(ref1)
                or prompt_str.startswith("REUSE_PREV_FINAL_LAST_FRAME")
            )
            if not locked_reuse and ("场景参考/" in ref1 or ref1.endswith("_母图.png")):
                issues.append(_issue(
                    "WARN",
                    "CHAIN_FIRST_NOT_LOCKED_TO_PREV_OR_ANCHOR",
                    uid,
                    f"链式续镜 {sid} 仍独立以空场景母图({ref1})作 Image 2，未启用 reuse_prev_end 或同镜锚点帧，易导致背景跳帧",
                ))
        if parent_shot_id and len(named_chars) == 1:
            refs = seg.get("image_refs") if isinstance(seg.get("image_refs"), list) else []
            if len(refs) >= 3:
                ref2 = str(refs[2]).replace("\\", "/")
                tier = "_肖像" if ref2.endswith("_肖像.png") else ("_主体" if ref2.endswith("_主体.png") else "")
                if tier:
                    cast_key = (parent_shot_id, tuple(sorted(named_chars)))
                    prev_entry = parent_shot_char_tier.get(cast_key)
                    if prev_entry is None:
                        parent_shot_char_tier[cast_key] = (tier, uid)
                    elif prev_entry[0] != tier:
                        issues.append(_issue(
                            "WARN",
                            "SAME_SHOT_CHAR_REF_TIER_DRIFT",
                            uid,
                            f"同镜 {parent_shot_id} 角色卡层级漂移：{prev_entry[1]} 使用 {prev_entry[0]}，本段切换为 {tier}，易引发景别/背景跳变",
                        ))

    if not seen_stage_a:
        issues.append(_issue("ERROR", "MISSING_STAGE_A_UNITS", "episode", "缺少有效 Stage A 单元（stage_a_prompts.json 或内嵌 stage_a_units）"))

    missing_ms = [m for m in expected_ms_ids if m not in seen_ms_ids] if expected_ms_ids else []
    missing_segs = [s for s in bible_segs_by_id if s not in seen_segments] if bible_segs_by_id else []
    complete = not missing_ms and not missing_segs and bool(ms_files)
    if not allow_partial:
        if missing_ms:
            issues.append(_issue("ERROR", "MISSING_MICRO_SCENES_COVERAGE", "episode", f"缺少预期微场次交付文件 ({len(missing_ms)}/{len(expected_ms_ids)}): {missing_ms}"))
        if missing_segs:
            issues.append(_issue("ERROR", "MISSING_SEGMENTS_COVERAGE", "episode", f"缺少圣经预期段号 ({len(missing_segs)}/{len(bible_segs_by_id)}): {missing_segs}"))

    err_count = sum(1 for x in issues if x["level"] == "ERROR")
    warn_count = sum(1 for x in issues if x["level"] == "WARN")
    return {
        "episode": paths.episode,
        "passed": err_count == 0,
        "complete": complete,
        "missing_micro_scenes": missing_ms,
        "missing_segments": missing_segs,
        "error_count": err_count,
        "warning_count": warn_count,
        "checked_stage_a_units": len(seen_stage_a),
        "checked_segments": checked_segments,
        "micro_scene_files": [f.name for f in ms_files],
        "issues": issues,
    }
