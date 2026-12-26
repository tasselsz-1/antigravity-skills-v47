"""P2 QC quality validators: cross-page reason anti-collision and 5-slot remedy prompt lint."""

from __future__ import annotations

import difflib
import json
import re
from typing import Any

from ext_collab.common import sha256_text

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_PUNCT_WS_RE = re.compile(r"[\s，。、；：！？（）()【】\[\]“”\"'‘’《》<>·—\-_,.:;!?/\\|]+")
_SHA64_RE = re.compile(r"^[0-9A-F]{64}$")

_GENERIC_BOILERPLATE_EXACT = {
    "构图准确画质干净通过",
    "符合参考图无明显问题",
    "画面干净无明显问题",
    "整体不错通过",
    "构图正确人物一致通过",
    "无明显瑕疵通过",
    "质量良好通过",
    "符合要求通过",
    "画面清晰构图稳定通过",
    "人物与场景一致无明显问题",
    "构图还原画质清晰无明显瑕疵",
}

_GENERIC_FILLER_TOKENS = [
    "构图准确", "构图正确", "构图稳定", "构图还原", "画质干净", "画质清晰", "画面干净", "画面清晰",
    "符合参考图", "无明显问题", "无明显瑕疵", "无畸变", "无穿帮", "无水印", "无字幕",
    "整体不错", "整体自然", "整体一致", "人物一致", "场景一致", "光影自然", "光影干净",
    "细节完整", "质量良好", "符合要求", "表现自然", "通过", "合格", "可以", "没问题",
]

_REMEDY_PLACEHOLDERS = ("...", "…", "TBD", "TODO", "<填写", "PLACEHOLDER", "[INSERT")
_VALID_REMEDY_CATEGORIES = {"prompt_fix", "scene_redraw", "noise_redraw"}
REMEDY_CATEGORY_TO_PROCESSING = {
    "prompt_fix": "修改提示词整张重绘",
    "scene_redraw": "调整场景整张重绘",
    "noise_redraw": "原词重绘",
}


def normalize_reason(text: str) -> str:
    return _PUNCT_WS_RE.sub("", text.strip())


def _cjk_count(text: str) -> int:
    return len(_CJK_RE.findall(text))


def _char_bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[i : i + 2] for i in range(len(text) - 1)}


def _is_generic_boilerplate(norm_text: str) -> bool:
    if norm_text in _GENERIC_BOILERPLATE_EXACT:
        return True
    residual = norm_text
    for tok in _GENERIC_FILLER_TOKENS:
        residual = residual.replace(tok, "")
    return _cjk_count(residual) < 6


def validate_reasons_cross_page(reasons_by_unit: dict[str, str]) -> list[str]:
    """Enforce cross-page reason uniqueness and shot-specific content to block FAKE_BULK_PASS."""
    errors: list[str] = []
    normalized: dict[str, str] = {}
    seen_norm: dict[str, str] = {}

    for uid, raw in reasons_by_unit.items():
        text = str(raw or "").strip()
        cjk_n = _cjk_count(text)
        if cjk_n < 12:
            errors.append(f"REASON_TOO_SHORT[{uid}]: 中文字符仅 {cjk_n} 字（硬门禁要求 >= 12 个汉字且含具体镜头特征）")
            continue
        norm = normalize_reason(text)
        if _is_generic_boilerplate(norm):
            errors.append(
                f"REASON_GENERIC_BOILERPLATE[{uid}]: 疑似空洞套话（必须含具体人物/服饰+动作/表情+景别/光影特征词，严防 FINALIZE_BLOCKED_FAKE_BULK_PASS）"
            )
            continue
        if norm in seen_norm:
            errors.append(
                f"DUPLICATE_REASON_ACROSS_UNITS[{uid} == {seen_norm[norm]}]: 跨页/跨单元 reason 完全重复，严禁批量套话"
            )
            continue
        seen_norm[norm] = uid
        normalized[uid] = norm

    uids = list(normalized.keys())
    bigrams = {u: _char_bigrams(normalized[u]) for u in uids}
    for i in range(len(uids)):
        u1 = uids[i]
        n1 = normalized[u1]
        b1 = bigrams[u1]
        for j in range(i + 1, len(uids)):
            u2 = uids[j]
            n2 = normalized[u2]
            b2 = bigrams[u2]
            seq_ratio = difflib.SequenceMatcher(None, n1, n2).ratio()
            union_sz = len(b1 | b2) or 1
            jaccard = len(b1 & b2) / union_sz
            if seq_ratio >= 0.80 or jaccard >= 0.78:
                errors.append(
                    f"SIMILAR_REASON_FAKE_BULK_PASS[{u1} ~ {u2}]: 相似度过高 (seq={seq_ratio:.2f}, jaccard={jaccard:.2f})，存在批量换词套话风险"
                )
    return errors


