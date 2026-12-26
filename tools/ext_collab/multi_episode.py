from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any, Callable

from ext_collab.autopilot_state import inspect_episode_lock, read_optional
from ext_collab.common import EpisodePaths, _validate_episode_name, resolve_episode_paths
from ext_collab.runtime_core import PILOT as _PILOT


def natural_episode_key(name: str) -> tuple:
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"(\d+)", name)
        if part
    )


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _valid_name(name: str) -> str | None:
    if not name or name.startswith((".", "_")):
        return None
    try:
        return _validate_episode_name(name)
    except (TypeError, ValueError):
        return None


def _dir_non_empty(path: Path) -> bool:
    try:
        return path.is_dir() and any(path.iterdir())
    except OSError:
        return False


def _candidate_is_episode(paths: EpisodePaths) -> bool:
    return any(
        (
            _dir_non_empty(paths.analysis_dir),
            _dir_non_empty(paths.handoff_dir),
            (paths.work_dir / "phase_checkpoint.json").is_file(),
            (paths.work_dir / "episode_director_bible.json").is_file(),
            (paths.work_dir / "asr_transcript.json").is_file(),
            _dir_non_empty(paths.delivery_dir),
        )
    )


def discover_episode_names(project_dir: Path, initial_episode: str | None = None) -> list[str]:
    project_dir = Path(project_dir)
    initial = _valid_name(initial_episode or "")
    try:
        root = project_dir.resolve()
        pilot = _PILOT.resolve()
        if root == pilot or _inside(root, pilot):
            return [initial] if initial else []
    except OSError:
        return [initial] if initial else []

    found: set[str] = set()
    if initial:
        found.add(initial)
    for parent in (project_dir / "中间文件" / "在制工作区", project_dir / "分集"):
        try:
            entries = list(parent.iterdir()) if parent.is_dir() else []
        except OSError:
            entries = []
        for entry in entries:
            name = _valid_name(entry.name)
            if not name or not entry.is_dir():
                continue
            try:
                if entry.is_symlink() and not _inside(entry, project_dir):
                    continue
                paths = resolve_episode_paths(project_dir=project_dir, episode=name)
                if paths.project_dir.resolve() != root:
                    continue
                if _candidate_is_episode(paths):
                    found.add(name)
            except (OSError, ValueError, TypeError):
                continue
    return sorted(found, key=natural_episode_key)


def _read(path: Path) -> dict[str, Any]:
    try:
        value = read_optional(path)
        return value if isinstance(value, dict) else {}
    except Exception:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}


def _truth(data: dict[str, Any], *keys: str) -> bool:
    return any(bool(data.get(key)) for key in keys)


_PIPELINE: tuple[tuple[str, str], ...] = (
    ("w2", "看片与定调"),
    ("w2_cuts", "切段物化"),
    ("w3", "镜头写词"),
    ("p1_validate", "全片校验"),
    ("p1_audit", "独立盲审"),
    ("p1_merge", "审校合流"),
    ("p1_stamp", "W4 与盖章"),
    ("p2_slot", "P2 交接"),
)
_SCOPE_RE = re.compile(r"(?:stage_a|ms_\d+)\Z")


