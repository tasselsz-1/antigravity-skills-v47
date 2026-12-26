"""受控 GPT 原生听审打包与通道参数构造（严格遵守 ADR-0010：默认 api/gpt-6.3-astra high，点名切 codex）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class GptAudioQcSpec:
    channel: str
    model: str
    reasoning_effort: str
    review_media_path: str
    segments: list[dict[str, Any]]
    rubric: str


def build_gpt_audio_qc_spec(
    review_media_path: str,
    segments: list[dict[str, Any]],
    deep_review: bool = False,
    use_codex_bridge: bool = False,
) -> GptAudioQcSpec:
    """构造合规的 GPT 音频听审规格（自动对齐 ADR-0010 通道与思考强度分级）。"""
    if use_codex_bridge:
        channel = "codex_sol_bridge"
        model = "gpt-6.2-sol"
        effort = "high"
    else:
        channel = "openai_api_guard"
        model = "gpt-6.3-astra"
        effort = "max" if deep_review else "high"

    rubric = (
        "请逐条原生听审打包音视频中的配音片段，按 1.0-5.0 评分并标记 PASS/FAIL："
        "1) 严查机械感/电音/拉伸伪影；2) 核对字词漏吞错读；3) 核对同角色跨句音色一致性；"
        "4) 核对表演语态与停顿自然度。任何明显电音或错字一律 FAIL。"
    )
    return GptAudioQcSpec(
        channel=channel,
        model=model,
        reasoning_effort=effort,
        review_media_path=review_media_path,
        segments=segments,
        rubric=rubric,
    )
