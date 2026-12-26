"""复刻 SOP 登记表公共读取库（单一事实源：sop/*.yaml）。

仅依赖 Python 标准库 + PyYAML；所有加载函数支持传入 sop_dir 以便单测隔离。
"""

from __future__ import annotations

import copy
import os
import warnings
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover - Colab 裸环境无 PyYAML 时走回退
    yaml = None  # type: ignore[assignment]

SOP_DIR: Path = Path(__file__).resolve().parent.parent / "sop"
DEFAULT_GLOBAL_SKILLS_DIR: Path = Path.home() / ".gemini" / "config" / "skills"
FLOW_VIDEO_FAMILIES: tuple[str, ...] = (
    "omni_12",
    "omni_11",
    "veo_lite",
    "veo_fast",
    "veo_qual",
)

_YAML_CACHE: dict[Path, tuple[int, dict[str, Any]]] = {}
_WARNED_KEYS: set[str] = set()


def warn_once(key: str, message: str) -> None:
    """同类回退警告进程内仅打一次，避免高频调用刷屏。"""
    if key in _WARNED_KEYS:
        return
    _WARNED_KEYS.add(key)
    warnings.warn(message, RuntimeWarning, stacklevel=3)


def reset_warning_cache() -> None:
    """清空一次警告去重集（供单元测试使用）。"""
    _WARNED_KEYS.clear()


def get_sop_dir(sop_dir: str | Path | None = None) -> Path:
    """解析 sop/ 目录路径（参数 > SOP_DIR > SOP_DIR_OVERRIDE > 默认相对路径）。"""
    if sop_dir is not None:
        return Path(sop_dir).resolve()
    for env_name in ("SOP_DIR", "SOP_DIR_OVERRIDE"):
        env_override = os.environ.get(env_name, "").strip()
        if env_override:
            return Path(env_override).resolve()
    return SOP_DIR


def get_workspace_root(
    sop_dir: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> Path:
    """推断业务工作区根目录（含 .agents/skills 与 AGENTS.md）。"""
    if workspace_root is not None:
        return Path(workspace_root).resolve()
    if sop_dir is None:
        env_ws = os.environ.get("SOP_WORKSPACE_ROOT", "").strip()
        if env_ws:
            return Path(env_ws).resolve()
    base = get_sop_dir(sop_dir)
    # 典型路径：<ws>/.agents/skills/video-recreation/sop
    for parent in base.parents:
        if (parent / ".agents" / "skills").is_dir():
            return parent
    return base.parents[3] if len(base.parents) >= 4 else base.parent


def _load_yaml_cached(path: Path) -> dict[str, Any]:
    if yaml is None:
        raise RuntimeError("PyYAML 未安装，无法读取 SOP YAML")
    resolved = path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"SOP YAML 不存在: {resolved}")
    mtime_ns = resolved.stat().st_mtime_ns
    cached = _YAML_CACHE.get(resolved)
    if cached is not None and cached[0] == mtime_ns:
        return copy.deepcopy(cached[1])
    raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(f"SOP YAML 顶层必须为 mapping: {resolved}")
    _YAML_CACHE[resolved] = (mtime_ns, raw)
    return copy.deepcopy(raw)


def clear_cache() -> None:
    """清空内存缓存（供测试或热重载调用）。"""
    _YAML_CACHE.clear()


def load_yaml(name: str, sop_dir: str | Path | None = None) -> dict[str, Any]:
    filename = name if name.endswith(".yaml") else f"{name}.yaml"
    return _load_yaml_cached(get_sop_dir(sop_dir) / filename)


def load_registry(sop_dir: str | Path | None = None) -> dict[str, Any]:
    return load_yaml("registry.yaml", sop_dir=sop_dir)


def load_models(sop_dir: str | Path | None = None) -> dict[str, Any]:
    return load_yaml("models.yaml", sop_dir=sop_dir)


def load_facts(sop_dir: str | Path | None = None) -> dict[str, Any]:
    return load_yaml("facts.yaml", sop_dir=sop_dir)


def load_deprecated(sop_dir: str | Path | None = None) -> dict[str, Any]:
    return load_yaml("deprecated.yaml", sop_dir=sop_dir)


def load_channels(sop_dir: str | Path | None = None) -> dict[str, Any]:
    """读取 sop/channels.yaml 三层分流矩阵；文件缺失（如单测隔离目录）时返回空 dict。"""
    path = get_sop_dir(sop_dir) / "channels.yaml"
    if not path.is_file():
        return {}
    return _load_yaml_cached(path)


