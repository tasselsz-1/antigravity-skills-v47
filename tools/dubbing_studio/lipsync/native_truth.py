"""原生音轨语音岛提取与视觉口型真值映射（TRUE_VISUAL_LIP_TIME = NATIVE_AUDIO - av_lag_sec）。

基于《示例历史剧》EP02 全片 46 段 Flow 静音原片实测沉淀：
- 250–3600 Hz 带通滤波去除环境低频轰鸣与高频风噪后提取高信噪比人声语音岛；
- 减去视频生成源的实测音画滞后常数（Google Flow 跨 4 独立镜头标定为 0.19s / 4.5 帧 @ 24fps），
  即可获得亚 2 帧精度的视觉口型起止真值。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy.signal import butter, sosfiltfilt

from ..core.constants import DEFAULT_SPEECH_BANDPASS_HZ, FLOW_NATIVE_AV_LAG_SEC, TARGET_SAMPLE_RATE


@dataclass
class SpeechIsland:
    native_start_sec: float
    native_end_sec: float
    visual_start_sec: float
    visual_end_sec: float
    peak_rms: float

    @property
    def duration_sec(self) -> float:
        return max(0.0, self.visual_end_sec - self.visual_start_sec)


def bandpass_speech(
    audio: np.ndarray,
    sr: int = TARGET_SAMPLE_RATE,
    band_hz: tuple[float, float] = DEFAULT_SPEECH_BANDPASS_HZ,
) -> np.ndarray:
    y = np.asarray(audio, dtype=np.float64)
    if len(y) < 32:
        return y.copy()
    lo, hi = band_hz
    sos = butter(4, [lo / (0.5 * sr), min(hi, 0.45 * sr) / (0.5 * sr)], btype="bandpass", output="sos")
    return sosfiltfilt(sos, y)


def extract_visual_lip_islands(
    native_audio: np.ndarray,
    sr: int = TARGET_SAMPLE_RATE,
    av_lag_sec: float = FLOW_NATIVE_AV_LAG_SEC,
    window_ms: float = 20.0,
    hop_ms: float = 10.0,
    min_rms_db: float = -36.0,
    rel_peak_db: float = -22.0,
    min_island_ms: float = 80.0,
    merge_gap_ms: float = 160.0,
    timeline_offset_sec: float = 0.0,
) -> list[SpeechIsland]:
    """从原片原生音轨中提取人声语音岛，并换算为视觉口型真值起止时间。"""
    bp = bandpass_speech(native_audio, sr=sr)
    n = len(bp)
    win = max(1, int(round(sr * window_ms / 1000.0)))
    hop = max(1, int(round(sr * hop_ms / 1000.0)))
    if n < win:
        return []

    rms_vals: list[float] = []
    times: list[float] = []
    for pos in range(0, n - win + 1, hop):
        seg = bp[pos : pos + win]
        rms_vals.append(float(np.sqrt(np.mean(seg ** 2) + 1e-18)))
        times.append(pos / float(sr))

    rms_arr = np.asarray(rms_vals, dtype=np.float64)
    max_rms = float(np.max(rms_arr)) if rms_arr.size else 0.0
    abs_thresh = 10.0 ** (min_rms_db / 20.0)
    rel_thresh = max_rms * (10.0 ** (rel_peak_db / 20.0))
    thresh = max(abs_thresh, rel_thresh)
    active = rms_arr >= thresh

    raw_spans: list[tuple[float, float, float]] = []
    in_seg = False
    s_idx = 0
    for i, flag in enumerate(active):
        if flag and not in_seg:
            in_seg = True
            s_idx = i
        elif not flag and in_seg:
            in_seg = False
            t0 = times[s_idx]
            t1 = times[i - 1] + window_ms / 1000.0
            pk = float(np.max(rms_arr[s_idx:i]))
            raw_spans.append((t0, t1, pk))
    if in_seg:
        t0 = times[s_idx]
        t1 = times[-1] + window_ms / 1000.0
        pk = float(np.max(rms_arr[s_idx:]))
        raw_spans.append((t0, t1, pk))

    # 合并短间隙并过滤瞬态噪声
    merged: list[tuple[float, float, float]] = []
    gap_s = merge_gap_ms / 1000.0
    min_s = min_island_ms / 1000.0
    for t0, t1, pk in raw_spans:
        if merged and (t0 - merged[-1][1]) <= gap_s:
            prev0, _, prev_pk = merged[-1]
            merged[-1] = (prev0, t1, max(prev_pk, pk))
        else:
            merged.append((t0, t1, pk))

    islands: list[SpeechIsland] = []
    for t0, t1, pk in merged:
        if (t1 - t0) < min_s:
            continue
        ns = timeline_offset_sec + t0
        ne = timeline_offset_sec + t1
        vs = max(0.0, ns - av_lag_sec)
        ve = max(vs, ne - av_lag_sec)
        islands.append(
            SpeechIsland(
                native_start_sec=round(ns, 4),
                native_end_sec=round(ne, 4),
                visual_start_sec=round(vs, 4),
                visual_end_sec=round(ve, 4),
                peak_rms=round(pk, 6),
            )
        )
    return islands


def summarize_lipsync_accuracy(
    alignments: list[dict[str, Any]],
) -> dict[str, float]:
    """统计口型对齐误差分布（|dOn| / |dOff| 中位数、P90、最大值，单位 ms）。"""
    don = sorted(abs(float(a["d_on_ms"])) for a in alignments if a.get("mouth_visible", True))
    doff = sorted(abs(float(a["d_off_ms"])) for a in alignments if a.get("mouth_visible", True))
    if not don:
        return {"count": 0, "don_median_ms": 0.0, "don_p90_ms": 0.0, "don_max_ms": 0.0, "doff_median_ms": 0.0, "doff_p90_ms": 0.0}

    def _pct(arr: list[float], p: float) -> float:
        idx = min(len(arr) - 1, max(0, int(round((len(arr) - 1) * p))))
        return round(arr[idx], 2)

    return {
        "count": len(don),
        "don_median_ms": _pct(don, 0.50),
        "don_p90_ms": _pct(don, 0.90),
        "don_max_ms": round(max(don), 2),
        "doff_median_ms": _pct(doff, 0.50),
        "doff_p90_ms": _pct(doff, 0.90),
    }
