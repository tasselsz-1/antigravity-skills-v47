"""跨项目通用配置 Schema（ProjectProfile / RoleVoiceLock / DialogueLineSpec）。

彻底剥离单一剧集硬编码：任何剧集（如《示例历史剧》EP01 返修、EP02/EP03、视频复刻主链或外语译制项目）
均通过标准 dubbing_project.json 注入帧率、画幅、音画滞后、角色声线锁与台词时码。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .constants import (
    ALLOWED_COMPUTE_BACKENDS,
    DEFAULT_COMPUTE_BACKEND,
    DEFAULT_FPS,
    ENGINE_ALIAS_MAP,
    EXPLICIT_LOCAL_GPU_MODEL_WHITELIST,
    FLOW_NATIVE_AV_LAG_SEC,
    LOCKED_TIME_STRETCH_RATIO,
    TARGET_SAMPLE_RATE,
    VALID_SOURCE_MODES,
)


def normalize_engine_name(name: str) -> str:
    raw = str(name or "").strip()
    return ENGINE_ALIAS_MAP.get(raw, raw.lower().replace(" ", "_"))


@dataclass
class RoleVoiceLock:
    """单角色单 MASTER + 单引擎绑定规范（强制 0 切换）。"""

    role: str
    engine: str
    master_wav: str = ""
    distilled_from: str = ""
    pressure_anchors: dict[str, str] = field(default_factory=dict)
    locked: bool = True
    notes: str = ""

    def normalized_engine(self) -> str:
        return normalize_engine_name(self.engine)


@dataclass
class DialogueLineSpec:
    """单句台词规范（兼容独立返修 / 视频复刻 / 外语译制）。"""

    line_id: str
    role: str
    text: str
    start_sec: float
    end_sec: float
    clip_path: str = ""
    emotion: str = "normal"
    pressure_layer: str = "normal"
    mouth_visible: bool = True
    keep_original: bool = False
    source_text: str = ""
    shot_group_id: str = ""
    prefix_continuation_from: str = ""
    clauses: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def duration_sec(self) -> float:
        return max(0.0, float(self.end_sec) - float(self.start_sec))


@dataclass
class ProjectProfile:
    """跨项目通用配音工程配置（对应 governance/contracts/voice-dubbing.yaml）。"""

    project_id: str
    episode_id: str
    source_mode: str = "standalone"  # standalone | remake_v4 | translate
    fps: int = DEFAULT_FPS
    total_frames: int = 0
    width: int = 1920
    height: int = 1080
    sample_rate_hz: int = TARGET_SAMPLE_RATE
    compute_backend: str = DEFAULT_COMPUTE_BACKEND
    explicit_local_gpu_approved: bool = False
    av_lag_sec: float = FLOW_NATIVE_AV_LAG_SEC
    locked_time_stretch_ratio: float = LOCKED_TIME_STRETCH_RATIO
    read_only_sources: list[str] = field(default_factory=list)
    voice_cast_dir: str = ""
    acting_guides_dir: str = ""
    base_fx_wav: str = ""
    base_mx_wav: str = ""
    base_dx_wav: str = ""
    clean_clips_dir: str = ""
    output_dir: str = ""
    roles: dict[str, RoleVoiceLock] = field(default_factory=dict)
    lines: list[DialogueLineSpec] = field(default_factory=list)
    forbidden_merge_pairs: list[tuple[str, str]] = field(default_factory=list)
    training_banned_lines: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> list[str]:
        """校验配置是否符合 ADR-0011 与跨项目配音契约，返回错误列表。"""
        errors: list[str] = []
        if not self.project_id.strip():
            errors.append("MISSING_PROJECT_ID")
        if not self.episode_id.strip():
            errors.append("MISSING_EPISODE_ID")
        if self.source_mode not in VALID_SOURCE_MODES:
            errors.append(f"INVALID_SOURCE_MODE:{self.source_mode}")
        if self.sample_rate_hz != TARGET_SAMPLE_RATE:
            errors.append(f"INVALID_SAMPLE_RATE:{self.sample_rate_hz}!=48000")
        if self.fps <= 0:
            errors.append(f"INVALID_FPS:{self.fps}")
        if abs(float(self.locked_time_stretch_ratio) - 1.0) > 1e-9:
            errors.append(f"FORBIDDEN_TIME_STRETCH:{self.locked_time_stretch_ratio}")
        if self.compute_backend not in ALLOWED_COMPUTE_BACKENDS:
            errors.append(f"INVALID_COMPUTE_BACKEND:{self.compute_backend}")
        if self.compute_backend == "local-gpu" and not self.explicit_local_gpu_approved:
            errors.append("LOCAL_GPU_REQUIRES_EXPLICIT_APPROVAL_ADR_0011")
        if self.voice_cast_dir and self.acting_guides_dir:
            vc = Path(self.voice_cast_dir).resolve()
            ag = Path(self.acting_guides_dir).resolve()
            if vc == ag or vc in ag.parents or ag in vc.parents:
                errors.append("VOICE_CAST_AND_ACTING_GUIDES_MUST_BE_ISOLATED")
        seen_ids: set[str] = set()
        for ln in self.lines:
            if ln.line_id in seen_ids:
                errors.append(f"DUPLICATE_LINE_ID:{ln.line_id}")
            seen_ids.add(ln.line_id)
            if ln.end_sec < ln.start_sec:
                errors.append(f"INVALID_LINE_WINDOW:{ln.line_id}")
        if self.compute_backend == "local-gpu":
            wl = {normalize_engine_name(x) for x in EXPLICIT_LOCAL_GPU_MODEL_WHITELIST}
            for role_name, lock in self.roles.items():
                eng = lock.normalized_engine()
                if eng not in wl and eng not in {"v19_locked", "chorus_bit_exact", "keep_original"}:
                    errors.append(f"LOCAL_GPU_ENGINE_NOT_WHITELISTED:{role_name}:{eng}")
        return errors

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save_json(self, path: Path | str) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProjectProfile":
        raw_roles = data.get("roles") or {}
        roles: dict[str, RoleVoiceLock] = {}
        if isinstance(raw_roles, dict):
            for k, v in raw_roles.items():
                if isinstance(v, RoleVoiceLock):
                    roles[k] = v
                elif isinstance(v, dict):
                    rv = dict(v)
                    rv.setdefault("role", k)
                    roles[k] = RoleVoiceLock(**rv)
        raw_lines = data.get("lines") or []
        lines: list[DialogueLineSpec] = []
        for item in raw_lines:
            if isinstance(item, DialogueLineSpec):
                lines.append(item)
            elif isinstance(item, dict):
                lines.append(DialogueLineSpec(**item))
        pairs = [
            (str(a), str(b))
            for a, b in (data.get("forbidden_merge_pairs") or [])
            if a and b
        ]
        kw = {
            k: v
            for k, v in data.items()
            if k not in {"roles", "lines", "forbidden_merge_pairs"}
        }
        return cls(roles=roles, lines=lines, forbidden_merge_pairs=pairs, **kw)

    @classmethod
    def load_json(cls, path: Path | str) -> "ProjectProfile":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(data)