def load_all(sop_dir: str | Path | None = None) -> dict[str, dict[str, Any]]:
    return {
        "registry": load_registry(sop_dir=sop_dir),
        "models": load_models(sop_dir=sop_dir),
        "facts": load_facts(sop_dir=sop_dir),
        "deprecated": load_deprecated(sop_dir=sop_dir),
    }


def get_fact(
    key: str,
    default: Any = None,
    sop_dir: str | Path | None = None,
    warn_on_fallback: bool = True,
) -> Any:
    """读取 facts.yaml 中单项常量；读取失败或键缺失时回退 default 并打告警。"""
    try:
        facts_map = load_facts(sop_dir=sop_dir).get("facts") or {}
        if key in facts_map:
            entry = facts_map[key]
            return entry["value"] if isinstance(entry, dict) and "value" in entry else entry
        if warn_on_fallback:
            warn_once(f"fact_missing:{key}", f"[sop_registry] facts.yaml 缺少键 {key!r}，回退默认值 {default!r}")
        return default
    except Exception as exc:
        if warn_on_fallback:
            warn_once("facts_yaml_load_error", f"[sop_registry] 读取 facts.yaml 失败 ({exc})，回退硬编码默认值")
        return default


def get_all_facts(sop_dir: str | Path | None = None) -> dict[str, Any]:
    facts_map = load_facts(sop_dir=sop_dir).get("facts") or {}
    return {
        k: (v["value"] if isinstance(v, dict) and "value" in v else v)
        for k, v in facts_map.items()
    }


def get_model(model_id: str, sop_dir: str | Path | None = None) -> dict[str, Any] | None:
    models = load_models(sop_dir=sop_dir).get("models") or {}
    info = models.get(model_id)
    return dict(info) if isinstance(info, dict) else None


def resolve_role(role: str, sop_dir: str | Path | None = None) -> dict[str, Any] | None:
    """将角色名（如 video.main）解析为 {role, use, fallback, model}。"""
    data = load_models(sop_dir=sop_dir)
    roles = data.get("roles") or {}
    models = data.get("models") or {}
    spec = roles.get(role)
    if not isinstance(spec, dict):
        return None
    use_id = str(spec.get("use") or "")
    return {
        "role": role,
        "use": use_id,
        "fallback": list(spec.get("fallback") or []),
        "model": dict(models[use_id]) if use_id in models and isinstance(models[use_id], dict) else None,
    }


def get_video_model_tables(sop_dir: str | Path | None = None) -> dict[str, Any]:
    """构建 Flow 视频模型路由/费用/上限/退役表（与 flow_plan_builder / v41_batch_guards 同构）。"""
    data = load_models(sop_dir=sop_dir)
    models = data.get("models") or {}
    alias_map: dict[str, str] = {}
    est_credits: dict[str, float] = {}
    max_credits: dict[str, int] = {}
    r2v_max_refs: dict[str, int] = {}
    sunset_dates: dict[str, str] = {}

    for model_id, cfg in models.items():
        if not isinstance(cfg, dict):
            continue
        if cfg.get("family") not in FLOW_VIDEO_FAMILIES:
            continue
        if cfg.get("sunset"):
            sunset_dates[model_id] = str(cfg["sunset"])
        for alias in cfg.get("aliases") or []:
            alias_map[str(alias).strip().lower()] = model_id
        if "est_credits" in cfg:
            est_credits[model_id] = float(cfg["est_credits"])
        if "default_max_credits" in cfg:
            max_credits[model_id] = int(cfg["default_max_credits"])
        if "r2v_max_refs" in cfg:
            r2v_max_refs[model_id] = int(cfg["r2v_max_refs"])

    return {
        "model_alias_map": alias_map,
        "est_credits_map": est_credits,
        "default_max_credits_map": max_credits,
        "r2v_max_refs": r2v_max_refs,
        "sunset_dates": sunset_dates,
        "flow_sunset_date": str(data.get("flow_sunset_date") or ""),
        "sunset_warn_days": int(data.get("sunset_warn_days", 7)),
        "models": models,
    }


def get_states(sop_dir: str | Path | None = None) -> list[str]:
    return [str(s) for s in (load_registry(sop_dir=sop_dir).get("states") or [])]


def get_state_order(sop_dir: str | Path | None = None) -> list[str]:
    reg = load_registry(sop_dir=sop_dir)
    order = reg.get("state_order") or reg.get("states") or []
    return [str(s) for s in order]


def get_stages(sop_dir: str | Path | None = None) -> list[dict[str, Any]]:
    return [dict(s) for s in (load_registry(sop_dir=sop_dir).get("stages") or []) if isinstance(s, dict)]


