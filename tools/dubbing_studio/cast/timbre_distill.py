"""两跳音色蒸馏配方与质量校验（沉淀 R5_flow_distill 抗电音/抗拉伸母本锻造范式）。

典型用途：当参考原声（如某角色本音粗犷有魅力）混有背景噪声或被旧版拉伸产生电音时，
先以干净声学参数蒸馏出高质感 48kHz 中间干声（Hop 1），筛选后再二跳提纯稳定 8–12s 主母本（Hop 2），
彻底去除电音与呼吸伪影，再锁定为该角色全集唯一 MASTER。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.constants import (
    DEFAULT_HPF_HZ,
    DEFAULT_PAUSE_GATE_DBFS,
    MASTER_MIN_DURATION_SEC,
    MASTER_TARGET_MAX_SEC,
    TARGET_SAMPLE_RATE,
)
from ..core.dsp_clean import apply_clean_voice_dsp, read_audio_48k_mono, sha256_file, write_wav_48k_24bit


@dataclass
class DistillSpec:
    role: str
    source_seed_wav: str
    style_prompt: str
    hop1_seeds: list[int] = field(default_factory=lambda: [65001, 65011, 65021])
    hop2_seeds: list[int] = field(default_factory=lambda: [66001, 66011])
    target_min_sec: float = MASTER_MIN_DURATION_SEC
    target_max_sec: float = MASTER_TARGET_MAX_SEC


def purify_distilled_master(
    input_wav: Path | str,
    output_wav: Path | str,
    hpf_hz: float = DEFAULT_HPF_HZ,
    pause_gate_dbfs: float = DEFAULT_PAUSE_GATE_DBFS,
) -> dict[str, Any]:
    """对蒸馏候选母本执行 60Hz HPF + 边缘保护静音门 + 48kHz/24-bit 固化并校验时长区间。"""
    y, sr = read_audio_48k_mono(input_wav)
    clean = apply_clean_voice_dsp(y, sr=sr, hpf_hz=hpf_hz, pause_gate_dbfs=pause_gate_dbfs)
    dur = len(clean) / float(TARGET_SAMPLE_RATE)
    out = write_wav_48k_24bit(output_wav, clean, sr=TARGET_SAMPLE_RATE)
    return {
        "output_wav": str(out),
        "sample_rate_hz": TARGET_SAMPLE_RATE,
        "duration_sec": round(dur, 3),
        "within_master_window": MASTER_MIN_DURATION_SEC <= dur <= MASTER_TARGET_MAX_SEC,
        "sha256": sha256_file(out, short=12),
    }
