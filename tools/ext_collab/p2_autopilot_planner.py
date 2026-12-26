"""Offline P2 project sizing and assignment validation. Planning has no network side effects."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import json
from pathlib import Path

if __package__:
    from .p2_flow_daemon_mgr import read_account_states, restricted
else:
    from p2_flow_daemon_mgr import read_account_states, restricted


def _id(value):
    if not isinstance(value, str) or not value.strip() or value.strip() != value:
        raise ValueError("单元和项目标识须为非空字符串")
    return value


def _count(value, label, minimum=0):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{label}须为大于等于{minimum}的整数")
    return value


def _segment(unit):
    return str(unit.get("segment_id") or unit.get("seg_id") or unit.get("segment") or unit["unit_id"])


def _refs(unit):
    refs = unit.get("refs") or unit.get("reference_images") or unit.get("image_refs") or []
    if not isinstance(refs, (list, tuple)):
        raise ValueError("参考图须为数组")
    return {str(r) for r in [unit.get("scene_ref"), *refs] if r}


def _cost(unit):
    return max(4, _count(unit.get("estimated_tiles", 4), "单镜预计 tiles", 1))


@dataclass
class _Project:
    profile: str
    project_id: str | None = None
    work_dir: str | None = None
    peak_tiles: int = 0
    segments: set = field(default_factory=set)
    refs: set = field(default_factory=set)
    units: list = field(default_factory=list)

    def fits(self, unit, cap, tile_limit):
        return (len(self.segments | {_segment(unit)}) <= cap
                and self.peak_tiles + _cost(unit) <= tile_limit)

    def add(self, unit, cap, tile_limit):
        if not self.fits(unit, cap, tile_limit):
            raise ValueError("项目超过分段或 tiles 硬上限")
        self.units.append(unit["unit_id"])
        self.segments.add(_segment(unit))
        self.peak_tiles += _cost(unit)
        self.refs.update(_refs(unit))

    def record(self):
        return {
            "profile": self.profile, "project_id": self.project_id, "work_dir": self.work_dir,
            "units": list(self.units), "segment_count": len(self.segments), "peak_tiles": self.peak_tiles,
        }


def load_existing_projects(paths):
    """Read actual project snapshots in the current episode. Never infer ownership by folder name."""
    root = Path(paths.batches_dir).resolve()
    result = []
    for file in sorted(root.rglob("flow_image_state.json")):
        if not file.resolve().is_relative_to(root):
            raise ValueError("Flow 状态文件越出本集")
        state = json.loads(file.read_text(encoding="utf-8-sig"))
        pid = state.get("flow_project_id")
        if not pid:
            continue
        jobs = {i: j for i, j in state.get("jobs", {}).items() if j.get("project_id") == pid}
        profiles = {j["profile"] for j in jobs.values() if j.get("profile")}
        direct = state.get("flow_profile") or state.get("profile")
        if direct:
            profiles.add(direct)
        if len(profiles) != 1 or state.get("flow_project_tiles") is None:
            continue
        result.append({
            "profile": profiles.pop(), "project_id": pid, "work_dir": str(file.parent),
            "units": list(jobs), "project_tiles_snapshot": state["flow_project_tiles"],
        })
    return result


def build_autopilot_plan(units, *, account_states, existing_states, account_assignments=None,
                         golden_segs_per_project=6, hard_max_segs=7, max_tiles=80):
    for value in (golden_segs_per_project, hard_max_segs, max_tiles):
        _count(value, "容量", 1)
    if not (golden_segs_per_project <= hard_max_segs <= 7 and max_tiles <= 80):
        raise ValueError("容量设置超过 7 段或 80 tiles 硬上限")
    by_id = {}
    for unit in units:
        uid = _id(unit.get("unit_id"))
        if uid in by_id:
            raise ValueError(f"重复单元 {uid}")
        if _cost(unit) > max_tiles:
            raise ValueError(f"{uid} 单镜超出项目容量")
        by_id[uid] = unit

    available = {p for p, a in account_states.items()
                 if a.get("status") in {"healthy", "cooldown"} and not restricted(a)}
    paused = any(restricted(a) for a in account_states.values())
    known = {}
    owners = {}
    rows = existing_states.values() if isinstance(existing_states, dict) else existing_states
    for row in rows:
        profile = row.get("profile") or row.get("flow_profile")
        pid = row.get("project_id") or row.get("flow_project_id")
        if not profile or not pid:
            continue
        tiles = row.get("project_tiles_snapshot", row.get("flow_project_tiles"))
        if tiles is None:
            continue
        tiles = _count(tiles, "项目 tiles 快照")
        # A project belongs to exactly one profile, even across multiple work folders.
        project = known.setdefault(pid, _Project(profile, pid, row.get("work_dir")))
        if project.profile != profile:
            raise ValueError("项目出现多个归属账号")
        project.peak_tiles = max(tiles, project.peak_tiles)
        for uid in row.get("units", []):
            _id(uid)
            if owners.setdefault(uid, pid) != pid:
                raise ValueError(f"{uid} 的项目归属有冲突")
            project.segments.add(_segment(by_id.get(uid, {"unit_id": uid})))
        project.refs.update(_refs(row))

    blocked = []
    planned = list(known.values())
    if account_assignments is not None:
        if not isinstance(account_assignments, dict):
            raise ValueError("account_assignments 必须为映射")
        assigned = set()
        for profile, slices in account_assignments.items():
            if profile not in available:
                raise ValueError("显式分配使用了未启用或熔断的账号")
            if not isinstance(slices, list):
                raise ValueError("账号分片须为数组")
            for spec in slices:
                if not isinstance(spec, dict) or not isinstance(spec.get("units"), list) or not spec["units"]:
                    raise ValueError("每个分片须包含非空 units 数组")
                pid = spec.get("project_id")
                if pid:
                    project = known.get(pid)
                    if project is None or project.profile != profile:
                        raise ValueError("显式项目缺少同号容量快照")
                    if spec.get("work_dir") and project.work_dir and spec["work_dir"] != project.work_dir:
                        raise ValueError("显式 work_dir 与已知项目不一致")
                else:
                    project = _Project(profile, work_dir=spec.get("work_dir"))
                    planned.append(project)
                if spec.get("work_dir"):
                    project.work_dir = spec["work_dir"]
                for uid in spec["units"]:
                    _id(uid)
                    if uid not in by_id or uid in assigned:
                        raise ValueError(f"未知或重复分配的单元 {uid}")
                    if uid in owners and owners[uid] != pid:
                        raise ValueError(f"{uid} 已绑定其他项目")
                    project.add(by_id[uid], hard_max_segs, max_tiles)
                    assigned.add(uid)
        if assigned != set(by_id):
            raise ValueError("显式分配须完整覆盖本次单元")
    elif paused or not available:
        blocked = list(by_id)
    else:
        cold = []
        load = Counter()
        for uid, unit in by_id.items():
            pid = owners.get(uid)
            if not pid:
                cold.append(unit)
                continue
            project = known[pid]
            if project.profile not in available or not project.fits(unit, hard_max_segs, max_tiles):
                blocked.append(uid)
                continue
            project.add(unit, hard_max_segs, max_tiles)
            load[project.profile] += 1
        frequency = Counter(ref for unit in cold for ref in _refs(unit))
        def cluster_key(unit):
            shared = sorted(ref for ref in _refs(unit) if frequency[ref] > 1)
            return (str(unit.get("scene_ref") or ""), shared, _segment(unit))

        for unit in sorted(cold, key=cluster_key):
            refs = _refs(unit)
            candidates = [pr for pr in planned
                          if pr.profile in available and pr.fits(unit, golden_segs_per_project, max_tiles)]
            if candidates:
                project = min(candidates, key=lambda pr: (
                    pr.project_id is None, -len(pr.refs & refs), load[pr.profile], pr.profile))
            else:
                profile = min(available, key=lambda name: (
                    float(account_states[name].get("next_ready_sec") or 0), load[name], name))
                project = _Project(profile)
                planned.append(project)
            project.add(unit, hard_max_segs, max_tiles)
            load[project.profile] += 1

    projects = [pr.record() for pr in planned if pr.units]
    assignments = defaultdict(list)
    for project in projects:
        assignments[project["profile"]].append(
            {name: project[name] for name in ("project_id", "work_dir", "units")})
    return {"projects": projects, "account_assignments": dict(assignments),
            "submission_paused": paused or not available, "blocked_units": blocked}
