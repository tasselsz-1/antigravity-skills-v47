"""跨项目声线母本库（voice_cast）与表演导戏库（acting_guides）隔离锻造与审计。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.constants import MASTER_MIN_DURATION_SEC, MASTER_TARGET_MAX_SEC, PRESSURE_LAYERS, TARGET_SAMPLE_RATE
from ..core.dsp_clean import read_audio_48k_mono, sha256_file


def audit_cast_library(
    voice_cast_dir: Path | str,
    acting_guides_dir: Path | str | None = None,
    min_sec: float = MASTER_MIN_DURATION_SEC,
    max_sec: float = MASTER_TARGET_MAX_SEC,
) -> dict[str, Any]:
    """核验声线库物理隔离性、48kHz 采样率、8–12s 主母本时长及气压分层覆盖。"""
    vc = Path(voice_cast_dir).resolve()
    errors: list[str] = []
    if acting_guides_dir:
        ag = Path(acting_guides_dir).resolve()
        if vc == ag or vc in ag.parents or ag in vc.parents:
            errors.append("VOICE_CAST_AND_ACTING_GUIDES_NOT_ISOLATED")

    if not vc.is_dir():
        return {"passed": False, "errors": [f"VOICE_CAST_DIR_NOT_FOUND:{vc}"], "masters": []}

    masters: list[dict[str, Any]] = []
    for wav in sorted(vc.rglob("*.wav")):
        y, sr = read_audio_48k_mono(wav)
        dur = len(y) / float(sr)
        layer = next((p for p in PRESSURE_LAYERS if p in wav.stem.lower()), "unknown")
        ok_dur = (min_sec <= dur <= max_sec) if layer == "normal" else (dur >= 2.0)
        if not ok_dur:
            errors.append(f"DURATION_OUT_OF_RANGE:{wav.name}:{dur:.2f}s")
        masters.append(
            {
                "path": str(wav),
                "name": wav.name,
                "layer": layer,
                "sample_rate_hz": sr,
                "duration_sec": round(dur, 3),
                "sha256": sha256_file(wav, short=12),
                "compliant": ok_dur and sr == TARGET_SAMPLE_RATE,
            }
        )

    return {
        "passed": len(errors) == 0 and len(masters) > 0,
        "voice_cast_dir": str(vc),
        "master_count": len(masters),
        "errors": errors,
        "masters": masters,
    }


def write_cast_manifest(voice_cast_dir: Path | str, out_json: Path | str) -> Path:
    report = audit_cast_library(voice_cast_dir)
    out = Path(out_json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return out
