"""跨业务线画幅契约（AspectContract）：统一标准化与三层语义隔离。

明确分离三层概念（严禁混用）：
1. ProjectPreference  — 新任务/项目级意图偏好（style_and_cast / 分集索引 / 全局注册表等）；
2. EffectiveRequest   — 单次生成有效请求参数（LibTV / Flow 等执行器，附完整 source_chain）；
3. LockedMasterSpec   — P4 已封板母版规格（既有任务清单锁定分辨率/帧率，独立于新任务意图）。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
from typing import Any, Mapping

_RATIO_PAIR_RE = re.compile(
    r"(?<![\d.])(\d{1,3}(?:\.\d{1,4})?)\s*[:：xX×/]\s*(\d{1,3}(?:\.\d{1,4})?)(?![\d.])"
)
_STRICT_TWO = frozenset({"16:9", "9:16"})
_CANONICAL_FLOATS: tuple[tuple[str, float], ...] = (
    ("16:9", 16.0 / 9.0),
    ("9:16", 9.0 / 16.0),
    ("1:1", 1.0),
    ("4:3", 4.0 / 3.0),
    ("3:4", 3.0 / 4.0),
    ("21:9", 21.0 / 9.0),
    ("9:21", 9.0 / 21.0),
    ("3:2", 3.0 / 2.0),
    ("2:3", 2.0 / 3.0),
)


def normalize_aspect_ratio(
    raw: Any,
    *,
    allow_auto: bool = True,
    strict_two: bool = False,
) -> str | None:
    """将全角冒号、中英文混写或标准比例标准化为 'W:H' 或 'auto'；空值返回 None（绝不伪造默认值）。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    low = text.lower()
    if low in ("auto", "adaptive"):
        return low if (allow_auto and not strict_two) else None

    m = _RATIO_PAIR_RE.search(text)
    if not m:
        return None
    try:
        w_dec, h_dec = Decimal(m.group(1)), Decimal(m.group(2))
    except InvalidOperation:
        return None
    if w_dec <= 0 or h_dec <= 0:
        return None
    def _fmt_ratio_part(val: Decimal) -> str:
        norm_dec = val.normalize()
        if norm_dec == norm_dec.to_integral_value():
            return str(int(norm_dec))
        return format(norm_dec, "f")
    norm = f"{_fmt_ratio_part(w_dec)}:{_fmt_ratio_part(h_dec)}"
    if strict_two and norm not in _STRICT_TWO:
        return None
    return norm


def ratio_to_float(aspect: str | None) -> float | None:
    """将 '16:9'、'2.35:1' 等比例转为浮点宽高比；'auto' 或非法值返回 None。"""
    norm = normalize_aspect_ratio(aspect, allow_auto=False)
    if not norm:
        return None
    w_s, h_s = norm.split(":", 1)
    return float(w_s) / float(h_s)


def infer_canonical_aspect(width: int, height: int, *, tolerance: float = 0.06) -> str:
    """根据像素宽高推断最接近的标准比例名称。"""
    if width <= 0 or height <= 0:
        return "unknown"
    actual = float(width) / float(height)
    best_name = f"{width}:{height}"
    best_diff = 999.0
    for name, val in _CANONICAL_FLOATS:
        diff = abs(actual - val) / val
        if diff < best_diff:
            best_diff = diff
            best_name = name
    return best_name if best_diff <= tolerance else f"{width}:{height}"


def match_video_aspect(
    width: int,
    height: int,
    expected_aspect: str,
    *,
    tolerance: float = 0.06,
) -> tuple[bool, str]:
    """核验视频真实像素宽高是否符合目标画幅比例；返回 (matched, inferred_aspect)。"""
    inferred = infer_canonical_aspect(width, height, tolerance=tolerance)
    norm_exp = normalize_aspect_ratio(expected_aspect, allow_auto=True)
    if norm_exp is None:
        return False, inferred
    if norm_exp in ("auto", "adaptive"):
        return (width > 0 and height > 0), inferred
    exp_val = ratio_to_float(norm_exp)
    if exp_val is None or width <= 0 or height <= 0:
        return False, inferred
    actual = float(width) / float(height)
    rel_diff = abs(actual - exp_val) / exp_val
    return rel_diff <= tolerance, inferred


@dataclass(frozen=True)
class AspectResolution:
    """通用画幅解析结果（带完整来源追踪链）。"""

    aspect_ratio: str | None
    source: str
    source_chain: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ProjectPreference:
    """层 1：项目级新任务意图偏好（找不到时 aspect_ratio=None，不伪造默认值）。"""

    aspect_ratio: str | None
    source: str = "none"
    source_chain: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EffectiveRequest:
    """层 2：单次生成有效请求画幅（明确区分显式覆写与默认回退）。"""

    aspect_ratio: str
    source: str
    explicit_override: bool
    source_chain: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LockedMasterSpec:
    """层 3：P4 已封板母版规格（独立于新任务项目偏好）。"""

    aspect_ratio: str
    width: int
    height: int
    fps: float
    source: str
    source_chain: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_aspect_from_json(data: Any) -> str | None:
    """从常见项目 JSON 结构中读取显式画幅字段（绝不默认兜底）。"""
    if not isinstance(data, Mapping):
        return None
    direct_keys = ("aspect_ratio", "画幅比例", "画幅", "ratio", "target_aspect_ratio")
    for k in direct_keys:
        if k in data and data[k] not in (None, ""):
            norm = normalize_aspect_ratio(data[k], allow_auto=False)
            if norm:
                return norm
    # 常见嵌套块：visual_genes / global_settings / project / style
    for nest_key in ("project", "global_settings", "style", "visual_genes", "meta"):
        sub = data.get(nest_key)
        if isinstance(sub, Mapping):
            hit = _extract_aspect_from_json(sub)
            if hit:
                return hit
    return None


