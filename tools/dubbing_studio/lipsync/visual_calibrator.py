"""音画滞后多点视觉标定器（支持 Google Flow / Seedance / 实拍自定义 av_lag_sec）。"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median
from typing import Iterable

from ..core.constants import DEFAULT_FPS, FLOW_NATIVE_AV_LAG_SEC


@dataclass(frozen=True)
class CalibrationSample:
    """单个近景开口镜头的视觉标定观测（优先双唇音如 b/p/m 或明显张嘴帧）。"""

    line_id: str
    clip_name: str
    visual_mouth_open_sec: float
    native_audio_onset_sec: float

    @property
    def measured_lag_sec(self) -> float:
        return round(self.native_audio_onset_sec - self.visual_mouth_open_sec, 4)


def estimate_av_lag_sec(
    samples: Iterable[CalibrationSample],
    default_lag_sec: float = FLOW_NATIVE_AV_LAG_SEC,
) -> dict[str, float | int]:
    """根据多组近景嘴部标定样本计算稳健中位数滞后常数（秒与 24fps 帧数）。"""
    lags = [s.measured_lag_sec for s in samples]
    if not lags:
        return {
            "sample_count": 0,
            "av_lag_sec": default_lag_sec,
            "av_lag_frames_24fps": round(default_lag_sec * DEFAULT_FPS, 2),
            "spread_ms": 0.0,
        }
    med = float(median(lags))
    spread_ms = round((max(lags) - min(lags)) * 1000.0, 2)
    return {
        "sample_count": len(lags),
        "av_lag_sec": round(med, 4),
        "av_lag_frames_24fps": round(med * DEFAULT_FPS, 2),
        "spread_ms": spread_ms,
    }