def summarize_episode(
    ep_paths: EpisodePaths,
    *,
    active_episode: str | None,
    current_episode: str | None,
    desk_instance: Any = None,
) -> dict[str, Any]:
    busy = bool(getattr(desk_instance, "job", None)) if desk_instance is not None else False
    external_locked = False
    if not busy:
        try:
            probe = inspect_episode_lock(ep_paths.work_dir, ep_paths.handoff_dir) or {}
            external_locked = bool(probe.get("locked") and not probe.get("is_self"))
        except Exception:
            external_locked = False
    running = busy or external_locked

    checkpoint = _read(ep_paths.handoff_dir / "autopilot" / "checkpoint.json")
    steps = checkpoint.get("steps") if isinstance(checkpoint.get("steps"), dict) else {}
    repairs = checkpoint.get("repairs") if isinstance(checkpoint.get("repairs"), dict) else {}
    bible = _read(ep_paths.work_dir / "episode_director_bible.json")
    ext_state = _read(ep_paths.handoff_dir / "ext_state.json")
    w1_done = (ep_paths.analysis_dir / "phase1_colab_done.json").is_file()

    def completed(key: str) -> bool:
        entry = steps.get(key)
        return isinstance(entry, dict) and entry.get("status") == "COMPLETE"

    scopes: list[str] = []
    if isinstance(bible.get("micro_scenes"), list):
        for item in bible["micro_scenes"]:
            if not isinstance(item, dict):
                continue
            sid = item.get("micro_scene_id") or item.get("id")
            if isinstance(sid, str) and _SCOPE_RE.fullmatch(sid):
                scopes.append(sid)

    has_delivery_final = False
    try:
        if ep_paths.delivery_dir.is_dir():
            has_delivery_final = any(
                child.is_dir() and child.name.startswith("成片")
                for child in ep_paths.delivery_dir.iterdir()
            )
    except OSError:
        has_delivery_final = False
    has_classic_p1_done = (
        (ep_paths.work_dir / "prompt_visual_audit.json").is_file()
        and (ep_paths.delivery_dir / f"{ep_paths.episode}_分镜头脚本.xlsx").is_file()
    )
    p3_p4 = ext_state.get("p3_p4") if isinstance(ext_state.get("p3_p4"), dict) else {}
    phase4b = bool(p3_p4.get("phase4b_passed")) or (ep_paths.work_dir / "phase4b_done.json").is_file() or has_delivery_final

    stage_done = {key: completed(key) for key, _ in _PIPELINE}
    stage_done["w3"] = bool(scopes and all(completed(f"w3.{s}") for s in scopes)) or completed("p1_validate")
    stage_done["p1_audit"] = (
        bool(scopes and all(completed(f"p1_audit.{s}") for s in ["stage_a", *scopes]))
        or completed("p1_merge")
    )
    stage_done["p2_slot"] = completed("p1_stamp")

    if phase4b or has_classic_p1_done:
        for key, _ in _PIPELINE:
            stage_done[key] = True

    done_stages = sum(1 for key, _ in _PIPELINE if stage_done[key])
    total_stages = len(_PIPELINE)

    # Fractional progress inside the current unfinished stage (mirrors Desk/board logic).
    partial = 0.0
    if not stage_done["w2"]:
        w2_parts = [
            (name, entry)
            for name, entry in steps.items()
            if name.startswith("w2.p") and isinstance(entry, dict)
        ]
        if w2_parts:
            part_total = max(
                [len(w2_parts)]
                + [int(m.group(1)) for name, _ in w2_parts if (m := re.search(r"of(\d+)$", name))]
            )
            part_done = sum(1 for _, entry in w2_parts if entry.get("status") == "COMPLETE")
            partial = min(0.95, part_done / max(1, part_total))
    elif stage_done["w2_cuts"] and not stage_done["w3"] and scopes:
        done_w3 = sum(1 for s in scopes if completed(f"w3.{s}"))
        partial = min(0.95, done_w3 / len(scopes))
    elif stage_done["p1_validate"] and not stage_done["p1_audit"] and scopes:
        expected_audit = ["stage_a", *scopes]
        done_audit = sum(1 for s in expected_audit if completed(f"p1_audit.{s}"))
        partial = min(0.95, done_audit / len(expected_audit))

    overall_pct = 100.0 if done_stages >= total_stages else round(min(99.9, (done_stages + partial) / total_stages * 100.0), 1)

    last_stop = checkpoint.get("last_stop")
    has_stop = bool(last_stop) and not running
    last_stop_code: str | None = None
    if isinstance(last_stop, dict):
        code_val = last_stop.get("code") or last_stop.get("reason")
        last_stop_code = str(code_val) if code_val else None
    elif last_stop:
        last_stop_code = str(last_stop)

    repair_awaiting = any(
        isinstance(rec, dict) and rec.get("status") == "AWAITING_REPLY"
        for rec in repairs.values()
    )
    awaiting = bool(checkpoint.get("human_handoff") or repair_awaiting)
    try:
        read_only = ep_paths.work_dir.resolve().is_relative_to(_PILOT.resolve())
    except (OSError, ValueError, AttributeError):
        read_only = False

    if running:
        status, label = "running", "运行中"
    elif has_stop:
        status, label = "blocked", "停机告警"
    elif awaiting:
        status, label = "awaiting", "待回执"
    elif done_stages >= total_stages or stage_done["p1_stamp"]:
        status, label = "done", ("已封板" if phase4b else "P1 已完成")
    else:
        status, label = "idle", ("进行中" if (done_stages > 0 or partial > 0) else "待启动")

    current_pair = next(((k, lbl) for k, lbl in _PIPELINE if not stage_done[k]), _PIPELINE[-1])
    stage_id, stage_label = current_pair
    if phase4b:
        stage_label = "已封板交付"
    updated_at_raw = checkpoint.get("updated_at") or ext_state.get("scanned_at")
    updated_at = str(updated_at_raw) if isinstance(updated_at_raw, str) and updated_at_raw else None
    return {
        "name": ep_paths.episode,
        "work_dir": str(ep_paths.work_dir),
        "is_current": ep_paths.episode == current_episode,
        "is_active": ep_paths.episode == active_episode,
        "busy": busy,
        "external_locked": external_locked,
        "running": running,
        "has_stop": has_stop,
        "awaiting": awaiting,
        "read_only": read_only,
        "w1_ready": bool(bible or w1_done),
        "overall_pct": overall_pct,
        "done_stages": done_stages,
        "total_stages": total_stages,
        "stage_id": stage_id,
        "stage_label": stage_label,
        "status": status,
        "status_label": label,
        "last_stop_code": last_stop_code,
        "updated_at": updated_at,
    }


