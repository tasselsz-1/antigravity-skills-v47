#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V4.7 Google Flow 投喂规划器与波次看板渲染器 (flow_plan_builder.py)
- 解析《第三棒_视频推流投喂总表.json》与权威路由表 cuts.csv
- 清洗/抽取英文 Flow 提示词，强制校验占位符与本地素材文件存在性
- 调用 v41_batch_guards.validate_flow_segment_rule 执刑 V4.7 全部硬规则（含 2026-12-05 日落门禁）
- 拼装精确的 gflow CLI 参数（i2v / r2v / Handles 死律 A / --reference-entity 成对绑定）
- 按 batch_size 分波并渲染 flow_progress.md 进度与续跑命令看板
"""

from __future__ import annotations

import csv
import hashlib
import os
import re
import warnings
from pathlib import Path
from typing import Any

from _sop_fallback import (
    DEFAULT_MAX_CREDITS_MAP as _FALLBACK_DEFAULT_MAX_CREDITS_MAP,
    EST_CREDITS_MAP as _FALLBACK_EST_CREDITS_MAP,
    MODEL_ALIAS_MAP as _FALLBACK_MODEL_ALIAS_MAP,
    R2V_MAX_REFS as _FALLBACK_R2V_MAX_REFS,
)
from flow_project_index import (
    get_project_characters,
    load_project_index,
)
from flow_traffic_guard import DEFAULT_GLOBAL_LOCK_PATH, iso_now, load_json_safe
from v41_batch_guards import classify_flow_model, validate_flow_segment_rule

_FPB_FALLBACK_WARNED = False


def _load_model_tables_from_registry() -> dict[str, Any]:
    global _FPB_FALLBACK_WARNED
    defaults = {
        "model_alias_map": dict(_FALLBACK_MODEL_ALIAS_MAP),
        "est_credits_map": dict(_FALLBACK_EST_CREDITS_MAP),
        "default_max_credits_map": dict(_FALLBACK_DEFAULT_MAX_CREDITS_MAP),
        "r2v_max_refs": dict(_FALLBACK_R2V_MAX_REFS),
    }
    try:
        import sop_registry as _sop_reg
        return _sop_reg.get_video_model_tables_safe(defaults)
    except Exception as exc:
        if not _FPB_FALLBACK_WARNED:
            _FPB_FALLBACK_WARNED = True
            warnings.warn(f"[flow_plan_builder] 无法加载 sop_registry ({exc})，回退硬编码模型表", RuntimeWarning, stacklevel=2)
        return defaults


_INIT_MODEL_TABLES = _load_model_tables_from_registry()
MODEL_ALIAS_MAP: dict[str, str] = _INIT_MODEL_TABLES["model_alias_map"]
EST_CREDITS_MAP: dict[str, float] = _INIT_MODEL_TABLES["est_credits_map"]
DEFAULT_MAX_CREDITS_MAP: dict[str, int] = _INIT_MODEL_TABLES["default_max_credits_map"]
R2V_MAX_REFS: dict[str, int] = _INIT_MODEL_TABLES["r2v_max_refs"]

_SPEAK_RE = re.compile(
    r"(?i)(?:speaks?\s+in\s+(?:clear\s+)?mandarin(?:\s+chinese)?|speaking\s+chinese|delivering\s+spoken\s+dialogue)"
)
_PLACEHOLDER_RE = re.compile(r"(\{\{[A-Z0-9_]+\}\}|【待填[^】]*】)")
_PLACEHOLDER_PATH_RE = re.compile(
    r"(\{\{[A-Z0-9_]+\}\}|【待填[^】]*】|角色\d+_角色名|角色新姓名)"
)
_EXEMPT_TAIL_TOKENS = {"", "none", "null", "n/a", "exempted_no_tail_frame_needed"}
_AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg"}
_JSON_FENCE_RE = re.compile(r"```json\s*\n.*?```", flags=re.S | re.I)
_ENGLISH_SECTION_HDR_RE = re.compile(
    r"(?im)^#{1,6}\s+(?:English\b[^\n]*|[^\n]*Google\s+Flow[^\n]*Prompt[^\n]*)$"
)
_ANY_MD_HDR_RE = re.compile(r"(?m)^#{1,6}\s+")
_META_LINE_RE = re.compile(
    r"^(?:[-*•]\s*)?(?:\*\*)?(?:时间区间|镜头\d+|原时长|生成时长|台词|对白|旁白|中文提示词|即梦提示词|"
    r"备注|挂载图片|首帧|尾帧|Model|Scene|Route|Mode)\b(?:\*\*)?\s*[:：]",
    flags=re.I,
)
_ZH_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")

_REALTIME_PACING_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bdrifts\s+very\s+slowly\b", re.IGNORECASE), "moves steadily"),
    (re.compile(r"\bvery\s+slowly\b", re.IGNORECASE), "steadily"),
    (re.compile(r"\bglides\s+slowly\b", re.IGNORECASE), "glides steadily"),
    (re.compile(r"\bpans\s+slowly\b", re.IGNORECASE), "pans steadily"),
    (re.compile(r"\btilts\s+slowly\b", re.IGNORECASE), "tilts steadily"),
    (re.compile(r"\bturns\s+(his|her|their)\s+head\s+slowly\b", re.IGNORECASE), r"turns \1 head naturally"),
    (re.compile(r"\bslow\s+steady\b", re.IGNORECASE), "natural-pace steady"),
    (re.compile(r"\bslow\s+forward\b", re.IGNORECASE), "steady natural-pace forward"),
    (re.compile(r"\bslow\s+upward\b", re.IGNORECASE), "steady natural-pace upward"),
    (re.compile(r"\bslow\s+slight\b", re.IGNORECASE), "steady slight"),
    (re.compile(r"\bslow\s+right\s+pan\b", re.IGNORECASE), "steady right pan"),
    (re.compile(r"\barcs\s+gently\b", re.IGNORECASE), "arcs smoothly at natural speed"),
    (re.compile(r"\bgentle\s+descent\b", re.IGNORECASE), "steady descent"),
    (re.compile(r"\bstrolling\b", re.IGNORECASE), "walking briskly"),
    (re.compile(r"\bstroll\b", re.IGNORECASE), "walk briskly"),
)
_REALTIME_LOCK_SUFFIX = (
    "Real-time 1x documentary playback speed, crisp natural motion physics, strictly no slow motion."
)
_SHORT_KINETIC_SUFFIX = (
    "Immediate kinetic action starting at 0.0s with full real-time urgency, no sluggish build-up."
)


def _replace_preserve_case(pattern: re.Pattern[str], repl: str, text: str) -> str:
    def _cb(m: re.Match[str]) -> str:
        out = m.expand(repl)
        matched = m.group(0)
        if matched and matched[0].isupper() and out:
            out = out[0].upper() + out[1:]
        return out

    return pattern.sub(_cb, text)


def _enforce_realtime_pacing(prompt: str, actual_dur: float, gen_dur: int) -> str:
    """推流计划层防慢动作原速锁：安全词边界去慢词 + 全局实拍原速硬锁 + 短镜头快起势锁。"""
    text = str(prompt or "").strip()
    if not text:
        return text

    _ = int(gen_dur)
    for pat, repl in _REALTIME_PACING_RULES:
        text = _replace_preserve_case(pat, repl, text)

    if "no slow motion" not in text.lower():
        text = f"{text} {_REALTIME_LOCK_SUFFIX}"

    if float(actual_dur) <= 3.5 and "immediate kinetic action" not in text.lower():
        text = f"{text} {_SHORT_KINETIC_SUFFIX}"

    return re.sub(r"\s+", " ", text).strip()


def _is_placeholder_path(raw_path: str) -> bool:
    return bool(_PLACEHOLDER_PATH_RE.search(str(raw_path or "")))


def _is_tail_frame_ref(raw_path: str, last_raw: str = "") -> bool:
    s = str(raw_path or "").strip().replace("\\", "/")
    if not s or s.lower() in _EXEMPT_TAIL_TOKENS:
        return False
    low = s.lower()
    if "_尾帧." in low or low.endswith("_尾帧"):
        return True
    lr = str(last_raw or "").strip().replace("\\", "/")
    if lr and lr.lower() not in _EXEMPT_TAIL_TOKENS:
        if low == lr.lower() or Path(s).name.lower() == Path(lr).name.lower():
            return True
    return False


def _video_mode_priority(mode: str) -> int:
    low = str(mode or "").strip().lower()
    if not low:
        return 0
    if "extend" in low:
        return 40
    if any(k in low for k in ("ingredients", "r2v", "多图")):
        return 30
    if "multimodal" in low:
        return 25
    if any(k in low for k in ("frames", "i2v")):
        return 10
    return 5


def _model_route_priority(route: str) -> int:
    low = str(route or "").strip().lower()
    if not low:
        return 0
    if any(k in low for k in ("seedance", "即梦", "jimeng")):
        return 40
    if "omni" in low and ("1.2" in low or "12" in low):
        return 30
    if "omni" in low:
        return 25
    if "veo" in low:
        return 10
    return 5


def _safe_float(val: Any) -> float | None:
    s = str(val if val is not None else "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def normalize_episode(ep: str) -> str:
    raw = str(ep or "").strip()
    m = re.search(r"(\d+)", raw)
    if not m:
        return raw or "第01集"
    return f"第{int(m.group(1)):02d}集"


def normalize_seg_id(seg: str) -> str:
    raw = str(seg or "").strip()
    m = re.search(r"(\d+)", raw)
    if not m:
        return raw
    return f"segment_{int(m.group(1)):02d}"


def resolve_episode_paths(project_root: Path, episode: str) -> dict[str, Path | None]:
    root = Path(project_root).resolve()
    ep_norm = normalize_episode(episode)
    work_dir = root / "中间文件" / "在制工作区" / ep_norm
    candidates = [
        root / "中间文件" / "原片分析" / ep_norm / "cuts.csv",
        work_dir / "cuts.csv",
        root / ep_norm / "cuts.csv",
    ]
    cuts_csv = next((p for p in candidates if p.is_file()), None)
    return {
        "project_root": root,
        "episode": Path(ep_norm),
        "work_dir": work_dir,
        "manifest_path": work_dir / "第三棒_视频推流投喂总表.json",
        "raw_video_dir": work_dir / "原始生成视频",
        "cuts_csv": cuts_csv,
        "plan_path": work_dir / "flow_run_plan.json",
        "state_path": work_dir / "flow_run_state.json",
        "project_index_path": work_dir / "flow_project_index.json",
        "neutral_refs_cache_dir": work_dir / "neutral_refs_cache",
        "log_path": work_dir / "flow_run_log.jsonl",
        "progress_md_path": work_dir / "flow_progress.md",
        "lock_path": DEFAULT_GLOBAL_LOCK_PATH,
    }


def load_cuts_csv(cuts_csv: Path | None) -> dict[str, dict[str, str]]:
    if not cuts_csv or not Path(cuts_csv).is_file():
        return {}
    grouped: dict[str, list[dict[str, str]]] = {}
    with Path(cuts_csv).open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            cleaned = {str(k).strip(): str(v).strip() for k, v in row.items() if k is not None}
            key_raw = (
                cleaned.get("segment_id")
                or cleaned.get("segment")
                or cleaned.get("seg_id")
                or cleaned.get("id")
                or cleaned.get("片段ID")
                or ""
            )
            if key_raw:
                seg_key = normalize_seg_id(key_raw)
                grouped.setdefault(seg_key, []).append(cleaned)

    out: dict[str, dict[str, str]] = {}
    for seg_key, rows in grouped.items():
        agg = dict(rows[0])
        agg["segment_id"] = seg_key
        agg["segment"] = seg_key

        # 确定性段级聚合：统计真实镜头数与总实际时长（多行累加，不让末行覆盖）
        explicit_shots = [int(v) for r in rows if (v := _safe_float(r.get("shot_count"))) is not None and v > 0]
        shot_count = max(len(rows), max(explicit_shots, default=len(rows)))
        agg["shot_count"] = str(shot_count)

        row_durs: list[float] = []
        for r in rows:
            s_t = _safe_float(r.get("start_sec"))
            e_t = _safe_float(r.get("end_sec"))
            if s_t is not None and e_t is not None and e_t > s_t:
                row_durs.append(e_t - s_t)
            else:
                d_v = _safe_float(r.get("actual_duration_sec") or r.get("duration_sec") or r.get("duration"))
                if d_v is not None and d_v > 0:
                    row_durs.append(d_v)
        actual_dur: float | None = round(sum(row_durs), 3) if row_durs else None
        if actual_dur is not None:
            agg["actual_duration_sec"] = f"{actual_dur:.3f}"
            agg["duration_sec"] = f"{actual_dur:.3f}"

        gen_durs = [v for r in rows if (v := _safe_float(r.get("gen_duration_sec"))) is not None and v > 0]
        gen_dur: float | None = max(gen_durs) if gen_durs else None
        if gen_dur is not None:
            agg["gen_duration_sec"] = f"{gen_dur:g}"

        # Handles 余量取显式最大值与 (gen_dur - actual_dur) 最大值，绝不被后行稀释
        trim_vals = [v for r in rows if (v := _safe_float(r.get("handles_trim_sec"))) is not None and v >= 0]
        if gen_dur is not None and actual_dur is not None:
            trim_vals.append(max(0.0, gen_dur - actual_dur))
        if trim_vals:
            agg["handles_trim_sec"] = f"{max(trim_vals):.3f}"

        # video_mode 按确定性优先级聚合（Extend > Ingredients/r2v > Multimodal > Frames）
        best_mode = ""
        best_mode_prio = -1
        for r in rows:
            vm = r.get("video_mode") or r.get("flow_mode") or r.get("mode") or ""
            prio = _video_mode_priority(vm)
            if prio > best_mode_prio:
                best_mode_prio = prio
                best_mode = vm
        if best_mode:
            agg["video_mode"] = best_mode

        # model_route 按确定性优先级聚合（Seedance > Omni 1.2 > Omni > Veo）
        best_route = ""
        best_route_prio = -1
        for r in rows:
            mr = r.get("model_route") or ""
            prio = _model_route_priority(mr)
            if prio > best_route_prio:
                best_route_prio = prio
                best_route = mr
        if best_route:
            agg["model_route"] = best_route

        # need_tail_frame：若任意行声明 true 则记 true，否则 false（Handles 死律 A 在下游硬拦截）
        tail_tokens = [str(r.get("need_tail_frame") or "").strip().lower() for r in rows if str(r.get("need_tail_frame") or "").strip()]
        if tail_tokens:
            agg["need_tail_frame"] = "true" if any(t in ("1", "true", "yes", "是") for t in tail_tokens) else "false"

        ext_vals = [v for r in rows if (v := _safe_float(r.get("extend_sec"))) is not None and v > 0]
        if ext_vals:
            agg["extend_sec"] = f"{max(ext_vals):g}"

        out[seg_key] = agg
    return out


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_asset_path(
    raw_path: str,
    project_root: Path,
    work_dir: Path,
    episode: str = "",
) -> Path | None:
    s = str(raw_path or "").strip()
    if not s or s.lower() in _EXEMPT_TAIL_TOKENS:
        return None
    if _is_placeholder_path(s):
        return None
    p = Path(s)
    if p.is_absolute():
        return p.resolve() if p.is_file() else None
    ep_norm = normalize_episode(episode) if episode else normalize_episode(work_dir.name)
    ep_dir = project_root / "分集" / ep_norm
    bases = [
        project_root,
        work_dir,
        ep_dir,
        ep_dir / "人物",
        ep_dir / "首尾及关键帧",
        project_root / "场景参考",
        project_root / "人物参考",
    ]
    for base in bases:
        cand = (base / p).resolve()
        if cand.is_file():
            return cand
    return None


_DEFAULT_HISTORICAL_NAME_MAP: dict[str, str] = {
    "Yang Huimin": "young female scout",
    "Xie Jinyuan": "battalion commander",
    "Sun Yuanliang": "division commander",
    "Chiang Kai-shek": "supreme commander",
    "Song Meiling": "madame envoy",
    "Zhang Zizhong": "army general",
    "Du Yuesheng": "local elder",
    "杨惠敏": "年轻女童军",
    "谢晋元": "守军团长",
    "孙元良": "师长",
    "蒋介石": "最高统帅",
    "蒋中正": "最高统帅",
}


def sanitize_historical_names_for_flow(
    prompt: str,
    name_map: dict[str, str] | None = None,
) -> str:
    """替换提示词中的真实历史人物姓名，避免触发 Google Flow 公众人物过滤。"""
    text = str(prompt or "")
    if not text:
        return text
    merged = dict(_DEFAULT_HISTORICAL_NAME_MAP)
    if name_map:
        for k, v in name_map.items():
            if str(k or "").strip():
                merged[str(k).strip()] = str(v)
    for src_name in sorted(merged.keys(), key=len, reverse=True):
        repl = merged[src_name]
        if re.fullmatch(r"[A-Za-z0-9_.\-\s]+", src_name):
            pat = re.compile(rf"(?i)\b{re.escape(src_name)}\b")
        else:
            pat = re.compile(re.escape(src_name))
        text = pat.sub(repl, text)
    return re.sub(r"\s+", " ", text).strip()


def extract_and_sanitize_flow_prompt(
    raw_body: str,
    fallback: str = "",
    allow_native_speech: bool = False,
) -> tuple[str, list[str]]:
    text = str(raw_body or "").strip() or str(fallback or "").strip()
    if not text:
        return "", ["提示词正文为空"]

    # 1. 彻底剥离 ```json ... ``` 资产元数据块（含 video_assets）
    stripped = _JSON_FENCE_RE.sub("\n", text)

    # 2. 若含英文提示词分节标题（如 ### English 7-Element Closed-Lip Prompt (Google Flow)），精准截取该节正文
    hdr_m = _ENGLISH_SECTION_HDR_RE.search(stripped)
    if hdr_m:
        tail = stripped[hdr_m.end():]
        next_hdr = _ANY_MD_HDR_RE.search(tail)
        candidate = tail[: next_hdr.start()].strip() if next_hdr else tail.strip()
    else:
        # 优先提取非 json 的 markdown 代码块（text/prompt/english）
        blocks = re.findall(r"```(?:text|prompt|english)?\s*\n(.*?)```", stripped, flags=re.S | re.I)
        candidate = "\n".join(b.strip() for b in blocks if b.strip()) if blocks else stripped

    cleaned_lines: list[str] = []
    for line in candidate.splitlines():
        st = line.strip()
        if not st or st.startswith("#") or st.startswith(">") or st.startswith("---") or st.startswith("```"):
            continue
        if _META_LINE_RE.match(st):
            continue
        # 过滤前导中文列表元数据行（如 "- 对应首帧 ..."），严禁误删含 [1. .. [7. 英文要素的正文
        is_chinese_bullet = re.match(r"^[-*•]\s+", st) and _ZH_CHAR_RE.search(st)
        is_prompt_element = re.search(r"\[\d+\.", st)
        is_native_dialogue = allow_native_speech and (
            _SPEAK_RE.search(st) or re.match(r"^[-*•]\s+\[\d+(?:\.\d+)?s?\s*[-–]", st)
        )
        if is_chinese_bullet and not (is_prompt_element or is_native_dialogue):
            continue
        cleaned_lines.append(st)

    prompt = re.sub(r"\s+", " ", " ".join(cleaned_lines)).strip()
    if not allow_native_speech:
        prompt = _SPEAK_RE.sub(
            "[Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only]",
            prompt,
        )
    errs: list[str] = []
    if not prompt:
        errs.append("清洗后 Flow 英文提示词为空")
    m = _PLACEHOLDER_RE.search(prompt)
    if m:
        errs.append(f"提示词仍含未填充占位符: {m.group(1)}")
    if "```" in prompt or '"video_assets"' in prompt or "video_assets" in prompt:
        errs.append("清洗后提示词仍残留 JSON/代码块元数据")
    if re.search(r"(?:时间区间|对应首帧|角色\d+_角色名)", prompt):
        errs.append("清洗后提示词仍残留中文元数据头或占位符")
    return prompt, errs


# 轻量提示词卫生规则（仅输出 warning，不阻断既有流程）：
# 1) 防文本渗漏：色温数值（如 3200K/5600K，避开 1K/2K/4K/8K 分辨率词）与十六进制色号可能被 Flow 烧入画面；
# 2) 防向后引用：独立生成无隐式记忆，写 "the same man / as before / still wet" 易导致换脸或衣物状态重置。
_PROMPT_TEXT_BLEED_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b[1-9]\d{2,4}\s?K\b"), "色温数值（如 3200K/5600K）可能发生文本渗漏烧入画面，建议改用自然语言光色描述"),
    (re.compile(r"#(?:[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})\b"), "十六进制色号可能发生文本渗漏烧入画面，建议改用自然颜色词"),
)
_PROMPT_BACKWARD_REF_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bfrom (?:segment|seg|shot)\s+\d+\b", re.I), "含跨段向后引用（独立生成无隐式记忆），请自包含写出当前客观状态"),
    (re.compile(r"\b(?:as|like|identical to|returns? to)\s+(?:in\s+)?(?:scene|segment|seg|shot)\s+\d+\b", re.I), "含跨镜向后引用，请自包含写出当前画面状态"),
    (re.compile(r"\bthe same (?:man|woman|person|character|boy|girl|soldier|child|vendor|trader|costume|prop|room|location)\b", re.I), "含 'the same X' 向后引用，请明确绑定参考图句柄或客观状态"),
    (re.compile(r"\b(?:as (?:before|established|previously|earlier)|same as (?:above|before|previous)|continuing from (?:before|the previous|earlier)|previously (?:seen|shown|established))\b", re.I), "含模糊向后引用，请直接写出当前完整视觉状态"),
    (re.compile(r"\bstill (?:wet|dirty|torn|bleeding|soaked|muddy)\b", re.I), "含 'still X' 隐式状态词，请改为当前客观状态描述（如 rain-soaked / mud-stained）"),
    (re.compile(r"(?:同上一镜|同前|如前所述|延续上一段|还是刚才|依然穿着刚才)"), "含中文向后引用，请直接自包含写出当前视觉状态"),
)


def lint_flow_prompt_hygiene(prompt: str) -> list[str]:
    """扫描 Flow 提示词中的高危文本渗漏与向后引用词，返回警告列表（零副作用）。"""
    text = str(prompt or "").strip()
    if not text:
        return []
    warns: list[str] = []
    for pat, hint in _PROMPT_TEXT_BLEED_RULES:
        m = pat.search(text)
        if m:
            warns.append(f"PROMPT_TEXT_BLEED({m.group(0)}): {hint}")
    for pat, hint in _PROMPT_BACKWARD_REF_RULES:
        m = pat.search(text)
        if m:
            warns.append(f"PROMPT_BACKWARD_REF({m.group(0)}): {hint}")
    return warns


def _map_model_alias(model_route: str) -> str:
    low = str(model_route or "").strip().lower()
    alias_map = (
        _load_model_tables_from_registry()["model_alias_map"]
        if (os.environ.get("SOP_DIR") or os.environ.get("SOP_DIR_OVERRIDE"))
        else MODEL_ALIAS_MAP
    )
    if low in alias_map:
        return alias_map[low]
    m_cls = classify_flow_model(model_route)
    if m_cls["is_omni_12"]:
        return "omni-1.2-flash"
    if m_cls["is_omni_11"]:
        return "omni-flash"
    if m_cls["is_veo_qual"]:
        return "veo-quality"
    if m_cls["is_veo_fast"]:
        return "veo-fast"
    if m_cls["is_veo_lite"]:
        return "veo-lite-lp" if re.search(r"(?:^|[\s_\-])lp(?:$|[\s_\-])", low) else "veo-lite"
    return ""


def _char_role_stem(path_str: str) -> str:
    stem = Path(str(path_str).replace("\\", "/")).stem
    for suf in ("_肖像", "_主体"):
        if stem.endswith(suf):
            return stem[: -len(suf)]
    return stem


def _extract_raw_refs(
    seg: dict[str, Any],
    *,
    tail_allowed: bool = True,
    last_raw: str = "",
    max_refs: int | None = None,
) -> list[str]:
    explicit_neutral = seg.get("neutral_refs") or []
    raw_list = (
        explicit_neutral
        or seg.get("ref_images")
        or seg.get("mounted_refs")
        or seg.get("reference_images")
        or seg.get("multimodal_ingredients_list")
        or []
    )
    out: list[str] = []
    seen_keys: set[str] = set()

    def _add(raw_item: str, *, allow_tail: bool = tail_allowed) -> None:
        s = str(raw_item or "").strip()
        if not s or s.lower() in _EXEMPT_TAIL_TOKENS:
            return
        if (not allow_tail) and _is_tail_frame_ref(s, last_raw):
            return
        k = s.replace("\\", "/").lower()
        if k not in seen_keys:
            seen_keys.add(k)
            out.append(s)

    for item in raw_list:
        if isinstance(item, str) and item.strip():
            _add(item)
        elif isinstance(item, dict):
            p = str(item.get("path") or item.get("file") or item.get("image_path") or "").strip()
            if p:
                _add(p)

    # 若显式列表为空，按有序规则从首帧 / 切镜首帧 / 匹配角色图回退提取
    if not out:
        first_raw = str(seg.get("first_frame_path") or seg.get("first_frame") or seg.get("start_frame") or "").strip()
        second_raw = str(seg.get("second_frame_path") or "").strip()
        if first_raw:
            _add(first_raw)
        if second_raw and (tail_allowed or not _is_tail_frame_ref(second_raw, last_raw)):
            _add(second_raw)
        for mc in (seg.get("matched_character_refs") or []):
            if max_refs is not None and len(out) >= max_refs:
                break
            _add(str(mc))
    else:
        # 确保首帧位于首位；若显式列表漏掉 matched_character_refs 中其他出场主角，在 max_refs 上限内有序补齐
        if not explicit_neutral:
            first_raw = str(seg.get("first_frame_path") or seg.get("first_frame") or seg.get("start_frame") or "").strip()
            if first_raw and first_raw.lower() not in _EXEMPT_TAIL_TOKENS:
                fk = first_raw.replace("\\", "/").lower()
                if fk not in seen_keys:
                    seen_keys.add(fk)
                    out.insert(0, first_raw)
            matched_chars = [str(x).strip() for x in (seg.get("matched_character_refs") or []) if str(x).strip()]
            if matched_chars and (max_refs is None or len(out) < max_refs):
                present_roles = {_char_role_stem(p) for p in out}
                # 优先补齐未在列表中出现过的角色 _肖像.png（其次该角色首个文件）
                by_role: dict[str, list[str]] = {}
                for mc in matched_chars:
                    by_role.setdefault(_char_role_stem(mc), []).append(mc)
                for role_stem, cands in by_role.items():
                    if max_refs is not None and len(out) >= max_refs:
                        break
                    if role_stem in present_roles:
                        continue
                    pref = next((c for c in cands if c.replace("\\", "/").endswith("_肖像.png")), cands[0])
                    _add(pref)
                    present_roles.add(role_stem)

    return out


def _normalize_aspect(raw: str) -> str:
    s = str(raw or "16:9").strip()
    if "9:16" in s or "竖" in s:
        return "9:16"
    return "16:9"


def build_flow_plan(
    project_root: Path,
    episode: str,
    batch_size: int = 4,
    as_of_date: str | None = None,
    flow_tier: str = "paid",
    use_characters: bool = False,
    max_credits_override: int | None = None,
    project_id: str = "",
    project_name: str = "",
    profile: str = "",
    pass_veo_duration: bool = False,
    omit_duration: bool = False,
    realtime_pacing: bool = True,
) -> dict[str, Any]:
    paths = resolve_episode_paths(project_root, episode)
    ep_norm = str(paths["episode"])
    work_dir = Path(paths["work_dir"])
    manifest_path = Path(paths["manifest_path"])
    raw_video_dir = Path(paths["raw_video_dir"])

    errors: list[str] = []
    warnings: list[str] = []

    if not manifest_path.is_file():
        return {
            "ok": False,
            "episode": ep_norm,
            "errors": [f"未找到第三棒投喂总表: {manifest_path}"],
            "warnings": [],
            "jobs": [],
            "waves": [],
        }

    manifest = load_json_safe(manifest_path, default={}) or {}
    cuts_map = load_cuts_csv(paths["cuts_csv"])
    state = load_json_safe(Path(paths["state_path"]), default={}) or {}
    index_path = Path(paths["project_index_path"])
    project_index = load_project_index(index_path, episode=ep_norm, project_root=str(project_root)) if index_path.is_file() else {}

    ph = manifest.get("placeholders_check") or {}
    if isinstance(ph, dict) and ph:
        if ph.get("has_unfilled_visual_style") or ph.get("has_unfilled_cast") or ph.get("ready_for_push") is False:
            errors.append(
                f"第三棒占位符门禁未通过 (ready_for_push={ph.get('ready_for_push')}, "
                f"unfilled_style={ph.get('has_unfilled_visual_style')}, unfilled_cast={ph.get('has_unfilled_cast')})"
            )

    aspect = _normalize_aspect(manifest.get("aspect_ratio") or "16:9")
    eff_project_id = (
        project_id
        or str(project_index.get("active_project_id") or "")
        or str(state.get("flow_project_id") or "")
    )
    eff_project_name = project_name or ("" if eff_project_id else f"{Path(project_root).name}-{ep_norm}")

    # 严格按 project_id 隔离读取中性人物卡；仅在无索引记录且项目匹配时兼容旧 state.characters
    indexed_chars = get_project_characters(project_index, eff_project_id) if (project_index and eff_project_id) else {}
    if indexed_chars:
        reg_chars: dict[str, dict[str, Any]] = indexed_chars
    elif eff_project_id and project_index and eff_project_id in (project_index.get("projects") or {}):
        reg_chars = {}
    else:
        state_pid = str(state.get("flow_project_id") or "")
        if not eff_project_id or not state_pid or state_pid == eff_project_id:
            reg_chars = state.get("characters") or {}
        else:
            reg_chars = {}

    jobs: list[dict[str, Any]] = []
    seen_seg_ids: set[str] = set()
    for idx_seg, seg in enumerate(manifest.get("segments") or [], 1):
        raw_seg_key = (
            seg.get("segment_id")
            or seg.get("segment")
            or seg.get("seg_id")
            or seg.get("id")
            or ""
        )
        seg_id = normalize_seg_id(raw_seg_key)
        if not seg_id:
            errors.append(f"第 {idx_seg} 条分段缺少有效 segment / segment_id / id")
            continue
        if seg_id in seen_seg_ids:
            errors.append(f"检测到重复分段标识: {seg_id}")
            continue
        seen_seg_ids.add(seg_id)

        cut = cuts_map.get(seg_id, {})
        channel = str(seg.get("engine_channel") or seg.get("channel") or "").strip()
        model_route = str(cut.get("model_route") or seg.get("model_route") or channel).strip()
        low_route = f"{model_route} {channel}".lower()

        if any(k in low_route for k in ("seedance", "即梦", "jimeng")):
            jobs.append({
                "segment_id": seg_id,
                "actionable": False,
                "status": "SKIP_SEEDANCE",
                "model_route": model_route,
                "reason": "Seedance/即梦通道片段，由人工或即梦路线执行，Flow 适配器自动跳过",
            })
            continue

        video_mode = str(cut.get("video_mode") or seg.get("video_mode") or seg.get("flow_mode") or "Frames").strip()
        gen_dur_f = (
            _safe_float(cut.get("gen_duration_sec"))
            or _safe_float(seg.get("gen_duration_sec"))
            or _safe_float(seg.get("duration_sec"))
            or 8.0
        )
        gen_dur = int(round(gen_dur_f))
        actual_dur_f = (
            _safe_float(cut.get("actual_duration_sec"))
            or _safe_float(cut.get("duration_sec"))
            or _safe_float(seg.get("actual_duration_sec"))
            or _safe_float(seg.get("duration_sec"))
        )
        actual_dur = float(actual_dur_f) if actual_dur_f is not None else float(gen_dur)
        alias = _map_model_alias(model_route)
        should_pass_dur = (not omit_duration) and (pass_veo_duration or not alias.startswith("veo-"))
        effective_gen_dur = 8.0 if not should_pass_dur and alias.startswith("veo-") else float(gen_dur)
        cut_trim_f = _safe_float(cut.get("handles_trim_sec"))
        seg_trim_f = _safe_float(seg.get("handles_trim_sec"))
        if cut_trim_f is not None:
            handles_trim = max(cut_trim_f, max(0.0, effective_gen_dur - actual_dur))
        elif seg_trim_f is not None:
            handles_trim = max(seg_trim_f, max(0.0, effective_gen_dur - actual_dur))
        else:
            handles_trim = max(0.0, effective_gen_dur - actual_dur)
        need_tail_raw = str(
            cut.get("need_tail_frame") if str(cut.get("need_tail_frame") or "").strip() else (seg.get("need_tail_frame") if seg.get("need_tail_frame") is not None else "")
        ).strip().lower()
        shot_count = int(round(
            _safe_float(cut.get("shot_count"))
            or _safe_float(seg.get("shot_count"))
            or 1.0
        ))
        ext_raw = cut.get("extend_sec") or seg.get("extend_sec")
        extend_sec = float(ext_raw) if str(ext_raw or "").strip() else None

        seg_errs: list[str] = []
        seg_warns: list[str] = []

        if "extend" in video_mode.lower():
            seg_errs.append(f"{seg_id}: gflow CLI 暂不支持 Flow Extend 模式，请手动在 Flow 网页端操作")

        if not alias:
            seg_errs.append(f"{seg_id}: 无法识别 Flow 模型路由 '{model_route}'")

        audio_strat = str(
            cut.get("audio_strategy")
            or seg.get("audio_strategy")
            or seg.get("channel_strategy")
            or ""
        ).strip()
        raw_native_flag = seg.get("native_speech")
        if raw_native_flag is None:
            raw_native_flag = cut.get("native_speech")
        is_native_speech_marked = bool(
            (isinstance(raw_native_flag, bool) and raw_native_flag)
            or (isinstance(raw_native_flag, str) and raw_native_flag.strip().lower() in ("1", "true", "yes", "是"))
            or any(tok in audio_strat.lower() for tok in ("skip_flow_omni_native", "omni原生直出", "flow_omni原生直出"))
        )
        allow_native_speech = bool(is_native_speech_marked and alias == "omni-1.2-flash")

        prompt, p_errs = extract_and_sanitize_flow_prompt(
            seg.get("raw_body") or "",
            fallback=seg.get("prompt") or seg.get("flow_prompt") or "",
            allow_native_speech=allow_native_speech,
        )
        if realtime_pacing and prompt:
            prompt = _enforce_realtime_pacing(prompt, actual_dur=actual_dur, gen_dur=gen_dur)
        seg_errs.extend(f"{seg_id}: {e}" for e in p_errs)
        seg_warns.extend(f"{seg_id}: {w}" for w in lint_flow_prompt_hygiene(prompt))

        is_r2v = any(k in video_mode.lower() for k in ("ingredients", "r2v", "多图"))
        first_raw = str(seg.get("first_frame_path") or seg.get("first_frame") or seg.get("start_frame") or "").strip()
        last_raw = str(seg.get("last_frame_path") or seg.get("last_frame") or seg.get("end_frame") or "").strip()

        if _is_placeholder_path(first_raw):
            seg_errs.append(f"{seg_id}: 首帧路径含未填充占位符: {first_raw}")
        first_path = resolve_asset_path(first_raw, Path(project_root), work_dir, episode=ep_norm)
        if first_raw and not _is_placeholder_path(first_raw) and not first_path:
            seg_errs.append(f"{seg_id}: 首帧文件不存在: {first_raw}")

        # Handles 死律 A：含余量裁切或声明免尾帧时，严禁挂载 --end-frame
        tail_allowed = not (
            handles_trim > 0.15
            or need_tail_raw in ("0", "false", "no", "否")
            or last_raw.lower() in _EXEMPT_TAIL_TOKENS
        )
        if tail_allowed and _is_placeholder_path(last_raw):
            seg_errs.append(f"{seg_id}: 尾帧路径含未填充占位符: {last_raw}")
        last_path = resolve_asset_path(last_raw, Path(project_root), work_dir, episode=ep_norm) if tail_allowed else None
        if tail_allowed and last_raw and not _is_placeholder_path(last_raw) and not last_path:
            seg_errs.append(f"{seg_id}: 尾帧文件不存在: {last_raw}")

        # 任何段（含 Frames）均禁止在总表参考列表中残留占位符路径
        for raw_ing in (seg.get("multimodal_ingredients_list") or []):
            if isinstance(raw_ing, str) and _is_placeholder_path(raw_ing):
                seg_errs.append(f"{seg_id}: 总表 multimodal_ingredients_list 含未填充占位符: {raw_ing}")

        ref_paths: list[Path] = []
        matched_entities: list[tuple[str, str]] = []
        if is_r2v:
            max_refs = R2V_MAX_REFS.get(alias, 0)
            raw_refs = _extract_raw_refs(
                seg,
                tail_allowed=tail_allowed,
                last_raw=last_raw,
                max_refs=max_refs if max_refs > 0 else None,
            )
            seen_norm: set[str] = set()
            for r in raw_refs:
                if _is_placeholder_path(r):
                    msg = f"{seg_id}: Ingredients 参考图含未填充占位符: {r}"
                    if not any(r in e for e in seg_errs):
                        seg_errs.append(msg)
                    continue
                if Path(r).suffix.lower() in _AUDIO_EXTS:
                    seg_errs.append(f"{seg_id}: Flow Ingredients 严禁挂载音频文件: {r}")
                    continue
                rp = resolve_asset_path(r, Path(project_root), work_dir, episode=ep_norm)
                if not rp:
                    seg_errs.append(f"{seg_id}: Ingredients 参考图不存在: {r}")
                    continue
                k = str(rp).lower()
                if k not in seen_norm:
                    seen_norm.add(k)
                    ref_paths.append(rp)

            if use_characters and reg_chars:
                char_paths_to_drop: set[str] = set()
                char_hashes_to_drop: set[str] = set()
                ref_hash_map = {rp: sha256_file(rp) for rp in ref_paths}
                for role_k, cinfo in reg_chars.items():
                    eid = str(cinfo.get("entity_id") or "").strip()
                    ename = str(cinfo.get("neutral_name") or cinfo.get("role_name") or "").strip()
                    orig_role_name = str(cinfo.get("role_name") or cinfo.get("role_key") or role_k or "").strip()
                    cfiles = {str(Path(x).resolve()).lower() for x in (cinfo.get("local_files") or []) if x}
                    for pfield in ("portrait_path", "subject_path"):
                        pv = str(cinfo.get(pfield) or "").strip()
                        if pv:
                            cfiles.add(str(Path(pv).resolve()).lower())
                    chashes = {
                        str(cinfo.get(hfield) or "").strip().lower()
                        for hfield in ("portrait_sha256", "subject_sha256")
                        if str(cinfo.get(hfield) or "").strip()
                    }
                    if not eid or not ename:
                        continue
                    seg_roles = {str(x).strip() for x in (seg.get("roles") or seg.get("character_names") or []) if str(x).strip()}
                    hit_path = any(
                        str(rp).lower() in cfiles or ref_hash_map[rp].lower() in chashes
                        for rp in ref_paths
                    )
                    hit_role = bool({ename, orig_role_name, str(role_k).strip()} & seg_roles)
                    if hit_path or hit_role:
                        matched_entities.append((eid, ename))
                        char_paths_to_drop.update(cfiles)
                        char_hashes_to_drop.update(chashes)
                # gflow r2v 强制至少 1 张本地 --ref，仅在保留 >=1 张时去重已建档角色图
                filtered = [
                    rp
                    for rp in ref_paths
                    if str(rp).lower() not in char_paths_to_drop
                    and ref_hash_map[rp].lower() not in char_hashes_to_drop
                ]
                if filtered:
                    ref_paths = filtered

            total_r2v_refs = len(ref_paths) + len(matched_entities)
            if max_refs == 0:
                seg_errs.append(f"{seg_id}: 模型 {alias} 不支持 Ingredients/r2v 模式")
            elif len(ref_paths) == 0:
                seg_errs.append(f"{seg_id}: Ingredients/r2v 模式至少需要 1 张本地 --ref 参考图")
            elif total_r2v_refs > max_refs:
                seg_errs.append(f"{seg_id}: 模型 {alias} 挂载参考数 {total_r2v_refs} (图片 {len(ref_paths)} + 角色 {len(matched_entities)}) 超过上限 {max_refs}")
        else:
            if not first_path:
                seg_errs.append(f"{seg_id}: Frames/i2v 模式必须存在有效首帧图")
            if last_path and alias == "omni-1.2-flash" and gen_dur > 10:
                seg_errs.append(f"{seg_id}: gflow omni-1.2-flash 传 --end-frame 时最长仅支持 10s（当前 {gen_dur}s）")

        v_errs, v_warns = validate_flow_segment_rule(
            seg_id=seg_id,
            model_route=model_route,
            video_mode=video_mode,
            gen_dur=float(gen_dur_f),
            actual_dur=actual_dur,
            shot_count=shot_count,
            mounted_refs_count=(len(ref_paths) + len(matched_entities)) if is_r2v else None,
            has_char_card=bool(matched_entities),
            has_tail_ref=bool(last_path),
            as_of_date=as_of_date,
            flow_tier=flow_tier,
            extend_sec=extend_sec,
        )
        seg_errs.extend(v_errs)
        seg_warns.extend(v_warns)

        out_file = (raw_video_dir / f"{seg_id}.mp4").resolve()
        max_credits = int(max_credits_override or DEFAULT_MAX_CREDITS_MAP.get(alias, 40))
        est_credits = float(EST_CREDITS_MAP.get(alias, 20.0))

        subcmd = "r2v" if is_r2v else "i2v"
        argv: list[str] = ["video", subcmd, prompt]
        input_hashes: dict[str, str] = {}
        if is_r2v:
            for rp in ref_paths:
                argv.extend(["--ref", str(rp)])
                input_hashes[str(rp)] = sha256_file(rp)
            for eid, ename in matched_entities:
                argv.extend(["--reference-entity", eid, "--reference-entity-name", ename])
        else:
            if first_path:
                argv.extend(["-i", str(first_path)])
                input_hashes[str(first_path)] = sha256_file(first_path)
            if last_path:
                argv.extend(["-e", str(last_path)])
                input_hashes[str(last_path)] = sha256_file(last_path)

        argv.extend([
            "--aspect", aspect,
            "--model", alias,
        ])
        if should_pass_dur:
            argv.extend(["--duration", str(gen_dur)])
        else:
            seg_warns.append(
                f"{seg_id}: {alias} 默认省略 --duration 以兼容 Flow 账号面板默认时长（防 exit=11 拒单）"
            )
        argv.extend([
            "--count", "1",
            "--max-credits", str(max_credits),
            "--out-file", str(out_file),
            "--json",
        ])
        if eff_project_id:
            argv.extend(["--project", eff_project_id])
        elif eff_project_name:
            argv.extend(["--project-name", eff_project_name])
        if profile:
            argv.extend(["--profile", profile])

        errors.extend(seg_errs)
        warnings.extend(seg_warns)
        job_item: dict[str, Any] = {
            "segment_id": seg_id,
            "actionable": True,
            "status": "READY" if not seg_errs else "INVALID",
            "subcmd": subcmd,
            "model_route": model_route,
            "model_alias": alias,
            "video_mode": video_mode,
            "duration_sec": gen_dur,
            "effective_duration_sec": int(round(effective_gen_dur)),
            "handles_trim_sec": round(handles_trim, 3),
            "tail_frame_attached": bool(last_path),
            "ref_count": len(ref_paths),
            "character_entities": [{"id": eid, "name": ename} for eid, ename in matched_entities],
            "est_credits": est_credits,
            "max_credits": max_credits,
            "out_file": str(out_file),
            "input_hashes": input_hashes,
            "gflow_args": argv,
            "errors": seg_errs,
            "warnings": seg_warns,
        }
        if eff_project_id:
            job_item["project_id"] = eff_project_id
        if allow_native_speech:
            job_item["native_speech"] = True
        jobs.append(job_item)

    actionable = [j for j in jobs if j.get("actionable")]
    waves: list[dict[str, Any]] = []
    bs = max(1, int(batch_size))
    for idx in range(0, len(actionable), bs):
        chunk = actionable[idx : idx + bs]
        wid = (idx // bs) + 1
        for j in chunk:
            j["wave_id"] = wid
        waves.append({
            "wave_id": wid,
            "segments": [j["segment_id"] for j in chunk],
            "count": len(chunk),
            "est_credits": round(sum(float(j["est_credits"]) for j in chunk), 1),
        })

    return {
        "ok": len(errors) == 0,
        "generated_at": iso_now(),
        "project_root": str(Path(project_root).resolve()),
        "episode": ep_norm,
        "aspect_ratio": aspect,
        "flow_tier": flow_tier,
        "batch_size": bs,
        "cuts_csv": str(paths["cuts_csv"]) if paths["cuts_csv"] else "",
        "manifest_path": str(manifest_path),
        "errors": errors,
        "warnings": warnings,
        "waves": waves,
        "jobs": jobs,
        "flow_character_cards": manifest.get("flow_character_cards") or [],
        "summary": {
            "total_segments": len(jobs),
            "flow_actionable": len(actionable),
            "seedance_skipped": sum(1 for j in jobs if j.get("status") == "SKIP_SEEDANCE"),
            "wave_count": len(waves),
            "est_total_credits": round(sum(float(j.get("est_credits") or 0.0) for j in actionable), 1),
        },
    }


def render_progress_markdown(
    plan: dict[str, Any],
    state: dict[str, Any],
    traffic: dict[str, Any],
    script_path: str,
) -> str:
    ep = plan.get("episode") or ""
    proj = plan.get("project_root") or ""
    seg_states = state.get("segments") or {}
    hour_count = int(traffic.get("hour_count", 0) or 0)
    max_hr = int(traffic.get("max_per_hour", 0) or 0)
    raw_eff_hr = traffic.get("effective_max_per_hour")
    eff_max_hr = int(raw_eff_hr if raw_eff_hr is not None else max_hr)
    eff_waf_cap = int(
        traffic.get("effective_max_recaptcha_per_window")
        or traffic.get("max_recaptcha_per_window")
        or 8
    )
    cfg_waf_cap = int(traffic.get("max_recaptcha_per_window", 8) or 8)
    waf_cap_display = f"{eff_waf_cap}(降速生效)" if eff_waf_cap < cfg_waf_cap else f"{eff_waf_cap}"
    if eff_max_hr > 0:
        hr_cap_display = f"{eff_max_hr}(恢复降档)" if (max_hr > 0 and eff_max_hr < max_hr) else f"{eff_max_hr}"
        hr_display = f"{hour_count}/{hr_cap_display}"
    elif max_hr > 0:
        hr_display = f"{hour_count}/{max_hr}"
    else:
        hr_display = f"{hour_count}/不限(受<={eff_waf_cap}/10m约束)"
    day_count = int(traffic.get("day_count", 0) or 0)
    raw_max_day = traffic.get("max_per_day")
    max_day = int(raw_max_day if raw_max_day is not None else 0)
    raw_eff_day = traffic.get("effective_max_per_day")
    eff_max_day = int(raw_eff_day if raw_eff_day is not None else max_day)
    if eff_max_day > 0:
        day_cap_display = f"{eff_max_day}(恢复降档)" if (max_day > 0 and eff_max_day < max_day) else f"{eff_max_day}"
        day_display = f"{day_count}/{day_cap_display}"
    elif max_day > 0:
        day_display = f"{day_count}/{max_day}"
    else:
        day_display = f"{day_count}（无单日上限）"
    waf_submit_tokens = int(traffic.get("waf_window_submit_tokens", traffic.get("waf_window_tokens", 0)) or 0)
    waf_upload_tokens = int(traffic.get("waf_window_upload_tokens", 0) or 0)
    launches_15m = int(traffic.get("chrome_launches_15m", 0) or 0)
    launches_day = int(traffic.get("chrome_launches_day", 0) or 0)
    day_credits_val = traffic.get("day_credits", 0)
    day_credits_cap = float(traffic.get("max_daily_credits", 0) or 0)
    day_credits_display = (
        f"24 小时积分 `{day_credits_val}/{day_credits_cap:g}`"
        if day_credits_cap > 0
        else f"24 小时已用积分 `{day_credits_val}`（无单日上限）"
    )
    lines = [
        f"# Google Flow 分断式推流进度看板 — {ep}",
        "",
        f"- 更新时间：`{iso_now()}`",
        f"- 工程目录：`{proj}`",
        f"- 滚动流量账本：近 1 小时 `{hr_display}` 次 ｜ "
        f"近 10 分钟 WAF `{traffic.get('waf_window_tokens', 0)}/{waf_cap_display}` 令牌 ｜ "
        f"近 24 小时 `{day_display}` 次 ｜ "
        f"{day_credits_display}",
        f"- 令牌与冷启观测：10m 提交/传图辅助令牌 `{waf_submit_tokens}/{waf_upload_tokens}` ｜ "
        f"15m/今日 Chrome 冷启 `{launches_15m}/{launches_day}` 次",
        f"- 熔断器状态：`{'已触发: ' + traffic.get('breaker_reason', '') if traffic.get('breaker_open') else '正常 (CLOSED)'}`",
        "",
        "## 波次与片段明细",
        "",
        "| 波次 | 片段 | 模式/模型 | 时长 | 尾帧 | 状态 | 输出文件 |",
        "| :---: | :--- | :--- | :---: | :---: | :--- | :--- |",
    ]
    next_wave: int | None = None
    for j in plan.get("jobs") or []:
        sid = j["segment_id"]
        if not j.get("actionable"):
            lines.append(f"| - | `{sid}` | {j.get('model_route', '')} | - | - | `SKIP_SEEDANCE` | - |")
            continue
        st = (seg_states.get(sid) or {}).get("status") or "PENDING"
        wid = j.get("wave_id", 1)
        if st not in ("DONE", "UPSCALED") and next_wave is None:
            next_wave = int(wid)
        tail_flag = "有" if j.get("tail_frame_attached") else "无"
        lines.append(
            f"| W{wid} | `{sid}` | `{j['subcmd']}` / `{j['model_alias']}` | "
            f"{j['duration_sec']}s | {tail_flag} | `{st}` | `{Path(j['out_file']).name}` |"
        )

    lines.append("")
    if next_wave is not None:
        cmd = (
            f'python "{script_path}" run --project-root "{proj}" --episode "{ep}" '
            f"--wave {next_wave} --batch-size {plan.get('batch_size', 4)}"
        )
        lines.extend(["## 下一波续跑命令", "", "```powershell", cmd, "```", ""])
    else:
        lines.extend([
            "## 当前状态",
            "",
            "全部 Flow 720p 片段已完成（冷却窗可并行 Colab 音频）→ 运行 `batch_ops.py build-proxy-fcpxml` "
            "生成 720p 代理时间线验片定稿 → 对定稿段执行 `upscale --scale 1080p --segments ...` 替换为原生 1K → "
            "进入第四棒 P4A 封装 / Relink。",
            "",
        ])
    return "\n".join(lines)
