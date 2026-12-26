"""客观声学与自然度筛选门禁（边缘阶跃、自然语速比、CAM++ 相似度、同场基频/响度连贯与 Top-K 排序）。"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ..core.constants import (
    AUDITOR_DEFAULT_CAMPP_FLOOR,
    AUDITOR_MAX_EDGE_STEP_LINEAR,
    AUDITOR_TOP_K,
    CONTINUITY_MAX_F0_DELTA_HZ,
    CONTINUITY_MAX_F0_DELTA_SEMITONES,
    CONTINUITY_MAX_LUFS_DELTA_DB,
    MAX_NATURAL_INTER_CLAUSE_SILENCE_SEC,
    TARGET_SAMPLE_RATE,
)
from ..core.dsp_clean import estimate_integrated_lufs


@dataclass
class ObjectiveAuditResult:
    candidate_id: str
    passed: bool
    duration_sec: float
    pace_ratio: float
    edge_step_linear: float
    campp_sim: float | None
    score: float
    reject_reasons: list[str]


def measure_edge_step(audio: np.ndarray) -> float:
    y = np.asarray(audio, dtype=np.float64)
    if y.size == 0:
        return 0.0
    return float(max(abs(y[0]), abs(y[-1])))


def audit_candidate_audio(
    candidate_id: str,
    audio: np.ndarray,
    target_duration_sec: float,
    sr: int = TARGET_SAMPLE_RATE,
    campp_sim: float | None = None,
    campp_floor: float = AUDITOR_DEFAULT_CAMPP_FLOOR,
    max_edge_step: float = AUDITOR_MAX_EDGE_STEP_LINEAR,
    min_pace_ratio: float = 0.72,
    max_pace_ratio: float = 1.32,
) -> ObjectiveAuditResult:
    """对单条候选配音执行客观物理门禁与综合排序打分。"""
    y = np.asarray(audio, dtype=np.float64)
    dur = len(y) / float(sr)
    pace_ratio = (dur / target_duration_sec) if target_duration_sec > 0 else 1.0
    edge_step = measure_edge_step(y)
    rms = float(np.sqrt(np.mean(y ** 2) + 1e-18))

    reasons: list[str] = []
    if rms < 1e-4:
        reasons.append("SILENT_OR_EMPTY_AUDIO")
    if edge_step > max_edge_step:
        reasons.append(f"EDGE_STEP_EXCEEDED:{edge_step:.5f}>{max_edge_step}")
    if pace_ratio < min_pace_ratio or pace_ratio > max_pace_ratio:
        reasons.append(f"PACE_OUT_OF_BAND:{pace_ratio:.3f}")
    if campp_sim is not None and campp_sim < campp_floor:
        reasons.append(f"CAMPP_SIM_BELOW_FLOOR:{campp_sim:.3f}<{campp_floor}")

    pace_penalty = abs(pace_ratio - 1.0) * 2.5
    sim_bonus = (campp_sim if campp_sim is not None else 0.80) * 3.0
    edge_penalty = min(1.0, edge_step / max(max_edge_step, 1e-6)) * 0.5
    score = round(max(0.0, 5.0 + sim_bonus - 2.4 - pace_penalty - edge_penalty), 4)

    return ObjectiveAuditResult(
        candidate_id=candidate_id,
        passed=len(reasons) == 0,
        duration_sec=round(dur, 3),
        pace_ratio=round(pace_ratio, 4),
        edge_step_linear=round(edge_step, 6),
        campp_sim=round(campp_sim, 4) if campp_sim is not None else None,
        score=score,
        reject_reasons=reasons,
    )


def rank_top_k_candidates(
    results: list[ObjectiveAuditResult],
    top_k: int = AUDITOR_TOP_K,
) -> list[ObjectiveAuditResult]:
    passed = [r for r in results if r.passed]
    pool = passed if passed else results
    return sorted(pool, key=lambda r: (-r.score, abs(r.pace_ratio - 1.0)))[: max(1, top_k)]


@dataclass
class ContinuityPairAudit:
    scene_id: str
    role: str
    prev_line_id: str
    next_line_id: str
    delta_f0_semitones: float | None
    delta_f0_hz: float | None
    delta_lufs_db: float | None
    gap_sec: float | None
    passed: bool
    violations: list[str] = field(default_factory=list)


@dataclass
class SceneContinuityReport:
    passed: bool
    checked_pairs: int
    failed_pairs: int
    pair_audits: list[ContinuityPairAudit] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)


def estimate_median_f0_hz(
    audio: np.ndarray,
    sr: int = TARGET_SAMPLE_RATE,
    fmin_hz: float = 65.0,
    fmax_hz: float = 420.0,
) -> float | None:
    """纯离线零外部依赖基频中位数估算（归一化自相关 + 抛物线峰值插值）。"""
    y = np.asarray(audio, dtype=np.float64).squeeze()
    if y.ndim > 1:
        y = np.mean(y, axis=1)
    if y.size < max(64, int(sr * 0.05)):
        return None

    # 降采样至 ~16kHz 加速自相关并抗高频谐波干扰
    decim = max(1, int(round(sr / 16000.0)))
    y_ds = y[::decim]
    fs = sr / float(decim)
    y_ds = y_ds - float(np.mean(y_ds))
    global_rms = float(np.sqrt(np.mean(y_ds ** 2) + 1e-18))
    if global_rms < 1e-4:
        return None

    win = max(64, int(round(fs * 0.040)))
    hop = max(16, int(round(fs * 0.010)))
    lag_min = max(2, int(math.floor(fs / fmax_hz)))
    lag_max = min(win - 2, int(math.ceil(fs / fmin_hz)))
    if lag_max <= lag_min or len(y_ds) < win:
        return None

    f0_vals: list[float] = []
    window_fn = np.hanning(win)
    for pos in range(0, len(y_ds) - win + 1, hop):
        frame = y_ds[pos : pos + win]
        frame_rms = float(np.sqrt(np.mean(frame ** 2) + 1e-18))
        if frame_rms < max(1e-3, 0.08 * global_rms):
            continue
        xw = (frame - float(np.mean(frame))) * window_fn
        # FFT 自相关
        nfft = 1 << int(math.ceil(math.log2(2 * win)))
        spec = np.fft.rfft(xw, n=nfft)
        ac = np.fft.irfft(spec * np.conj(spec), n=nfft)[:win]
        if ac[0] <= 1e-12:
            continue
        norm_ac = ac / ac[0]
        seg = norm_ac[lag_min : lag_max + 1]
        peak_rel = int(np.argmax(seg))
        peak_val = float(seg[peak_rel])
        if peak_val < 0.45:
            continue
        lag = lag_min + peak_rel
        # 抛物线插值提高低频分辨率
        if 1 <= lag < len(norm_ac) - 1:
            y0, y1, y2 = float(norm_ac[lag - 1]), float(norm_ac[lag]), float(norm_ac[lag + 1])
            denom = y0 - 2.0 * y1 + y2
            if abs(denom) > 1e-12:
                delta = max(-0.5, min(0.5, 0.5 * (y0 - y2) / denom))
                lag_refined = lag + delta
            else:
                lag_refined = float(lag)
        else:
            lag_refined = float(lag)
        f0 = fs / max(lag_refined, 1e-6)
        if fmin_hz <= f0 <= fmax_hz:
            f0_vals.append(f0)

    if len(f0_vals) < 2:
        return None
    return round(float(np.median(f0_vals)), 2)


def f0_delta_semitones(f0_a: float, f0_b: float) -> float:
    if f0_a <= 0 or f0_b <= 0:
        return 0.0
    return round(float(12.0 * math.log2(f0_b / f0_a)), 3)


def measure_audio_continuity_features(
    audio: np.ndarray,
    sr: int = TARGET_SAMPLE_RATE,
) -> dict[str, float | None]:
    """提取单条音频的基频中位数、综合响度、时长与边缘阶跃，供同场连贯门禁复用。"""
    y = np.asarray(audio, dtype=np.float64)
    return {
        "median_f0_hz": estimate_median_f0_hz(y, sr=sr),
        "integrated_lufs": round(estimate_integrated_lufs(y, sr=sr), 2),
        "duration_sec": round(len(y) / float(sr), 3),
        "edge_step_linear": round(measure_edge_step(y), 6),
    }


def audit_scene_continuity(
    line_metrics: list[dict[str, Any]],
    max_f0_semitones: float = CONTINUITY_MAX_F0_DELTA_SEMITONES,
    max_f0_hz: float = CONTINUITY_MAX_F0_DELTA_HZ,
    max_lufs_delta_db: float = CONTINUITY_MAX_LUFS_DELTA_DB,
    max_silence_gap_sec: float = MAX_NATURAL_INTER_CLAUSE_SILENCE_SEC,
) -> SceneContinuityReport:
    """解法 1 同场景同角色相邻句连贯门禁（|ΔF0| <= ±1.5st & ±15Hz, |ΔLUFS| <= ±0.5dB, 句间静音 <= 0.65s）。"""
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for idx, rec in enumerate(line_metrics):
        role = str(rec.get("role") or "").strip()
        scene = str(rec.get("scene_id") or rec.get("clip_path") or "").strip()
        if not role or not scene:
            continue
        item = dict(rec)
        item.setdefault("_order", idx)
        grouped.setdefault((scene, role), []).append(item)

    pair_audits: list[ContinuityPairAudit] = []
    all_violations: list[str] = []

    for (scene, role), items in sorted(grouped.items()):
        if len(items) < 2:
            continue
        items.sort(key=lambda r: (float(r.get("start_sec", r["_order"])), int(r["_order"])))
        for prev, nxt in zip(items, items[1:]):
            p_id = str(prev.get("line_id") or "")
            n_id = str(nxt.get("line_id") or "")
            f0_a = prev.get("median_f0_hz")
            f0_b = nxt.get("median_f0_hz")
            lufs_a = prev.get("integrated_lufs")
            lufs_b = nxt.get("integrated_lufs")

            d_st: float | None = None
            d_hz: float | None = None
            d_lufs: float | None = None
            gap_sec: float | None = None
            v_list: list[str] = []

            if f0_a is not None and f0_b is not None and float(f0_a) > 0 and float(f0_b) > 0:
                d_st = f0_delta_semitones(float(f0_a), float(f0_b))
                d_hz = round(float(f0_b) - float(f0_a), 2)
                if abs(d_st) > max_f0_semitones or abs(d_hz) > max_f0_hz:
                    v_list.append(
                        f"F0_JUMP_EXCEEDED:{scene}:{role}:{p_id}->{n_id}:{d_st:+.2f}st({d_hz:+.1f}Hz)"
                    )

            if lufs_a is not None and lufs_b is not None:
                d_lufs = round(float(lufs_b) - float(lufs_a), 2)
                if abs(d_lufs) > max_lufs_delta_db:
                    v_list.append(
                        f"LUFS_JUMP_EXCEEDED:{scene}:{role}:{p_id}->{n_id}:{d_lufs:+.2f}dB"
                    )

            if "end_sec" in prev and "start_sec" in nxt and prev["end_sec"] is not None and nxt["start_sec"] is not None:
                gap_sec = round(float(nxt["start_sec"]) - float(prev["end_sec"]), 3)
                if gap_sec > max_silence_gap_sec and not bool(nxt.get("cutaway_handled", False)):
                    v_list.append(
                        f"INTER_CLAUSE_SILENCE_EXCEEDED:{scene}:{role}:{p_id}->{n_id}:{gap_sec:.3f}s>{max_silence_gap_sec:.2f}s"
                    )

            pair_audits.append(
                ContinuityPairAudit(
                    scene_id=scene,
                    role=role,
                    prev_line_id=p_id,
                    next_line_id=n_id,
                    delta_f0_semitones=d_st,
                    delta_f0_hz=d_hz,
                    delta_lufs_db=d_lufs,
                    gap_sec=gap_sec,
                    passed=len(v_list) == 0,
                    violations=v_list,
                )
            )
            all_violations.extend(v_list)

    failed = sum(1 for p in pair_audits if not p.passed)
    return SceneContinuityReport(
        passed=(failed == 0),
        checked_pairs=len(pair_audits),
        failed_pairs=failed,
        pair_audits=pair_audits,
        violations=all_violations,
    )
