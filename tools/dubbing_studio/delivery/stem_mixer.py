"""48kHz/24-bit 线性混音守恒（outside residual == 0.0）与响度/真峰值门禁。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from ..core.constants import (
    DELIVERY_MAX_TRUE_PEAK_DBTP,
    LUFS_TOLERANCE,
    TARGET_LUFS,
    TARGET_SAMPLE_RATE,
)
from ..core.dsp_clean import (
    estimate_integrated_lufs,
    measure_true_peak_dbtp_4x,
    sha256_file,
    write_wav_48k_24bit,
)


@dataclass
class LinearMixConservationReport:
    passed: bool
    outside_dx_max_residual: float
    outside_mix_max_residual: float
    integrated_lufs: float
    true_peak_dbtp_4x: float
    dx_path: str
    fx_path: str
    mx_path: str
    mix_path: str
    violations: list[str]


def build_conserved_stems(
    base_dx: np.ndarray,
    new_dx: np.ndarray,
    fx: np.ndarray,
    mx: np.ndarray,
    edit_windows_samples: list[tuple[int, int]],
    output_dir: Path | str,
    prefix: str,
    sr: int = TARGET_SAMPLE_RATE,
    target_lufs: float = TARGET_LUFS,
    lufs_tolerance: float = LUFS_TOLERANCE,
    max_true_peak_dbtp: float = DELIVERY_MAX_TRUE_PEAK_DBTP,
    enforce_lufs_gate: bool = False,
) -> LinearMixConservationReport:
    """精确合并 DX/FX/MX 产出 MIX，并严格核验编辑窗外 DX 与 MIX 残差均为 0.0。"""
    n = len(base_dx)
    if not (len(new_dx) == len(fx) == len(mx) == n):
        raise ValueError("DX / FX / MX 采样点长度必须完全一致")

    mask = np.zeros(n, dtype=bool)
    for a, b in edit_windows_samples:
        lo = max(0, min(n, int(a)))
        hi = max(lo, min(n, int(b)))
        mask[lo:hi] = True

    # 编辑窗外严格逐采样保留 base_dx，确保 outside_dx_max_residual == 0.0
    final_dx = np.where(mask, new_dx, base_dx)
    base_mix = base_dx + fx + mx
    final_mix = final_dx + fx + mx

    outside = ~mask
    outside_dx_res = float(np.max(np.abs(final_dx[outside] - base_dx[outside]))) if np.any(outside) else 0.0
    outside_mix_res = float(np.max(np.abs(final_mix[outside] - base_mix[outside]))) if np.any(outside) else 0.0

    tp = measure_true_peak_dbtp_4x(final_mix)
    lufs = estimate_integrated_lufs(final_mix, sr=sr)

    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)

    # 先写临时文件计算短 SHA-256，再原子落成标准命名 <PREFIX>_{DX,FX,MX,MIX}_<sha10>.wav
    stems = {"DX": final_dx, "FX": fx, "MX": mx, "MIX": final_mix}
    written: dict[str, str] = {}
    for tag, arr in stems.items():
        tmp_p = out_root / f".{prefix}_{tag}.tmp.wav"
        write_wav_48k_24bit(tmp_p, arr, sr=sr)
        short_hash = sha256_file(tmp_p, short=10)
        final_p = out_root / f"{prefix}_{tag}_{short_hash}.wav"
        if final_p.exists():
            final_p.unlink()
        tmp_p.replace(final_p)
        written[tag] = str(final_p)

    violations: list[str] = []
    if outside_dx_res != 0.0:
        violations.append(f"OUTSIDE_DX_NONZERO_RESIDUAL:{outside_dx_res}")
    if outside_mix_res != 0.0:
        violations.append(f"OUTSIDE_MIX_NONZERO_RESIDUAL:{outside_mix_res}")
    if tp > max_true_peak_dbtp:
        violations.append(f"TRUE_PEAK_EXCEEDED:{tp:.2f}>{max_true_peak_dbtp}")
    if enforce_lufs_gate and abs(lufs - target_lufs) > lufs_tolerance:
        violations.append(f"LUFS_OUT_OF_RANGE:{lufs:.2f} vs {target_lufs:.2f}+/-{lufs_tolerance}")

    return LinearMixConservationReport(
        passed=len(violations) == 0,
        outside_dx_max_residual=outside_dx_res,
        outside_mix_max_residual=outside_mix_res,
        integrated_lufs=round(lufs, 2),
        true_peak_dbtp_4x=round(tp, 2),
        dx_path=written["DX"],
        fx_path=written["FX"],
        mx_path=written["MX"],
        mix_path=written["MIX"],
        violations=violations,
    )