def get_skills(
    role: str | None = None,
    scope: str | None = None,
    status: str | None = None,
    sop_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    skills = load_registry(sop_dir=sop_dir).get("skills") or []
    out: list[dict[str, Any]] = []
    for sk in skills:
        if not isinstance(sk, dict):
            continue
        if role is not None and sk.get("role") != role:
            continue
        if scope is not None and sk.get("scope") != scope:
            continue
        if status is not None and sk.get("status") != status:
            continue
        out.append(dict(sk))
    return out


def get_skill(skill_id: str, sop_dir: str | Path | None = None) -> dict[str, Any] | None:
    for sk in get_skills(sop_dir=sop_dir):
        if sk.get("id") == skill_id:
            return sk
    return None


def get_extensions(sop_dir: str | Path | None = None) -> list[dict[str, Any]]:
    return get_skills(role="extension", status="active", sop_dir=sop_dir)


def resolve_skill_path(
    skill: dict[str, Any],
    workspace_root: str | Path | None = None,
    global_skills_dir: str | Path | None = None,
) -> Path:
    raw_path = str(skill.get("path") or "").strip()
    if raw_path.startswith("global:"):
        g_dir = Path(global_skills_dir) if global_skills_dir is not None else DEFAULT_GLOBAL_SKILLS_DIR
        return (g_dir / raw_path[len("global:"):].lstrip("/\\")).resolve()
    ws = get_workspace_root(workspace_root=workspace_root)
    return (ws / raw_path).resolve()


def evaluate_extensions(
    current_state: str,
    proj_root: str | Path | None,
    ep_name: str,
    sop_dir: str | Path | None = None,
    only_pending: bool = False,
) -> list[dict[str, Any]]:
    """按 registry.yaml 评估当前主状态窗口内挂接的 extension 完成状态（供 P2/P4 状态机复用）。"""
    order = get_state_order(sop_dir=sop_dir)
    if current_state not in order:
        return []
    cur_idx = order.index(current_state)
    root = Path(proj_root) if proj_root is not None else None
    results: list[dict[str, Any]] = []

    for ext in get_extensions(sop_dir=sop_dir):
        ins = ext.get("insert") or {}
        after_s = str(ins.get("after") or "")
        before_s = str(ins.get("before") or "")
        if after_s not in order:
            continue
        after_idx = order.index(after_s)
        before_idx = order.index(before_s) if before_s in order else len(order)
        if not (after_idx < cur_idx <= before_idx):
            continue
        done_specs = [str(p).replace("{ep}", ep_name) for p in (ext.get("done_when") or [])]
        missing: list[str] = []
        if root is None:
            missing = list(done_specs)
        else:
            for rel in done_specs:
                matches = list(root.glob(rel)) if any(ch in rel for ch in "*?[") else ([root / rel] if (root / rel).exists() else [])
                if not any(m.exists() and (m.is_dir() or m.stat().st_size > 0) for m in matches):
                    missing.append(rel)
        is_done = len(missing) == 0
        if only_pending and is_done:
            continue
        skill_id = str(ext.get("id") or "")
        results.append({
            "skill_id": skill_id,
            "ext_state": f"EXT_{skill_id.upper().replace('-', '_')}",
            "optional": bool(ins.get("optional", True)),
            "parallel_with": ins.get("parallel_with"),
            "after": after_s,
            "before": before_s or None,
            "done": is_done,
            "missing_files": missing,
            "triggers": list(ext.get("triggers") or []),
        })
    return results


def get_video_model_tables_safe(
    defaults: dict[str, Any],
    sop_dir: str | Path | None = None,
) -> dict[str, Any]:
    """安全读取 Flow 视频模型路由/费用/上限表；YAML 缺失或异常时仅告警一次并回退 defaults。"""
    try:
        tables = get_video_model_tables(sop_dir=sop_dir)
        if not tables.get("model_alias_map"):
            raise ValueError("models.yaml 未定义 Flow 视频模型别名")
        return tables
    except Exception as exc:
        warn_once("models_yaml_video_tables", f"[sop_registry] 读取 models.yaml 失败 ({exc})，回退硬编码模型表")
        return copy.deepcopy(defaults)


def get_flow_guard_rules_safe(
    defaults: dict[str, Any],
    sop_dir: str | Path | None = None,
) -> dict[str, Any]:
    """安全读取 Flow 门禁规则（家族匹配正则、退役日期、时长与参考图上限）；失败仅告警一次并回退。"""
    try:
        data = load_models(sop_dir=sop_dir)
        models = data.get("models") or {}
        if not isinstance(models, dict) or not models:
            raise ValueError("models.yaml models 为空")

        family_patterns: dict[str, list[str]] = {}
        family_sunset: dict[str, str] = {}
        seedance_keywords: list[str] = []
        durations: dict[str, Any] = copy.deepcopy(defaults.get("durations") or {})

        for _mid, cfg in models.items():
            if not isinstance(cfg, dict):
                continue
            fam = str(cfg.get("family") or "").strip()
            if not fam:
                continue
            pats = cfg.get("match_patterns")
            if isinstance(pats, list) and pats:
                family_patterns[fam] = [str(p) for p in pats]
            if cfg.get("sunset"):
                family_sunset[fam] = str(cfg["sunset"]).strip()
            if fam == "seedance" and isinstance(cfg.get("keywords"), list) and cfg["keywords"]:
                seedance_keywords = [str(k).strip().lower() for k in cfg["keywords"] if str(k).strip()]
            durs = cfg.get("durations_s")
            if fam == "omni_12" and isinstance(durs, dict):
                ext = cfg.get("extend_increment_s") or {}
                durations["omni_12"] = {
                    "min": float(durs.get("min", 3.0)),
                    "max_free": float(durs.get("max_free", 10.0)),
                    "max_paid": float(durs.get("max_paid", 15.0)),
                    "extend_min": float(ext.get("min", 3.0)),
                    "extend_max": float(ext.get("max", ext.get("max_paid", 10.0))),
                }
            elif fam in ("omni_11", "veo_qual", "veo_fast", "veo_lite") and isinstance(durs, list) and durs:
                durations[fam] = tuple(float(v) for v in durs)
            if fam in ("veo_lite", "veo_fast"):
                if "ingredients_max_refs_8s" in cfg:
                    durations["veo_ingredients_max_refs_8s"] = int(cfg["ingredients_max_refs_8s"])
                if isinstance(cfg.get("ingredients_forbidden_durations"), list):
                    durations["veo_ingredients_forbidden_durations"] = tuple(
                        float(v) for v in cfg["ingredients_forbidden_durations"]
                    )
            if fam == "veo_qual":
                if "forbid_ingredients" in cfg:
                    durations["veo_qual_forbid_ingredients"] = bool(cfg["forbid_ingredients"])
                if "forbid_char_card" in cfg:
                    durations["veo_qual_forbid_char_card"] = bool(cfg["forbid_char_card"])
                if "forbid_multi_shot" in cfg:
                    durations["veo_qual_forbid_multi_shot"] = bool(cfg["forbid_multi_shot"])

        merged_patterns = copy.deepcopy(defaults.get("family_patterns") or {})
        merged_patterns.update(family_patterns)
        return {
            "flow_sunset_date": str(data.get("flow_sunset_date") or defaults.get("flow_sunset_date") or ""),
            "family_sunset": family_sunset,
            "family_patterns": merged_patterns,
            "seedance_keywords": seedance_keywords or list(defaults.get("seedance_keywords") or []),
            "durations": durations,
        }
    except Exception as exc:
        warn_once("models_yaml_guard_rules", f"[sop_registry] 读取 models.yaml 门禁规则失败 ({exc})，回退硬编码规则")
        return copy.deepcopy(defaults)


def get_sop_version(sop_dir: str | Path | None = None, default: str = "4.7") -> str:
    """统一从 sop/facts.yaml 读取当前 SOP 版本号（唯一事实源），缺失时回退 registry.yaml 或 default。"""
    try:
        fdata = load_facts(sop_dir=sop_dir)
        ver = str(fdata.get("sop_version") or "").strip()
        if ver:
            return ver
    except Exception:
        pass
    try:
        rdata = load_registry(sop_dir=sop_dir)
        ver = str(rdata.get("sop_version") or "").strip()
        if ver:
            return ver
    except Exception:
        pass
    return default


def get_release_dir_name(sop_version: str | None = None, sop_dir: str | Path | None = None) -> str:
    """按版本号推导发布快照目录名（如 4.8 -> antigravity-skills-v48）。"""
    ver = (sop_version or get_sop_version(sop_dir=sop_dir)).strip().lstrip("vV")
    compact = ver.replace(".", "")
    return f"antigravity-skills-v{compact}"


def evaluate_extensions_safe(
    current_state: str,
    proj_root: str | Path | None,
    ep_name: str,
    sop_dir: str | Path | None = None,
    only_pending: bool = True,
) -> list[dict[str, Any]]:
    """安全评估当前主状态挂接的待办 extension 提示（默认仅提示未完成项，补齐 done_when 后提示消失）。"""
    try:
        return evaluate_extensions(current_state, proj_root, ep_name, sop_dir=sop_dir, only_pending=only_pending)
    except Exception as exc:
        warn_once("registry_yaml_extensions", f"[sop_registry] 读取 registry.yaml 扩展插槽失败 ({exc})，跳过 extension 提示")
        return []
