"""Path resolution for Chief Steward, keeping code (tools/chief_steward) strictly decoupled from runtime state (.agent-tasks/chief-steward)."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path


def _default_workspace() -> Path:
    env_ws = os.environ.get("CHIEF_STEWARD_WORKSPACE", "").strip()
    if env_ws:
        return Path(env_ws).resolve()
    # tools/chief_steward/paths.py -> repo root is 2 levels up
    return Path(__file__).resolve().parents[2]


def _default_global_root() -> Path:
    env_gl = os.environ.get("CHIEF_STEWARD_GLOBAL_ROOT", "").strip() or os.environ.get("ANTIGRAVITY_GLOBAL_ROOT", "").strip()
    if env_gl:
        return Path(env_gl).resolve()
    return (Path.home() / ".gemini" / "config").resolve()


def _default_brain_dir() -> Path:
    env_br = os.environ.get("CHIEF_STEWARD_BRAIN_DIR", "").strip()
    if env_br:
        return Path(env_br).resolve()
    return (Path.home() / ".gemini" / "antigravity" / "brain").resolve()


@dataclass(frozen=True)
class StewardPaths:
    workspace: Path
    state_dir: Path
    global_root: Path
    brain_dir: Path

    @property
    def gov_dir(self) -> Path:
        return self.workspace / "governance"

    @property
    def projects_json(self) -> Path:
        return self.state_dir / "projects.json"

    @property
    def dispatch_jsonl(self) -> Path:
        return self.state_dir / "dispatch.jsonl"

    @property
    def mailbox_jsonl(self) -> Path:
        return self.state_dir / "mailbox.jsonl"

    @property
    def dashboard_md(self) -> Path:
        return self.state_dir / "dashboard.md"

    @property
    def receipts_dir(self) -> Path:
        return self.state_dir / "receipts"

    @property
    def memory_dir(self) -> Path:
        return self.state_dir / "memory"

    @property
    def memories_jsonl(self) -> Path:
        return self.memory_dir / "memories.jsonl"

    @property
    def memory_sqlite(self) -> Path:
        return self.memory_dir / "memory.sqlite"

    @property
    def core_memory_md(self) -> Path:
        return self.memory_dir / "core_memory.md"

    @property
    def portfolio_catalog_json(self) -> Path:
        return self.state_dir / "portfolio_catalog.json"

    @property
    def board_decisions_json(self) -> Path:
        return self.state_dir / "board_decisions.json"

    @property
    def mail_watch_config_json(self) -> Path:
        return self.state_dir / "mail_watch_config.json"

    @property
    def mail_watch_state_json(self) -> Path:
        return self.state_dir / "mail_watch_state.json"

    @property
    def web_board_pid_json(self) -> Path:
        return self.state_dir / "web_board.pid.json"

    @property
    def web_board_log(self) -> Path:
        return self.state_dir / "web_board.log"


def resolve_paths(
    *,
    workspace: Path | str | None = None,
    state_dir: Path | str | None = None,
    global_root: Path | str | None = None,
    brain_dir: Path | str | None = None,
) -> StewardPaths:
    ws = Path(workspace).resolve() if workspace else _default_workspace()
    if state_dir:
        st = Path(state_dir).resolve()
    else:
        env_st = os.environ.get("CHIEF_STEWARD_STATE_DIR", "").strip()
        st = Path(env_st).resolve() if env_st else (ws / ".agent-tasks" / "chief-steward").resolve()
    gl = Path(global_root).resolve() if global_root else _default_global_root()
    br = Path(brain_dir).resolve() if brain_dir else _default_brain_dir()
    return StewardPaths(workspace=ws, state_dir=st, global_root=gl, brain_dir=br)