def validate_remedy_fields(
    unit_id: str,
    remedy_category: Any,
    remedy_prompt: Any,
) -> list[str]:
    errors: list[str] = []
    cat = str(remedy_category or "").strip()
    if cat not in _VALID_REMEDY_CATEGORIES:
        errors.append(
            f"INVALID_REMEDY_CATEGORY[{unit_id}]: remedy_category 须为 {sorted(_VALID_REMEDY_CATEGORIES)}，当前为 {cat!r}"
        )
        return errors

    prompt = str(remedy_prompt or "").strip()
    if cat == "noise_redraw" and not prompt:
        return errors

    if len(prompt) < 40:
        errors.append(f"REMEDY_PROMPT_TOO_SHORT[{unit_id}]: 补救提示词长度不足 40 字符")
        return errors
    if _CJK_RE.search(prompt):
        errors.append(f"REMEDY_PROMPT_CONTAINS_CJK[{unit_id}]: 补救提示词必须为纯英文 5 槽提示词，严禁含中文")
    upper_p = prompt.upper()
    for ph in _REMEDY_PLACEHOLDERS:
        if ph in upper_p or ph in prompt:
            errors.append(f"REMEDY_PROMPT_PLACEHOLDER[{unit_id}]: 补救提示词含未填占位符 {ph!r}")
            break
    slot_markers = tuple(f"{k})" for k in range(1, 6))
    missing_slots = [m for m in slot_markers if m not in prompt]
    if missing_slots:
        errors.append(f"REMEDY_PROMPT_MISSING_5_SLOTS[{unit_id}]: 缺少 5 槽分段标记 {missing_slots}")
    else:
        positions: list[int] = []
        cursor = 0
        in_order = True
        for marker in slot_markers:
            pos = prompt.find(marker, cursor)
            if pos < 0:
                in_order = False
                break
            positions.append(pos)
            cursor = pos + len(marker)
        if not in_order:
            errors.append(f"REMEDY_PROMPT_UNORDERED_5_SLOTS[{unit_id}]: 补救提示词 5 槽标记须按 1)→2)→3)→4)→5) 顺序出现")
        else:
            empty_slots: list[str] = []
            for idx, marker in enumerate(slot_markers):
                start = positions[idx] + len(marker)
                end = positions[idx + 1] if idx + 1 < len(positions) else len(prompt)
                if not prompt[start:end].strip():
                    empty_slots.append(marker)
            if empty_slots:
                errors.append(f"REMEDY_PROMPT_EMPTY_5_SLOTS[{unit_id}]: 补救提示词存在空槽体 {empty_slots}")
    return errors


def extract_job_sha256(job: dict[str, Any]) -> tuple[str, str]:
    p_sha = str(job.get("manifest_prompt_sha256") or job.get("prompt_sha256") or "").strip().upper()
    if not _SHA64_RE.match(p_sha):
        raw_p = str(job.get("_manifest_prompt") or job.get("image_prompt") or "")
        p_sha = sha256_text(raw_p)

    r_sha = str(job.get("manifest_refs_sha256") or job.get("refs_sha256") or "").strip().upper()
    if not _SHA64_RE.match(r_sha):
        raw_refs = job.get("_manifest_refs") or job.get("image_refs") or job.get("reference_images") or job.get("refs") or []
        r_sha = sha256_text(json.dumps(raw_refs, ensure_ascii=False))
    return p_sha, r_sha


def detect_batch_author_meta(jobs: list[dict[str, Any]]) -> tuple[str, str]:
    for job in jobs:
        ag = str(job.get("author_agent") or "").strip()
        rid = str(job.get("author_run_id") or "").strip()
        if ag:
            return ag, rid
    return "aistudio-gemini", ""
