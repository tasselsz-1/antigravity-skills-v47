"""漫剧流程（Manju Workflow）跨业务线最小共享核心（纯 Python 3.11 标准库，零第三方依赖）。"""
from __future__ import annotations

from .aspect_contract import (
    AspectResolution,
    EffectiveRequest,
    LockedMasterSpec,
    ProjectPreference,
    detect_project_preference,
    match_video_aspect,
    normalize_aspect_ratio,
    ratio_to_float,
    resolve_libtv_aspect,
)
from .subtitle_contract import (
    assert_no_subtitle_punctuation,
    find_forbidden_subtitle_chars,
    has_forbidden_subtitle_punctuation,
    sanitize_ass_content,
    sanitize_ass_dialogue_text,
    sanitize_srt_content,
    sanitize_subtitle_line,
    sanitize_subtitle_text,
    sanitize_vtt_content,
    validate_ass_content,
    validate_srt_content,
    validate_subtitle_file,
)

__all__ = [
    "AspectResolution",
    "EffectiveRequest",
    "LockedMasterSpec",
    "ProjectPreference",
    "detect_project_preference",
    "match_video_aspect",
    "normalize_aspect_ratio",
    "ratio_to_float",
    "resolve_libtv_aspect",
    "assert_no_subtitle_punctuation",
    "find_forbidden_subtitle_chars",
    "has_forbidden_subtitle_punctuation",
    "sanitize_ass_content",
    "sanitize_ass_dialogue_text",
    "sanitize_srt_content",
    "sanitize_subtitle_line",
    "sanitize_subtitle_text",
    "sanitize_vtt_content",
    "validate_ass_content",
    "validate_srt_content",
    "validate_subtitle_file",
]