def list_standalone_episodes(desk: Any) -> list[dict[str, Any]]:
    paths = desk.paths
    names = discover_episode_names(paths.project_dir, paths.episode)
    result = []
    for name in names:
        try:
            ep = resolve_episode_paths(project_dir=paths.project_dir, episode=name)
            result.append(summarize_episode(ep, active_episode=paths.episode, current_episode=paths.episode, desk_instance=desk if name == paths.episode else None))
        except Exception:
            continue
    return result


class EpisodeDeskRegistry:
    def __init__(self, initial_desk: Any, desk_factory: Callable[[EpisodePaths], Any]):
        self._lock = threading.RLock()
        self._initial_desk = initial_desk
        self._desk_factory = desk_factory
        self._desks = {initial_desk.paths.episode: initial_desk}
        self._active_episode = initial_desk.paths.episode
        self.project_dir = Path(initial_desk.paths.project_dir)

    @property
    def active_episode(self) -> str:
        return self._active_episode

    @property
    def active_desk(self) -> Any:
        return self._desks[self._active_episode]

    def resolve(self, episode: str | None = None) -> Any:
        from ext_collab.ext_desk import DeskError
        if episode is None or not str(episode).strip():
            return self.active_desk
        try:
            ep = _validate_episode_name(str(episode))
        except ValueError as exc:
            raise DeskError(400, "INVALID_EPISODE", str(exc)) from exc
        with self._lock:
            if ep in self._desks:
                return self._desks[ep]
            if ep not in discover_episode_names(self.project_dir, self._initial_desk.paths.episode):
                raise DeskError(404, "EPISODE_NOT_FOUND", f"未找到剧集：{ep}")
            paths = resolve_episode_paths(project_dir=self.project_dir, episode=ep)
            if paths.project_dir.resolve() != self.project_dir.resolve():
                raise DeskError(404, "EPISODE_NOT_FOUND", f"未找到剧集：{ep}")
            desk = self._desk_factory(paths)
            self._desks[ep] = desk
            return desk

    def select(self, episode: str) -> tuple[Any, list[dict[str, Any]]]:
        if not isinstance(episode, str) or not episode.strip():
            from ext_collab.ext_desk import DeskError
            raise DeskError(400, "INVALID_EPISODE", "episode 参数不能为空")
        desk = self.resolve(episode)
        self._active_episode = desk.paths.episode
        return desk, self.list_episodes(current_episode=desk.paths.episode)

    def list_episodes(self, *, current_episode: str | None = None) -> list[dict[str, Any]]:
        names = set(discover_episode_names(self.project_dir, self._initial_desk.paths.episode)) | set(self._desks)
        result = []
        for name in sorted(names, key=natural_episode_key):
            try:
                paths = resolve_episode_paths(project_dir=self.project_dir, episode=name)
                result.append(summarize_episode(paths, active_episode=self.active_episode, current_episode=current_episode, desk_instance=self._desks.get(name)))
            except Exception:
                continue
        return result
