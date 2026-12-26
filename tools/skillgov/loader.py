"""统一加载工作区与全局 Skill-as-Code 治理配置、ADR、契约与活跃 Skill 元数据。"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml

WORKSPACE_ROOT = Path(
    os.environ.get("AGY_WORKSPACE_ROOT") or Path(__file__).resolve().parent.parent.parent
).resolve()
GLOBAL_CONFIG_ROOT = Path(
    os.environ.get("AGY_GLOBAL_CONFIG_ROOT") or (Path.home() / ".gemini" / "config")
).resolve()
GOV_DIR = WORKSPACE_ROOT / "governance"
COMPILED_DIR = GOV_DIR / ".compiled"
STATE_DIR = WORKSPACE_ROOT / "tools" / "skillgov" / ".state"

WS_SKILLS_DIR = WORKSPACE_ROOT / ".agents" / "skills"
GL_SKILLS_DIR = GLOBAL_CONFIG_ROOT / "skills"

_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---", re.S)
_TRIGGER_RE = re.compile(r"「([^」]+)」")


def norm_rel_posix(path: Path | str, root: Path = WORKSPACE_ROOT) -> str:
    p = Path(path)
    try:
        return p.resolve().relative_to(root.resolve()).as_posix()
    except Exception:
        return str(path).replace("\\", "/")


def resolve_ref_path(raw: str, workspace: Path = WORKSPACE_ROOT, global_root: Path = GLOBAL_CONFIG_ROOT) -> Path:
    """解析带 global: 前缀或工作区相对路径。"""
    s = (raw or "").strip()
    if s.startswith("global:"):
        sub = s[len("global:"):].lstrip("/\\")
        if sub.startswith(("skills/", "hooks/", "tools/", "docs/", "plugins/", "GEMINI.md")):
            return (global_root / sub).resolve()
        return (global_root / "skills" / sub).resolve()
    p = Path(s)
    if p.is_absolute():
        return p.resolve()
    return (workspace / s).resolve()


def load_yaml_file(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_policies(gov_dir: Path = GOV_DIR) -> dict[str, Any]:
    p = gov_dir / "policies.yaml"
    return load_yaml_file(p) if p.is_file() else {}


def load_registry(gov_dir: Path = GOV_DIR) -> dict[str, Any]:
    p = gov_dir / "registry.yaml"
    return load_yaml_file(p) if p.is_file() else {}


def load_adrs(gov_dir: Path = GOV_DIR) -> list[dict[str, Any]]:
    d = gov_dir / "decisions"
    if not d.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for f in sorted(d.glob("ADR-*.yaml")):
        data = load_yaml_file(f) or {}
        if isinstance(data, dict):
            data["_file"] = norm_rel_posix(f, gov_dir.parent)
            out.append(data)
    return out


def load_contracts(gov_dir: Path = GOV_DIR) -> dict[str, dict[str, Any]]:
    d = gov_dir / "contracts"
    if not d.is_dir():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for f in sorted(d.glob("*.yaml")):
        data = load_yaml_file(f) or {}
        if isinstance(data, dict):
            rel = norm_rel_posix(f, gov_dir.parent)
            data["_file"] = rel
            out[rel] = data
    return out


def resolve_policy_key(policies: dict[str, Any], dotted_key: str) -> tuple[bool, Any]:
    """按点路径（如 llm_economics.gemini_official_video.thinking_level_l1_l2_l3）查值。"""
    cur: Any = policies
    for part in dotted_key.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def discover_disk_skills(
    ws_skills: Path = WS_SKILLS_DIR,
    gl_skills: Path = GL_SKILLS_DIR,
) -> list[dict[str, Any]]:
    """扫描工作区与全局磁盘上的全部活跃 Skill 目录（含 SKILL.md 或 CARD.md）。"""
    found: list[dict[str, Any]] = []
    for scope, root in (("workspace", ws_skills), ("global", gl_skills)):
        if not root.is_dir():
            continue
        for d in sorted(root.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            entry = d / "SKILL.md" if (d / "SKILL.md").is_file() else (
                d / "CARD.md" if (d / "CARD.md").is_file() else None
            )
            if entry is None:
                continue
            txt = entry.read_text(encoding="utf-8", errors="replace")
            fm: dict[str, Any] = {}
            m = _FRONTMATTER_RE.match(txt)
            if m:
                try:
                    parsed = yaml.safe_load(m.group(1))
                    if isinstance(parsed, dict):
                        fm = parsed
                except Exception:
                    pass
            desc = str(fm.get("description", ""))
            triggers = _TRIGGER_RE.findall(desc)
            md_files = sorted(
                p for p in d.rglob("*.md")
                if ".skill_index" not in p.parts and ".venv" not in p.parts
            )
            found.append({
                "id": d.name,
                "scope": scope,
                "dir": d.resolve(),
                "entry": entry.name,
                "entry_path": entry.resolve(),
                "description": desc,
                "triggers": triggers,
                "md_count": len(md_files),
                "md_files": md_files,
                "has_index_yaml": (d / "index.yaml").is_file(),
            })
    return found


def discover_index_yamls(
    ws_skills: Path = WS_SKILLS_DIR,
    gl_skills: Path = GL_SKILLS_DIR,
) -> list[Path]:
    out: list[Path] = []
    for root in (ws_skills, gl_skills):
        if root.is_dir():
            out.extend(sorted(root.glob("*/index.yaml")))
    return out


def extract_index_triggers(index_paths: list[Path]) -> dict[str, set[str]]:
    """提取各 index.yaml 中按 pipeline 聚合的触发词集合。"""
    res: dict[str, set[str]] = {}
    for p in index_paths:
        try:
            data = load_yaml_file(p)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        owner_skill = p.parent.name
        bag = res.setdefault(owner_skill, set())
        for task in data.get("tasks") or []:
            if isinstance(task, dict):
                for t in task.get("triggers") or []:
                    if isinstance(t, str) and t.strip():
                        bag.add(t.strip())
    return res
