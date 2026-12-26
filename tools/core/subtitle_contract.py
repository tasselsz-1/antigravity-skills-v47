"""跨业务线字幕零标点契约（SubtitleContract · 极致零标点版）。

全代码树单一事实源（AGY 主仓 / 三分支代码树 / 配音引擎 / 复刻主链 / 外协 / Colab 译制共用）：
1. 仅作用于字幕显示层（SRT / VTT / ASS / FCPXML 字幕 / 字幕时间轴 CSV / DaVinci 字幕轨 / 烧录字幕）；
2. 严禁修改剧本原稿与 TTS 配音台词文本（配音台词必须保留标点以保证停顿与语气情绪）；
3. 极致零标点口径：删除全部中英文及 Unicode 标点与符号（含句号/逗号/顿号/问号/感叹号/引号/括号/书名号/
   破折号/省略号/波浪号/连字符/数字小数点/英文撇号等），仅保留各国语言文字（Unicode L*/M*）、数字（N*）
   与单个 ASCII 空格（用于英文词间及未拆行中文分句停顿防粘连）；
4. 完整保护 SRT 序号/时间码、VTT 头/时间码、ASS 非 Dialogue 区段/9 列元数据/`{...}` 覆写标签与 `\\N`/`\\n`/`\\h`。
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Any

# 紧贴删除类标点（直接删去，不插空格，避免 don't -> don t、3.5 -> 3 5、《示例历史剧》 -> 空格示例历史剧空格）
_TIGHT_DELETE_CHARS = frozenset(
    "'\"‘’“”«»「」『』《》（）【】〔〕〈〉()[]{}·•‧`´ʼʹ′″"
)
_DIGIT_DECIMAL_RE = re.compile(r"(?<=\d)\.(?=\d)")
_MULTI_SPACE_RE = re.compile(r"[ \t\u00a0\u3000]+")

# SRT / VTT 时间码行识别
_SRT_TIME_RE = re.compile(
    r"^\s*\d{1,2}:\d{2}:\d{2}[,\.]\d{3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,\.]\d{3}"
)
_VTT_TIME_RE = re.compile(
    r"^\s*(?:\d{1,2}:)?\d{2}:\d{2}\.\d{3}\s*-->\s*(?:\d{1,2}:)?\d{2}:\d{2}\.\d{3}"
)
# ASS 覆写标签与换行转义分割（保留 {...} 与 \N / \n / \h）
_ASS_TOKEN_RE = re.compile(r"(\{[^}]*\}|\\[Nnh])")


def _is_allowed_subtitle_char(ch: str) -> bool:
    if ch in (" ", "\n"):
        return True
    cat = unicodedata.category(ch)
    return bool(cat) and cat[0] in ("L", "M", "N")


def find_forbidden_subtitle_chars(text: str) -> list[str]:
    """返回可见字幕文本中全部违规字符（去重保序）；空列表表示合规。"""
    if not text:
        return []
    norm = unicodedata.normalize("NFC", str(text)).replace("\r\n", "\n").replace("\r", "\n")
    bad: list[str] = []
    seen: set[str] = set()
    for ch in norm:
        if not _is_allowed_subtitle_char(ch) and ch not in seen:
            seen.add(ch)
            bad.append(ch)
    return bad


def has_forbidden_subtitle_punctuation(text: str) -> bool:
    """检查可见字幕文本是否包含任何禁止的标点或符号。"""
    return bool(find_forbidden_subtitle_chars(text))


def sanitize_subtitle_line(line: str, *, compact_cjk: bool = False) -> str:
    """清洗单行可见字幕文本（极致零标点版）。

    - 紧贴标点（引号/括号/书名号/英文撇号）及数字内部小数点直接删除；
    - 其余全部 Unicode 标点与符号（P*/S* 等）先替换为空格防分句粘连，再压缩为单空格并去首尾空格；
    - compact_cjk=True 时额外去除相邻中文汉字之间的空格（适用于已按分句拆行的 9:16 竖屏短字幕）。
    """
    if not line:
        return ""
    s = unicodedata.normalize("NFC", str(line))
    s = _DIGIT_DECIMAL_RE.sub("", s)
    out_chars: list[str] = []
    for ch in s:
        if ch in _TIGHT_DELETE_CHARS:
            continue
        if ch == " " or ch in ("\t", "\u00a0", "\u3000"):
            out_chars.append(" ")
            continue
        cat = unicodedata.category(ch)
        if cat and cat[0] in ("L", "M", "N"):
            out_chars.append(ch)
        else:
            # 其余标点/符号一律转单空格防词句粘连（句首尾会在 strip 时消掉）
            out_chars.append(" ")
    cleaned = _MULTI_SPACE_RE.sub(" ", "".join(out_chars)).strip()
    if compact_cjk and cleaned:
        cleaned = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", cleaned)
    return cleaned


def sanitize_subtitle_text(text: str, *, compact_cjk: bool = False) -> str:
    """清洗多行字幕文本（逐行保持换行结构，丢弃被清空的纯标点行）。"""
    if not text:
        return ""
    norm = str(text).replace("\r\n", "\n").replace("\r", "\n")
    cleaned_lines: list[str] = []
    for raw_ln in norm.split("\n"):
        cln = sanitize_subtitle_line(raw_ln, compact_cjk=compact_cjk)
        if cln:
            cleaned_lines.append(cln)
    return "\n".join(cleaned_lines)


def assert_no_subtitle_punctuation(text: str, *, context: str = "") -> str:
    """硬门禁：若可见字幕文本含任何标点/符号则抛 ValueError，否则原样返回。"""
    bad = find_forbidden_subtitle_chars(text)
    if bad:
        prefix = f"[{context}] " if context else ""
        raise ValueError(
            f"{prefix}字幕禁止出现标点符号（极致零标点红线），检测到违规字符 {bad!r}，文本={text!r}"
        )
    return text


def sanitize_srt_content(raw_srt: str, *, compact_cjk: bool = False) -> str:
    """清洗完整 SRT 文本内容（完整保留序号与时间码，仅对可见字幕行去标点）。"""
    if not raw_srt:
        return ""
    norm = raw_srt.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", norm.strip())
    out_blocks: list[str] = []
    for blk in blocks:
        lines = blk.split("\n")
        time_idx = next((i for i, ln in enumerate(lines) if _SRT_TIME_RE.match(ln)), -1)
        if time_idx < 0:
            out_blocks.append(blk)
            continue
        header = lines[: time_idx + 1]
        body_lines = [
            sanitize_subtitle_line(ln, compact_cjk=compact_cjk)
            for ln in lines[time_idx + 1 :]
        ]
        body_lines = [ln for ln in body_lines if ln]
        out_blocks.append("\n".join(header + body_lines))
    return "\n\n".join(out_blocks) + ("\n" if out_blocks else "")


def validate_srt_content(raw_srt: str) -> dict[str, Any]:
    """校验 SRT 文本是否满足零标点门禁；返回 {passed, cue_count, violations}。"""
    norm = (raw_srt or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not norm.strip():
        return {"passed": True, "cue_count": 0, "violations": []}
    blocks = re.split(r"\n{2,}", norm.strip())
    cue_count = 0
    violations: list[dict[str, Any]] = []
    for b_idx, blk in enumerate(blocks, 1):
        lines = blk.split("\n")
        time_idx = next((i for i, ln in enumerate(lines) if _SRT_TIME_RE.match(ln)), -1)
        if time_idx < 0:
            continue
        cue_count += 1
        body = "\n".join(lines[time_idx + 1 :])
        bad = find_forbidden_subtitle_chars(body)
        if bad:
            violations.append({
                "cue_index": cue_count,
                "block_index": b_idx,
                "bad_chars": bad,
                "text": body[:120],
            })
    return {
        "passed": len(violations) == 0,
        "cue_count": cue_count,
        "violations": violations,
    }


def sanitize_vtt_content(raw_vtt: str, *, compact_cjk: bool = False) -> str:
    """清洗完整 WebVTT 内容（保留 WEBVTT 头、STYLE/NOTE 块与时间码，仅清洗可见字幕行）。"""
    if not raw_vtt:
        return ""
    norm = raw_vtt.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", norm.strip())
    out_blocks: list[str] = []
    for blk in blocks:
        lines = blk.split("\n")
        time_idx = next((i for i, ln in enumerate(lines) if _VTT_TIME_RE.match(ln)), -1)
        if time_idx < 0:
            out_blocks.append(blk)
            continue
        header = lines[: time_idx + 1]
        body_lines = [
            sanitize_subtitle_line(ln, compact_cjk=compact_cjk)
            for ln in lines[time_idx + 1 :]
        ]
        body_lines = [ln for ln in body_lines if ln]
        out_blocks.append("\n".join(header + body_lines))
    return "\n\n".join(out_blocks) + ("\n" if out_blocks else "")


def _split_ass_dialogue(line: str) -> tuple[str, str] | None:
    """将 ASS `Dialogue:` 行拆分为 (含第9个逗号的前缀, 文本段)；非 Dialogue 行返回 None。"""
    if not line.startswith("Dialogue:"):
        return None
    parts = line.split(",", 9)
    if len(parts) < 10:
        return None
    return ",".join(parts[:9]) + ",", parts[9]


def sanitize_ass_dialogue_text(text_part: str, *, compact_cjk: bool = False) -> str:
    """仅清洗 ASS Dialogue 文本段中位于 `{...}` 覆写标签与 `\\N`/`\\n`/`\\h` 之外的可见文本。"""
    tokens = _ASS_TOKEN_RE.split(text_part)
    rebuilt: list[str] = []
    for idx, tok in enumerate(tokens):
        if idx % 2 == 1:
            rebuilt.append(tok)
        else:
            rebuilt.append(sanitize_subtitle_line(tok, compact_cjk=compact_cjk))
    return "".join(rebuilt)


def sanitize_ass_content(raw_ass: str, *, compact_cjk: bool = False) -> str:
    """清洗完整 ASS/SSA 字幕文件（完整保留头部样式与特效标签，仅清洗 Dialogue 可见文字）。"""
    if not raw_ass:
        return ""
    norm = raw_ass.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    out_lines: list[str] = []
    for ln in norm.split("\n"):
        split = _split_ass_dialogue(ln)
        if split is None:
            out_lines.append(ln)
        else:
            prefix, text_part = split
            out_lines.append(prefix + sanitize_ass_dialogue_text(text_part, compact_cjk=compact_cjk))
    return "\n".join(out_lines)


def validate_ass_content(raw_ass: str) -> dict[str, Any]:
    """校验 ASS/SSA 文件所有 Dialogue 行的可见字幕是否满足零标点门禁。"""
    norm = (raw_ass or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cue_count = 0
    violations: list[dict[str, Any]] = []
    for line_no, ln in enumerate(norm.split("\n"), 1):
        split = _split_ass_dialogue(ln)
        if split is None:
            continue
        cue_count += 1
        _, text_part = split
        tokens = _ASS_TOKEN_RE.split(text_part)
        visible = " ".join(tok for idx, tok in enumerate(tokens) if idx % 2 == 0)
        bad = find_forbidden_subtitle_chars(visible)
        if bad:
            violations.append({
                "line_no": line_no,
                "cue_index": cue_count,
                "bad_chars": bad,
                "text": visible[:120],
            })
    return {
        "passed": len(violations) == 0,
        "cue_count": cue_count,
        "violations": violations,
    }


def validate_subtitle_file(path: Path | str) -> dict[str, Any]:
    """按扩展名（.srt / .ass / .ssa / .vtt）校验字幕文件零标点合规性。"""
    p = Path(path)
    if not p.is_file():
        return {"passed": False, "reason": "FILE_NOT_FOUND", "path": str(p), "cue_count": 0, "violations": []}
    raw = p.read_text(encoding="utf-8-sig", errors="replace")
    ext = p.suffix.lower()
    if ext in (".ass", ".ssa"):
        res = validate_ass_content(raw)
    elif ext == ".vtt":
        # Reuse SRT validator logic on VTT timestamps
        norm = raw.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        blocks = re.split(r"\n{2,}", norm.strip())
        cue_count = 0
        violations: list[dict[str, Any]] = []
        for b_idx, blk in enumerate(blocks, 1):
            lines = blk.split("\n")
            t_idx = next((i for i, ln in enumerate(lines) if _VTT_TIME_RE.match(ln)), -1)
            if t_idx < 0:
                continue
            cue_count += 1
            body = "\n".join(lines[t_idx + 1 :])
            bad = find_forbidden_subtitle_chars(body)
            if bad:
                violations.append({"cue_index": cue_count, "block_index": b_idx, "bad_chars": bad, "text": body[:120]})
        res = {"passed": len(violations) == 0, "cue_count": cue_count, "violations": violations}
    else:
        res = validate_srt_content(raw)
    res["path"] = str(p)
    return res
