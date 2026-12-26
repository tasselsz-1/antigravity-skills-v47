#!/usr/bin/env python3
"""Unified dual-profile contract for 0agy historical film 1:1 remake pipelines.

Supports both production profiles without duplicating orchestration code:
- Profile A (`historical_9x16`): 16:9 -> 9:16 vertical remake (Strategy A vertical expand / Strategy B depth reblock)
- Profile B (`historical_16x9`): 16:9 -> 16:9 same-aspect 1:1 widescreen remake (`S_same_aspect_1to1`)
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from tools.core.aspect_contract import normalize_aspect_ratio as _normalize_aspect_ratio
except ModuleNotFoundError:
    from core.aspect_contract import normalize_aspect_ratio as _normalize_aspect_ratio

PROFILE_HISTORICAL_9X16 = "historical_9x16"
PROFILE_HISTORICAL_16X9 = "historical_16x9"
VALID_HISTORICAL_PROFILES: tuple[str, str] = (
    PROFILE_HISTORICAL_9X16,
    PROFILE_HISTORICAL_16X9,
)

DEFAULT_VIDEO_FPS = 24.0
_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


@dataclass(frozen=True)
class HistoricalProfileSpec:
    profile_id: str
    title_zh: str
    aspect_flow_label: str
    orig_aspect_ratio: str
    target_aspect_ratio: str
    target_tag: str
    schema_version: str
    qc_schema_version: str
    template_path: Path
    default_recomposition_strategy: str
    allowed_recomposition_strategies: tuple[str, ...]
    default_ab_layout: str = "hstack"
    default_preview_fps: float = DEFAULT_VIDEO_FPS

    @property
    def is_same_aspect(self) -> bool:
        return self.orig_aspect_ratio == self.target_aspect_ratio

    def to_manifest_fields(self) -> dict[str, Any]:
        return {
            "profile": self.profile_id,
            "remake_profile": self.profile_id,
            "orig_aspect_ratio": self.orig_aspect_ratio,
            "target_aspect_ratio": self.target_aspect_ratio,
            "aspect_ratio": self.target_aspect_ratio,
            "default_fps": self.default_preview_fps,
        }


PROFILE_SPECS: dict[str, HistoricalProfileSpec] = {
    PROFILE_HISTORICAL_9X16: HistoricalProfileSpec(
        profile_id=PROFILE_HISTORICAL_9X16,
        title_zh="历史老电影 16:9→9:16 竖屏 1:1 复刻",
        aspect_flow_label="16:9→9:16",
        orig_aspect_ratio="16:9",
        target_aspect_ratio="9:16",
        target_tag="9x16",
        schema_version="historical_9x16_v2",
        qc_schema_version="historical_9x16_qc_v1",
        template_path=_TEMPLATES_DIR / "historical_9x16_prompts.md",
        default_recomposition_strategy="A_vertical_expand",
        allowed_recomposition_strategies=("A_vertical_expand", "B_depth_reblock"),
        default_ab_layout="hstack",
        default_preview_fps=DEFAULT_VIDEO_FPS,
    ),
    PROFILE_HISTORICAL_16X9: HistoricalProfileSpec(
        profile_id=PROFILE_HISTORICAL_16X9,
        title_zh="历史老电影 16:9→16:9 同画幅横屏 1:1 复刻",
        aspect_flow_label="16:9→16:9",
        orig_aspect_ratio="16:9",
        target_aspect_ratio="16:9",
        target_tag="16x9",
        schema_version="historical_16x9_v2",
        qc_schema_version="historical_16x9_qc_v1",
        template_path=_TEMPLATES_DIR / "historical_16x9_prompts.md",
        default_recomposition_strategy="S_same_aspect_1to1",
        allowed_recomposition_strategies=("S_same_aspect_1to1",),
        default_ab_layout="hstack",
        default_preview_fps=DEFAULT_VIDEO_FPS,
    ),
}

_PROFILE_ALIASES: dict[str, str] = {
    "historical_9x16": PROFILE_HISTORICAL_9X16,
    "historical-9x16": PROFILE_HISTORICAL_9X16,
    "hist_9x16": PROFILE_HISTORICAL_9X16,
    "16x9_to_9x16": PROFILE_HISTORICAL_9X16,
    "16:9->9:16": PROFILE_HISTORICAL_9X16,
    "9x16": PROFILE_HISTORICAL_9X16,
    "9:16": PROFILE_HISTORICAL_9X16,
    "historical_16x9": PROFILE_HISTORICAL_16X9,
    "historical-16x9": PROFILE_HISTORICAL_16X9,
    "hist_16x9": PROFILE_HISTORICAL_16X9,
    "16x9_to_16x9": PROFILE_HISTORICAL_16X9,
    "profile_16x9_to_16x9": PROFILE_HISTORICAL_16X9,
    "16:9->16:9": PROFILE_HISTORICAL_16X9,
    "16x9": PROFILE_HISTORICAL_16X9,
    "16:9": PROFILE_HISTORICAL_16X9,
}


def normalize_historical_profile(
    profile: str | None,
    *,
    allow_none: bool = True,
) -> str | None:
    """Normalize profile name or alias to canonical `historical_9x16` / `historical_16x9`."""
    if profile is None:
        return None if allow_none else PROFILE_HISTORICAL_9X16
    raw = str(profile).strip()
    if not raw:
        return None if allow_none else PROFILE_HISTORICAL_9X16
    key = raw.lower().replace(" ", "").replace("→", "->")
    if key in _PROFILE_ALIASES:
        return _PROFILE_ALIASES[key]
    norm_ar = _normalize_aspect_ratio(raw, allow_auto=False)
    if norm_ar == "9:16":
        return PROFILE_HISTORICAL_9X16
    if norm_ar == "16:9":
        return PROFILE_HISTORICAL_16X9
    raise ValueError(
        f"不支持的历史复刻流派 profile={profile!r}（仅支持 historical_9x16 / historical_16x9）"
    )


def resolve_historical_profile(
    profile: str | None = None,
    *,
    target_aspect_ratio: str | None = None,
    manifest: dict[str, Any] | None = None,
    default: str = PROFILE_HISTORICAL_9X16,
) -> HistoricalProfileSpec:
    """Resolve active HistoricalProfileSpec with strict conflict checks."""
    explicit_prof = normalize_historical_profile(profile, allow_none=True)
    explicit_ar = (
        _normalize_aspect_ratio(target_aspect_ratio, allow_auto=False)
        if target_aspect_ratio is not None and str(target_aspect_ratio).strip()
        else None
    )
    if target_aspect_ratio is not None and str(target_aspect_ratio).strip() and explicit_ar is None:
        raise ValueError(f"无效目标画幅 target_aspect_ratio={target_aspect_ratio!r}")

    if explicit_prof and explicit_ar:
        spec = PROFILE_SPECS[explicit_prof]
        if spec.target_aspect_ratio != explicit_ar:
            raise ValueError(
                f"流派 {explicit_prof} 目标画幅为 {spec.target_aspect_ratio}，与显式画幅 {explicit_ar} 冲突"
            )
        return spec
    if explicit_prof:
        return PROFILE_SPECS[explicit_prof]
    if explicit_ar:
        if explicit_ar == "16:9":
            return PROFILE_SPECS[PROFILE_HISTORICAL_16X9]
        if explicit_ar == "9:16":
            return PROFILE_SPECS[PROFILE_HISTORICAL_9X16]
        raise ValueError(f"历史复刻流派暂仅支持 9:16 / 16:9，收到 {explicit_ar!r}")

    if isinstance(manifest, dict):
        m_prof = manifest.get("profile") or manifest.get("remake_profile")
        if m_prof:
            return PROFILE_SPECS[normalize_historical_profile(str(m_prof), allow_none=False)]
        m_schema = str(manifest.get("schema_version") or "").lower()
        if "16x9" in m_schema:
            return PROFILE_SPECS[PROFILE_HISTORICAL_16X9]
        m_ar = manifest.get("target_aspect_ratio") or manifest.get("aspect_ratio")
        if m_ar:
            norm_m_ar = _normalize_aspect_ratio(str(m_ar), allow_auto=False)
            if norm_m_ar == "16:9":
                return PROFILE_SPECS[PROFILE_HISTORICAL_16X9]
            if norm_m_ar == "9:16":
                return PROFILE_SPECS[PROFILE_HISTORICAL_9X16]

    canon_default = normalize_historical_profile(default, allow_none=False)
    assert canon_default is not None
    return PROFILE_SPECS[canon_default]


def get_profile_spec(profile: str | None = None) -> HistoricalProfileSpec:
    return resolve_historical_profile(profile)


def infer_aspect_for_profile(profile: str | None, fallback_aspect: str | None = None) -> str | None:
    """Return canonical aspect ratio (`9:16` / `16:9`) implied by a remake profile, if recognized."""
    if profile is not None and str(profile).strip():
        try:
            return resolve_historical_profile(profile).target_aspect_ratio
        except ValueError:
            pass
    if fallback_aspect is not None and str(fallback_aspect).strip():
        return _normalize_aspect_ratio(str(fallback_aspect), allow_auto=False)
    return None
