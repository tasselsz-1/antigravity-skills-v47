"""绝对 1.0x 零时间拉伸对位贴片与只读路径保护（受 ADR-0011 锁定）。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import numpy as np

from .constants import (
    BANNED_TIME_STRETCH_TOOLS,
    DEFAULT_FADE_MS,
    DEFAULT_ROOM_TONE_FLOOR_DBFS,
    LOCKED_TIME_STRETCH_RATIO,
    MAX_VISIBLE_WINDOW_OVERFLOW_FRAMES,
    TARGET_SAMPLE_RATE,
)
from .dsp_clean import apply_cosine_fades, synthesize_room_tone


class ZeroStretchViolationError(RuntimeError):
    """触发严禁时间拉伸或只读源保护红线时抛出。"""


def assert_zero_stretch(ratio: float = 1.0, tool_name: str = "") -> None:
    """硬锁 ratio == 1.0，拦截任何 WSOLA / PSOLA / Rubberband / atempo 调用。"""
    if abs(float(ratio) - LOCKED_TIME_STRETCH_RATIO) > 1e-9:
        raise ZeroStretchViolationError(
            f"ADR-0011 严禁时间拉伸：要求 ratio==1.0，收到 ratio={ratio}"
        )
    low = str(tool_name or "").strip().lower()
    for banned in BANNED_TIME_STRETCH_TOOLS:
        if banned in low:
            raise ZeroStretchViolationError(
                f"ADR-0011 严禁使用变速/拉伸工具: {tool_name}"
            )


def assert_not_readonly_target(target_path: Path | str, readonly_roots: Iterable[Path | str]) -> None:
    """禁止向只读历史目录、原片素材或封印声线库执行任何写操作。"""
    tgt = Path(target_path).resolve()
    for root in readonly_roots:
        if not root:
            continue
        r = Path(root).resolve()
        if tgt == r or r in tgt.parents:
            raise ZeroStretchViolationError(f"禁止写入只读保护路径: {tgt} (受 {r} 保护)")


@dataclass
class ZeroStretchPlacement:
    """1.0x 零拉伸贴片结果审计记录。"""

    line_id: str
    onset_sec: float
    offset_sec: float
    target_start_sec: float
    target_end_sec: float
    overflow_frames: float
    stretch_ratio: float = LOCKED_TIME_STRETCH_RATIO
    clipped: bool = False


def place_audio_zero_stretch(
    timeline: np.ndarray,
    clip_audio: np.ndarray,
    onset_sec: float,
    target_end_sec: float,
    line_id: str,
    sr: int = TARGET_SAMPLE_RATE,
    fps: int = 24,
    fade_ms: float = DEFAULT_FADE_MS,
    room_tone_dbfs: float = DEFAULT_ROOM_TONE_FLOOR_DBFS,
    max_overflow_frames: float = MAX_VISIBLE_WINDOW_OVERFLOW_FRAMES,
    allow_natural_tail_overflow: bool = False,
) -> ZeroStretchPlacement:
    """以严格 1.0x 原速将单句对白精准贴入总时间轴（原地修改 timeline，不做任何重采样变速）。"""
    assert_zero_stretch(1.0)
    y = apply_cosine_fades(np.asarray(clip_audio, dtype=np.float64), sr=sr, fade_in_ms=fade_ms, fade_out_ms=fade_ms)
    start_idx = max(0, int(round(onset_sec * sr)))
    end_idx = min(len(timeline), start_idx + len(y))
    usable = end_idx - start_idx
    if usable <= 0:
        return ZeroStretchPlacement(
            line_id=line_id,
            onset_sec=onset_sec,
            offset_sec=onset_sec,
            target_start_sec=onset_sec,
            target_end_sec=target_end_sec,
            overflow_frames=0.0,
            clipped=True,
        )

    actual_end_sec = (start_idx + usable) / float(sr)
    overflow_frames = max(0.0, (actual_end_sec - target_end_sec) * float(fps))
    clipped = usable < len(y)
    if overflow_frames > max_overflow_frames and not allow_natural_tail_overflow:
        # 绝不拉伸，宁可显式标超窗供上层抽卡/分句重锚处理，也不做任何加速
        pass

    # 若贴片区域为空白，先铺极低底噪床再叠加，防止数字全零与环境底噪突变
    bed = synthesize_room_tone(usable, sr=sr, floor_dbfs=room_tone_dbfs, seed=abs(hash(line_id)) % 100000)
    seg = y[:usable]
    timeline[start_idx:end_idx] += seg + bed * 0.25

    return ZeroStretchPlacement(
        line_id=line_id,
        onset_sec=start_idx / float(sr),
        offset_sec=actual_end_sec,
        target_start_sec=onset_sec,
        target_end_sec=target_end_sec,
        overflow_frames=round(overflow_frames, 3),
        stretch_ratio=LOCKED_TIME_STRETCH_RATIO,
        clipped=clipped,
    )
