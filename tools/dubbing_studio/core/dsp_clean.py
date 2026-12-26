"""干净音频 DSP 与 48kHz/24-bit PCM I/O 工具（无电音、零拉伸）。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import butter, resample_poly, sosfiltfilt

from .constants import (
    DEFAULT_FADE_MS,
    DEFAULT_HPF_HZ,
    DEFAULT_PAUSE_GATE_DBFS,
    DEFAULT_ROOM_TONE_FLOOR_DBFS,
    MIN_POST_TAIL_GUARD_MS,
    MIN_PRE_ONSET_GUARD_MS,
    TARGET_SAMPLE_RATE,
    TARGET_SUBTYPE,
)


def sha256_file(path: Path | str, short: int = 0) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    digest = h.hexdigest()
    return digest[:short] if short > 0 else digest


def read_audio_48k_mono(path: Path | str) -> tuple[np.ndarray, int]:
    """读取音频并安全统一到 float64 单声道 48kHz（严禁改写源文件）。"""
    data, sr = sf.read(str(path), dtype="float64", always_2d=True)
    mono = np.mean(data, axis=1)
    if sr != TARGET_SAMPLE_RATE:
        g = int(np.gcd(int(sr), TARGET_SAMPLE_RATE))
        mono = resample_poly(mono, TARGET_SAMPLE_RATE // g, int(sr) // g)
        sr = TARGET_SAMPLE_RATE
    return np.asarray(mono, dtype=np.float64), int(sr)


def write_wav_48k_24bit(path: Path | str, audio: np.ndarray, sr: int = TARGET_SAMPLE_RATE) -> Path:
    if sr != TARGET_SAMPLE_RATE:
        raise ValueError(f"交付采样率必须为 {TARGET_SAMPLE_RATE}Hz，当前为 {sr}Hz")
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    clipped = np.clip(np.asarray(audio, dtype=np.float64), -1.0, 1.0)
    sf.write(str(out), clipped, TARGET_SAMPLE_RATE, subtype=TARGET_SUBTYPE)
    return out


def apply_cosine_fades(
    audio: np.ndarray,
    sr: int = TARGET_SAMPLE_RATE,
    fade_in_ms: float = DEFAULT_FADE_MS,
    fade_out_ms: float = DEFAULT_FADE_MS,
) -> np.ndarray:
    """应用等功率余弦淡入淡出，消除拼接爆音与边缘阶跃。"""
    y = np.asarray(audio, dtype=np.float64).copy()
    n = len(y)
    if n == 0:
        return y
    fi = min(int(round(sr * fade_in_ms / 1000.0)), n // 2)
    fo = min(int(round(sr * fade_out_ms / 1000.0)), n // 2)
    if fi > 0:
        ramp = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fi, endpoint=False)))
        y[:fi] *= ramp
    if fo > 0:
        ramp = 0.5 * (1.0 + np.cos(np.linspace(0.0, np.pi, fo, endpoint=False)))
        y[-fo:] *= ramp
    return y


def apply_clean_voice_dsp(
    audio: np.ndarray,
    sr: int = TARGET_SAMPLE_RATE,
    hpf_hz: float = DEFAULT_HPF_HZ,
    pause_gate_dbfs: float = DEFAULT_PAUSE_GATE_DBFS,
    pre_guard_ms: float = MIN_PRE_ONSET_GUARD_MS,
    post_guard_ms: float = MIN_POST_TAIL_GUARD_MS,
) -> np.ndarray:
    """干净人声预处理：60Hz 高通滤除次声隆隆声 + 边缘保护静音门（不做激进降噪，绝不引入电音）。"""
    y = np.asarray(audio, dtype=np.float64).copy()
    if len(y) < 32:
        return y
    # 1. 60Hz 二阶零相位高通滤波
    sos = butter(2, hpf_hz / (0.5 * sr), btype="highpass", output="sos")
    y = sosfiltfilt(sos, y)

    # 2. 边缘保护软静音门（20ms 帧平滑包络，保护字头气口与字尾余韵）
    win = max(1, int(round(sr * 0.020)))
    hop = max(1, win // 2)
    thresh = 10.0 ** (pause_gate_dbfs / 20.0)
    mask = np.zeros(len(y), dtype=np.float64)
    pre_s = int(round(sr * pre_guard_ms / 1000.0))
    post_s = int(round(sr * post_guard_ms / 1000.0))

    for pos in range(0, len(y), hop):
        end = min(len(y), pos + win)
        rms = float(np.sqrt(np.mean(y[pos:end] ** 2) + 1e-18))
        if rms >= thresh:
            a = max(0, pos - pre_s)
            b = min(len(y), end + post_s)
            mask[a:b] = 1.0

    # 平滑门控边缘（防止门控呼吸感或阶跃）
    smooth_n = max(1, int(round(sr * 0.015)))
    kernel = np.hanning(smooth_n * 2 + 1)
    kernel /= np.sum(kernel)
    gain = np.convolve(mask, kernel, mode="same")
    # 停顿处衰减至 -24dB 而非硬零，保持自然空气感
    gain = 0.06 + 0.94 * np.clip(gain, 0.0, 1.0)
    return apply_cosine_fades(y * gain, sr=sr)


def synthesize_room_tone(
    num_samples: int,
    sr: int = TARGET_SAMPLE_RATE,
    floor_dbfs: float = DEFAULT_ROOM_TONE_FLOOR_DBFS,
    seed: int = 42,
) -> np.ndarray:
    """生成平滑低频滚降自然底噪床（默认 -56 dBFS），用于 1.0x 分句间隔无缝填补。"""
    if num_samples <= 0:
        return np.zeros(0, dtype=np.float64)
    rng = np.random.default_rng(seed)
    white = rng.standard_normal(num_samples)
    if num_samples >= 32:
        sos = butter(2, [80.0 / (0.5 * sr), 2400.0 / (0.5 * sr)], btype="bandpass", output="sos")
        bed = sosfiltfilt(sos, white)
    else:
        bed = white
    rms = float(np.sqrt(np.mean(bed ** 2) + 1e-18))
    target_rms = 10.0 ** (floor_dbfs / 20.0)
    return bed * (target_rms / rms)


def measure_true_peak_dbtp_4x(audio: np.ndarray) -> float:
    """4x 过采样真峰值测量（dBTP）。"""
    y = np.asarray(audio, dtype=np.float64)
    if y.size == 0:
        return -120.0
    if y.ndim == 2:
        peaks = [float(np.max(np.abs(resample_poly(y[:, c], 4, 1)))) for c in range(y.shape[1])]
        peak = max(peaks)
    else:
        peak = float(np.max(np.abs(resample_poly(y, 4, 1))))
    return float(20.0 * np.log10(max(peak, 1e-12)))


def estimate_integrated_lufs(audio: np.ndarray, sr: int = TARGET_SAMPLE_RATE) -> float:
    """简化的 K-加权门控综合响度估算（与 ITU-R BS.1770-4 一致量级，纯离线零外部依赖）。"""
    y = np.asarray(audio, dtype=np.float64)
    if y.size == 0:
        return -70.0
    if y.ndim == 2:
        y = np.mean(y, axis=1)
    if len(y) >= 64:
        sos = butter(2, 100.0 / (0.5 * sr), btype="highpass", output="sos")
        y_k = sosfiltfilt(sos, y)
    else:
        y_k = y
    block = max(1, int(round(sr * 0.400)))
    step = max(1, int(round(sr * 0.100)))
    powers: list[float] = []
    for pos in range(0, max(1, len(y_k) - block + 1), step):
        seg = y_k[pos : pos + block]
        p = float(np.mean(seg ** 2))
        if p > 10.0 ** ((-70.0 + 0.691) / 10.0):
            powers.append(p)
    if not powers:
        return -70.0
    mean_p = float(np.mean(powers))
    rel_gate = mean_p * (10.0 ** (-10.0 / 10.0))
    gated = [p for p in powers if p >= rel_gate]
    final_p = float(np.mean(gated)) if gated else mean_p
    return float(-0.691 + 10.0 * np.log10(max(final_p, 1e-12)))
