"""单角色单 MASTER + 单引擎零切换硬门禁（total_voice_switches == 0）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.constants import (
    CONTINUITY_MAX_F0_DELTA_HZ,
    CONTINUITY_MAX_F0_DELTA_SEMITONES,
    CONTINUITY_MAX_LUFS_DELTA_DB,
    MAX_NATURAL_INTER_CLAUSE_SILENCE_SEC,
)
from ..core.project_profile import ProjectProfile, normalize_engine_name
from ..qc.natural_auditor import SceneContinuityReport, audit_scene_continuity


@dataclass
class VoiceSwitchAuditReport:
    passed: bool
    total_voice_switches: int
    role_summary: dict[str, dict[str, Any]] = field(default_factory=dict)
    violations: list[str] = field(default_factory=list)


def audit_single_voice_lock(
    profile: ProjectProfile,
    rendered_line_records: list[dict[str, Any]],
) -> VoiceSwitchAuditReport:
    """校验全集同一角色是否严格锁死单一 MASTER 与单一归一化引擎（0 切换）。

    rendered_line_records 每项包含:
      - line_id: str
      - role: str
      - engine: str
      - master_wav: str (保留原声/合唱可为空或固定标签)
    """
    by_role: dict[str, set[tuple[str, str]]] = {}
    counts: dict[str, int] = {}
    violations: list[str] = []

    for rec in rendered_line_records:
        role = str(rec.get("role") or "").strip()
        line_id = str(rec.get("line_id") or "").strip()
        if not role:
            violations.append(f"MISSING_ROLE:{line_id}")
            continue
        eng = normalize_engine_name(str(rec.get("engine") or ""))
        raw_master = str(rec.get("master_wav") or "").strip()
        norm_master = str(Path(raw_master).name).lower() if raw_master else "__locked_builtin__"
        by_role.setdefault(role, set()).add((eng, norm_master))
        counts[role] = counts.get(role, 0) + 1

        # 对照 profile 角色锁核验是否越权换引擎
        if role in profile.roles and profile.roles[role].locked:
            expected_eng = profile.roles[role].normalized_engine()
            if expected_eng and eng != expected_eng:
                violations.append(
                    f"ENGINE_MISMATCH:{role}:{line_id}:got={eng}:expected={expected_eng}"
                )

    # 校验不可归并隔离对（防止两个不同角色误用同一个 MASTER）
    role_masters: dict[str, set[str]] = {}
    for role, pairs in by_role.items():
        role_masters[role] = {m for _, m in pairs if m != "__locked_builtin__"}

    for role_a, role_b in profile.forbidden_merge_pairs:
        shared = role_masters.get(role_a, set()) & role_masters.get(role_b, set())
        if shared:
            violations.append(
                f"FORBIDDEN_MERGE_PAIR_SHARED_MASTER:{role_a}<->{role_b}:{sorted(shared)}"
            )

    total_switches = 0
    role_summary: dict[str, dict[str, Any]] = {}
    for role, pairs in sorted(by_role.items()):
        switches = max(0, len(pairs) - 1)
        total_switches += switches
        if switches > 0:
            violations.append(f"INTRA_ROLE_VOICE_SWITCH:{role}:variants={sorted(pairs)}")
        role_summary[role] = {
            "line_count": counts.get(role, 0),
            "variants": [{"engine": e, "master": m} for e, m in sorted(pairs)],
            "switches": switches,
        }

    return VoiceSwitchAuditReport(
        passed=(total_switches == 0 and len(violations) == 0),
        total_voice_switches=total_switches,
        role_summary=role_summary,
        violations=violations,
    )


def audit_same_scene_timbre_continuity(
    profile: ProjectProfile,
    rendered_line_records: list[dict[str, Any]],
    max_f0_semitones: float = CONTINUITY_MAX_F0_DELTA_SEMITONES,
    max_f0_hz: float = CONTINUITY_MAX_F0_DELTA_HZ,
    max_lufs_delta_db: float = CONTINUITY_MAX_LUFS_DELTA_DB,
    max_silence_gap_sec: float = MAX_NATURAL_INTER_CLAUSE_SILENCE_SEC,
) -> SceneContinuityReport:
    """结合 ProjectProfile 校验同场景同角色相邻句基频、响度与句间停顿连贯性（解法 1 门禁）。"""
    by_id = {ln.line_id: ln for ln in profile.lines}
    enriched: list[dict[str, Any]] = []
    for rec in rendered_line_records:
        item = dict(rec)
        lid = str(item.get("line_id") or "")
        spec = by_id.get(lid)
        if spec is not None:
            item.setdefault("role", spec.role)
            if not item.get("scene_id") and not item.get("clip_path"):
                item["scene_id"] = spec.shot_group_id or spec.clip_path
            item.setdefault("start_sec", spec.start_sec)
            item.setdefault("end_sec", spec.end_sec)
        enriched.append(item)
    return audit_scene_continuity(
        enriched,
        max_f0_semitones=max_f0_semitones,
        max_f0_hz=max_f0_hz,
        max_lufs_delta_db=max_lufs_delta_db,
        max_silence_gap_sec=max_silence_gap_sec,
    )