def detect_project_preference(
    project_root: str | Path | None,
    work_dir: str | Path | None = None,
    *,
    strict_two: bool = False,
) -> ProjectPreference:
    """从项目/工作区既有配置 JSON 中探测项目级画幅偏好（未配置时返回 None）。"""
    candidates: list[tuple[str, Path]] = []
    if work_dir is not None and str(work_dir).strip():
        wd = Path(work_dir).expanduser()
        candidates.append(("work_dir.style_and_cast", wd / "style_and_cast.json"))
        candidates.append(("work_dir.episode_index", wd / "分集索引.json"))
    if project_root is not None and str(project_root).strip():
        pr = Path(project_root).expanduser()
        candidates.append(("project.global_registry", pr / "全局设定" / "全剧世界观与角色注册表.json"))
        candidates.append(("project.style_and_cast", pr / "style_and_cast.json"))
        candidates.append(("project.episode_index", pr / "分集索引.json"))

    chain: list[dict[str, str]] = []
    warnings: list[str] = []
    seen_paths: set[str] = set()
    chosen_ratio: str | None = None
    chosen_source = "none"

    for label, path in candidates:
        key = str(path).lower()
        if key in seen_paths:
            continue
        seen_paths.add(key)
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            warnings.append(f"读取项目画幅配置失败 ({path.name}): {exc}")
            continue
        val = _extract_aspect_from_json(payload)
        if val is not None and strict_two and val not in _STRICT_TWO:
            warnings.append(f"忽略非二值画幅 {val!r} ({label}: {path.name})")
            val = None
        chain.append({"layer": label, "path": str(path), "value": val or ""})
        if val and chosen_ratio is None:
            chosen_ratio = val
            chosen_source = label
        elif val and chosen_ratio and val != chosen_ratio:
            warnings.append(
                f"项目画幅配置冲突：{chosen_source}={chosen_ratio} vs {label}={val}（按优先级保留 {chosen_ratio}）"
            )

    return ProjectPreference(
        aspect_ratio=chosen_ratio,
        source=chosen_source,
        source_chain=chain,
        warnings=warnings,
    )


def resolve_libtv_aspect(
    *,
    explicit_settings_aspect: Any = None,
    shortcut_aspect: Any = None,
    manifest_explicit_aspect: Any = None,
    project_preference: ProjectPreference | str | None = None,
    default_aspect: str = "16:9",
) -> EffectiveRequest:
    """按 P0-2 契约解析 LibTV 单次生成有效画幅：

    优先级：explicit_settings (--set ratio= / MCP settings)
          > shortcut_aspect (--aspect / MCP aspect)
          > manifest_explicit_aspect (V4.7 交付总表显式填写，区分 None 与 '16:9')
          > project_preference (ProjectPreference)
          > default_aspect ('16:9')
    """
    warnings: list[str] = []
    chain: list[dict[str, str]] = []

    norm_settings = normalize_aspect_ratio(explicit_settings_aspect, allow_auto=True)
    if explicit_settings_aspect not in (None, "") and norm_settings is None:
        raise ValueError(f"Invalid explicit settings aspect ratio: {explicit_settings_aspect!r}")

    norm_shortcut = normalize_aspect_ratio(shortcut_aspect, allow_auto=True)
    if shortcut_aspect not in (None, "") and norm_shortcut is None:
        raise ValueError(f"Invalid shortcut --aspect ratio: {shortcut_aspect!r}")

    norm_manifest = normalize_aspect_ratio(manifest_explicit_aspect, allow_auto=True)
    if manifest_explicit_aspect not in (None, "") and norm_manifest is None:
        warnings.append(f"Ignored unparseable manifest aspect ratio: {manifest_explicit_aspect!r}")

    if isinstance(project_preference, ProjectPreference):
        norm_proj = normalize_aspect_ratio(project_preference.aspect_ratio, allow_auto=False)
        warnings.extend(project_preference.warnings)
        proj_src = project_preference.source
    else:
        norm_proj = normalize_aspect_ratio(project_preference, allow_auto=False)
        proj_src = "project_preference" if norm_proj else "none"

    norm_default = normalize_aspect_ratio(default_aspect, allow_auto=False) or "16:9"

    if norm_settings and norm_shortcut and norm_settings != norm_shortcut:
        warnings.append(
            f"ASPECT_OVERRIDE_CONFLICT: explicit settings ratio={norm_settings!r} overrides shortcut aspect={norm_shortcut!r}"
        )

    candidates = [
        ("explicit_settings", norm_settings, True),
        ("shortcut_aspect", norm_shortcut, True),
        ("manifest_explicit", norm_manifest, True),
        (f"project_preference({proj_src})", norm_proj, False),
        ("default", norm_default, False),
    ]
    chosen_ratio = norm_default
    chosen_source = "default"
    chosen_explicit = False
    picked = False

    for layer_name, val, is_explicit in candidates:
        selected = False
        if not picked and val is not None:
            chosen_ratio = val
            chosen_source = layer_name
            chosen_explicit = is_explicit
            picked = True
            selected = True
        chain.append({
            "layer": layer_name,
            "value": val or "",
            "selected": "true" if selected else "false",
        })

    return EffectiveRequest(
        aspect_ratio=chosen_ratio,
        source=chosen_source,
        explicit_override=chosen_explicit,
        source_chain=chain,
        warnings=warnings,
    )
