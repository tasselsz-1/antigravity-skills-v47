#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google Flow 0 积分默认 4x / 纯 1K 生图适配器、静态校验与 Stage 2A 规则门禁 (flow_image_adapters.py)
- 通用清单适配器: image_jobs.json
- 视频复刻 P2 适配器: 生成批次/批次XX/jobs.json -> batch_ops.py save-unit
- AI 动漫 S2/S3 适配器: prompts/*.txt (CUT 分隔线剥离 + episode.json 挂图 + to-gray)
- Stage 2A 零成本规则门禁: 文件尺寸 + Same Image Bug 像素相似度拦截
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tomllib
import urllib.parse
from pathlib import Path
from typing import Any

from flow_traffic_guard import (
    MEDIA_ID_RE,
    MEDIA_UUID_RE,
    count_local_upload_refs,
    image_quota_pool,
    image_ref_cap,
    is_media_uuid,
    load_json_safe,
    normalize_image_model,
)

ALLOWED_ASPECTS = {"16:9", "9:16", "1:1", "4:3", "3:4"}
ALLOWED_FALLBACKS = {"strict", "auto", "downgrade_to_nano2"}
ALLOWED_PRIORITIES = {"hero", "normal"}
ALLOWED_SCALES = {"", "2k", "4k"}
HERO_UNIT_RE = re.compile(r"^(?:stage_a|char|role|ref|hero|设定|角色|母图)", re.IGNORECASE)
CUT_LINE_RE = re.compile(r"^[\s—\-=_]{4,}.*?(?:以下整段复制|CUT).*?[\s—\-=_]{4,}$", re.IGNORECASE)
META_RATIO_RE = re.compile(r"比例\s*([0-9]+:[0-9]+)")
META_SAVE_RE = re.compile(r"(?:落盘存为|下载存成)\s*([^\s｜|】]+)")
STORYBOARD_RE = re.compile(r"(?:1_)?故事板[_-]?([sS]\d+)", re.IGNORECASE)
SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}", re.IGNORECASE)
FLOW_ENTITY_ID_RE = re.compile(r"^[A-Za-z0-9\-]{1,128}$")
# 与 gflow_cli/services/mentions.py:170 完全对齐：跳过 @@ 转义，要求 (?<!\w)@，遇到 .!?,;:\n@ 终止
_SDK_MENTION_RE = re.compile(r"@@|(?<!\w)@([^.!?,;:\n@]*)")
PROMPT_MENTION_RE = _SDK_MENTION_RE
_ROLE_PREFIX_RE = re.compile(r"^(?:角色\d+[_-]?|人物\d+[_-]?|role[_-]?|char(?:acter)?[_-]?)", re.IGNORECASE)
_PORTRAIT_DIR_NAMES = {
    "人物", "角色", "肖像", "角色卡", "人物卡",
    "characters", "character", "portraits", "portrait", "avatars", "avatar", "roles",
}
_NON_PORTRAIT_DIR_NAMES = {
    "场景", "背景", "服装", "新服装", "姿势", "道具", "分镜", "关键帧", "首尾帧", "首尾及关键帧", "故事板",
    "scenes", "scene", "backgrounds", "background", "bg", "outfits", "outfit", "costumes", "costume",
    "poses", "pose", "props", "prop", "keyframes", "keyframe", "frames", "frame", "shots", "shot",
    "storyboards", "storyboard",
}
_PORTRAIT_STEM_KEYWORDS = (
    "肖像", "正面", "头像", "主图", "主体", "立绘", "三视图", "设定", "人物卡", "角色卡",
    "portrait", "headshot", "avatar", "sheet", "turnaround", "character_ref", "char_ref",
    "subject", "fullbody", "full_body", "body",
)
_NON_PORTRAIT_STEM_KEYWORDS = (
    "首帧", "尾帧", "关键帧", "分镜", "故事板", "场景", "道具", "服装", "新服装", "姿势",
    "scene", "storyboard", "keyframe", "frame", "shot", "segment",
    "pose", "outfit", "costume", "props", "prop", "background", "bg",
)


def _norm_path_key(path_str: str) -> str:
    return os.path.normcase(os.path.normpath(str(path_str)))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def cached_sha256_file(path_str: str | Path, sha_cache: dict[Any, str] | None = None) -> str:
    """按 (规范路径, mtime_ns, size) 缓存文件 SHA-256，文件内容变更时自动失效。"""
    p = Path(path_str)
    try:
        st = p.stat()
    except OSError:
        return ""
    if not p.is_file():
        return ""
    key = (_norm_path_key(str(p)), int(st.st_mtime_ns), int(st.st_size))
    if sha_cache is not None and key in sha_cache:
        return sha_cache[key]
    try:
        digest = sha256_file(p).lower()
    except OSError:
        return ""
    if sha_cache is not None:
        sha_cache[key] = digest
    return digest


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_entity_names(raw_names: Any) -> list[str]:
    """保留 reference_entity_names 的位置对齐（绝不压缩中间空位，仅裁剪末尾多余空串）。"""
    if not raw_names:
        return []
    out = [str(x or "").strip() for x in raw_names]
    while out and not out[-1]:
        out.pop()
    return out


def _resolve_ref_path(raw: str, base_dirs: list[Path]) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    p = Path(s)
    if p.is_absolute():
        return str(p.resolve()) if p.exists() else s
    # UUID 或已上传媒体 ID 原样保留
    if is_media_uuid(s):
        return s
    for base in base_dirs:
        cand = (base / s).resolve()
        if cand.is_file():
            return str(cand)
    if p.is_file():
        return str(p.resolve())
    return str((base_dirs[0] / s).resolve()) if base_dirs else s


def load_generic_jobs(
    jobs_json: Path,
    out_dir: Path,
    default_model: str = "nano3",
    default_aspect: str = "16:9",
    default_fallback: str = "strict",
    default_count: int = 4,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    src = Path(jobs_json).resolve()
    raw = load_json_safe(src, default=None)
    if raw is None:
        raise FileNotFoundError(f"未找到通用生图清单: {src}")
    meta_top: dict[str, Any] = {}
    if isinstance(raw, dict):
        items = raw.get("jobs") or []
        meta_top = {k: v for k, v in raw.items() if k != "jobs"}
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError("image_jobs.json 必须为对象（含 jobs 列表）或数组")

    out_root = Path(out_dir).resolve()
    jobs: list[dict[str, Any]] = []
    for idx, it in enumerate(items, start=1):
        if not isinstance(it, dict):
            raise ValueError(f"第 {idx} 条任务格式错误（需为 JSON 对象）")
        jid = str(it.get("job_id") or it.get("unit") or it.get("id") or f"img_{idx:03d}").strip()
        prompt = str(it.get("prompt") or "").strip()
        if not prompt and it.get("prompt_file"):
            pf = Path(_resolve_ref_path(str(it["prompt_file"]), [src.parent]))
            prompt = pf.read_text(encoding="utf-8-sig").strip()
        refs_raw = it.get("reference_images") or it.get("refs") or []
        refs = [_resolve_ref_path(r, [src.parent, out_root]) for r in refs_raw if str(r).strip()]
        out_raw = str(it.get("out_file") or "").strip()
        out_file = Path(_resolve_ref_path(out_raw, [out_root, src.parent])) if out_raw else (out_root / f"{jid}.png")
        jobs.append({
            "job_id": jid,
            "prompt": prompt,
            "model": str(it.get("model") or meta_top.get("default_model") or default_model),
            "thinking_level": str(it.get("thinking_level") or meta_top.get("thinking_level") or ""),
            "aspect": str(it.get("aspect") or it.get("aspect_ratio") or meta_top.get("default_aspect") or default_aspect),
            "count": int(it.get("count") if it.get("count") is not None else meta_top.get("default_count", default_count)),
            "_explicit_count": it.get("count") is not None,
            "refs": refs,
            "reference_entities": [str(x).strip() for x in (it.get("reference_entities") or []) if str(x).strip()],
            "reference_entity_names": normalize_entity_names(it.get("reference_entity_names") or []),
            "out_file": str(out_file),
            "priority": str(it.get("priority") or meta_top.get("default_priority") or "normal").strip().lower(),
            "fallback_policy": str(it.get("fallback_policy") or meta_top.get("fallback_policy") or default_fallback),
            "upscale_scale": str(it.get("upscale_scale") or meta_top.get("upscale_scale") or "").lower(),
            "adapter": "generic",
            "meta": {"source_json": str(src)},
        })
    return jobs, meta_top


def load_p2_jobs(
    jobs_json: Path,
    default_model: str = "nano3",
    default_fallback: str = "strict",
    default_count: int = 4,
    project_root: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """适配器：视频复刻 V4.7 P2 生成批次/批次XX/jobs.json"""
    src = Path(jobs_json).resolve()
    raw = load_json_safe(src, default=None)
    if not isinstance(raw, dict) or not isinstance(raw.get("jobs"), list):
        raise ValueError(f"非法复刻 P2 jobs.json: {src}")
    batch_dir = src.parent
    project_bases = [batch_dir, *list(batch_dir.parents)[:6]]
    marked_roots = [p for p in project_bases if (p / "分集").is_dir() and (p / "中间文件").is_dir()]
    explicit = [Path(project_root).resolve()] if project_root is not None else []
    ref_bases = list(dict.fromkeys([*explicit, *marked_roots, *project_bases]))
    batch_aspect = str(raw.get("aspect_ratio") or "16:9")

    jobs: list[dict[str, Any]] = []
    for it in raw["jobs"]:
        unit = str(it.get("unit") or it.get("unit_id") or "").strip()
        pf = Path(_resolve_ref_path(str(it.get("prompt_file") or ""), project_bases))
        prompt = pf.read_text(encoding="utf-8-sig").strip() if pf.is_file() else ""
        refs_raw = it.get("reference_images") or it.get("refs") or []
        refs = [_resolve_ref_path(r, ref_bases) for r in refs_raw if str(r).strip()]
        out_dir = Path(_resolve_ref_path(str(it.get("output_dir") or unit), [batch_dir, *project_bases]))
        attempt = str(it.get("attempt") or "初始").strip()
        tmp_png = out_dir / f".flow_raw_{attempt}.png"
        jobs.append({
            "job_id": unit,
            "prompt": prompt,
            "model": str(it.get("flow_model") or default_model),
            "thinking_level": str(it.get("thinking_level") or raw.get("thinking_level") or ""),
            "aspect": str(it.get("aspect_ratio") or batch_aspect),
            "count": int(it.get("count") if it.get("count") is not None else default_count),
            "_explicit_count": it.get("count") is not None,
            "refs": refs,
            "reference_entities": [str(x).strip() for x in (it.get("reference_entities") or []) if str(x).strip()],
            "reference_entity_names": normalize_entity_names(it.get("reference_entity_names") or []),
            "out_file": str(tmp_png),
            "priority": str(it.get("priority") or ("hero" if HERO_UNIT_RE.search(unit) else "normal")).strip().lower(),
            "fallback_policy": str(it.get("fallback_policy") or default_fallback),
            "upscale_scale": str(it.get("upscale_scale") or "").lower(),
            "adapter": "video-recreation-p2",
            "meta": {
                "jobs_file": str(src),
                "unit": unit,
                "attempt": attempt,
                "output_dir": str(out_dir),
                "target_path": str(it.get("target_path") or ""),
            },
        })
    p2_meta: dict[str, Any] = {
        "batch_id": raw.get("batch_id", ""),
        "wave": raw.get("wave", ""),
        "project_id": raw.get("project_id", ""),
    }
    for ck in ("characters", "character_entities", "character_registry"):
        if raw.get(ck):
            p2_meta[ck] = raw[ck]
    return jobs, p2_meta


def _extract_anime_prompt(txt_path: Path) -> tuple[str, str, str]:
    lines = txt_path.read_text(encoding="utf-8-sig").splitlines()
    header = lines[0] if lines else ""
    m_ratio = META_RATIO_RE.search(header)
    m_save = META_SAVE_RE.search(header)
    ratio = m_ratio.group(1) if m_ratio else ""
    save_rel = m_save.group(1) if m_save else ""
    cut_idx = -1
    for i, ln in enumerate(lines[:12]):
        if CUT_LINE_RE.match(ln.strip()):
            cut_idx = i
            break
    body = "\n".join(lines[cut_idx + 1 :] if cut_idx >= 0 else lines).strip()
    return body, ratio, save_rel


def load_anime_jobs(
    source_dir: Path,
    default_model: str = "nano3",
    default_aspect: str = "16:9",
    default_fallback: str = "strict",
    default_count: int = 4,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """适配器：AI 动漫 S2 设定图 / S3 故事板 prompts/*.txt"""
    root = Path(source_dir).resolve()
    prompts_dir = root / "prompts" if (root / "prompts").is_dir() else root
    ep_json = load_json_safe(root / "episode.json", default={}) or {}
    series_root = root.parent if (root.parent / "series.json").is_file() else root
    series_json = load_json_safe(series_root / "series.json", default={}) or {}
    seg_map: dict[str, dict[str, Any]] = {}
    for seg in (ep_json.get("segments") or []):
        sid = str(seg.get("id") or seg.get("segment_id") or "").upper()
        if sid:
            seg_map[sid] = seg

    candidates = sorted(
        p for p in prompts_dir.glob("*.txt")
        if any(p.name.startswith(pref) for pref in ("设定_", "场景_", "1_故事板_", "故事板单格_"))
    )
    jobs: list[dict[str, Any]] = []
    for p in candidates:
        body, ratio, save_rel = _extract_anime_prompt(p)
        is_sb = bool(STORYBOARD_RE.search(p.stem)) or p.stem.startswith("故事板")
        seg = {}
        refs: list[str] = []
        if is_sb:
            m_sb = STORYBOARD_RE.search(p.stem)
            seg = seg_map.get(m_sb.group(1).upper(), {}) if m_sb else {}
            if seg:
                for key in ("storyboard_refs", "refs", "ref_images"):
                    for r in (seg.get(key) or []):
                        refs.append(_resolve_ref_path(str(r), [root, series_root]))
        if save_rel:
            out_file = (series_root / save_rel).resolve() if not is_sb else (root / save_rel).resolve()
        else:
            out_file = (root / "storyboards" / f"{p.stem.replace('1_', '')}.png") if is_sb else (series_root / "refs" / f"{p.stem}.png")
        aspect = ratio or str(ep_json.get("aspect_ratio") or series_json.get("aspect_ratio") or default_aspect)
        jobs.append({
            "job_id": p.stem,
            "prompt": body,
            "model": default_model,
            "thinking_level": str(seg.get("thinking_level") or ep_json.get("thinking_level") or series_json.get("thinking_level") or ""),
            "aspect": aspect,
            "count": int(default_count),
            "_explicit_count": False,
            "refs": refs,
            "reference_entities": [],
            "reference_entity_names": [],
            "out_file": str(out_file),
            "priority": "normal" if is_sb else "hero",
            "fallback_policy": default_fallback,
            "upscale_scale": "",
            "adapter": "anime-prompts",
            "meta": {
                "prompt_file": str(p),
                "is_storyboard": is_sb,
                "series_root": str(series_root),
                "episode_root": str(root),
            },
        })
    return jobs, {"source_dir": str(root), "count": len(jobs), "project_id": ep_json.get("project_id") or series_json.get("project_id", "")}


def _default_gflow_home() -> Path:
    env_home = os.environ.get("GFLOW_CLI_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        return base / "ffroliva" / "gflow-cli"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "ffroliva" / "gflow-cli"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
    return base / "ffroliva" / "gflow-cli"


def resolve_effective_gflow_profile(explicit: str = "") -> str:
    """按 gflow_cli/profile_store.py 优先级解析有效 profile（CLI > GFLOW_CLI_PROFILE > config.toml > 单一 profile_* 目录）。"""
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    env_p = os.environ.get("GFLOW_CLI_PROFILE", "").strip()
    if env_p:
        return env_p
    home = _default_gflow_home()
    cfg = home / "config.toml"
    if cfg.is_file():
        try:
            with cfg.open("rb") as fh:
                parsed = tomllib.load(fh)
            val = parsed.get("default_profile")
            if isinstance(val, str) and val.strip():
                return val.strip()
        except (OSError, tomllib.TOMLDecodeError):
            pass
    if home.is_dir():
        try:
            found = [
                e.name[len("profile_"):]
                for e in sorted(home.iterdir())
                if e.is_dir() and e.name.startswith("profile_") and e.name[len("profile_"):]
            ]
            if len(found) == 1:
                return found[0]
        except OSError:
            pass
    return ""


def _sqlite_readonly_uri(db_path: Path) -> str:
    """构造兼容 Windows 盘符、中文、空格、#/%/? 特殊字符与 UNC 路径的 SQLite 只读 URI。"""
    raw_str = str(db_path)
    if sys.platform == "win32" and (raw_str.startswith("\\\\") or raw_str.startswith("//")):
        trimmed = raw_str.replace("\\", "/").lstrip("/")
        encoded = urllib.parse.quote(trimmed, safe="/")
        return f"file:////{encoded}?mode=ro"
    posix = db_path.as_posix()
    if posix.startswith("/"):
        encoded = urllib.parse.quote(posix, safe="/")
        return f"file:{encoded}?mode=ro"
    encoded = urllib.parse.quote(posix, safe="/:")
    return f"file:///{encoded}?mode=ro"


def validate_explicit_gflow_db(explicit: str | Path | None) -> tuple[bool, str]:
    """校验显式传入或从 plan 继承的 gflow.db 路径是否存在且为可读合法 SQLite 媒体库。"""
    if explicit is None or not str(explicit).strip():
        return True, ""
    raw = str(explicit).strip()
    if raw.lower() in {"none", "off", "disable", "disabled"}:
        return True, ""
    cand = Path(raw).expanduser()
    if not cand.is_file():
        return False, f"显式指定的 gflow.db 不存在: {cand}"
    uri = _sqlite_readonly_uri(cand.resolve())
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            tables = {
                str(r[0]).lower()
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                if r and r[0]
            }
    except (sqlite3.Error, OSError) as exc:
        return False, f"显式指定的 gflow.db 无法读取或已损坏 ({cand}): {exc}"
    if not {"assets", "local_files"} <= tables:
        return False, f"显式指定的 gflow.db 缺少 assets/local_files 表: {cand}"
    return True, ""


def resolve_gflow_db_path(explicit: str | Path | None = None) -> Path | None:
    """只读定位本地 gflow.db；绝不创建文件，传 'none'/'off' 时禁用。"""
    if explicit is not None and str(explicit).strip():
        raw = str(explicit).strip()
        if raw.lower() in {"none", "off", "disable", "disabled"}:
            return None
        cand = Path(raw).expanduser()
        return cand.resolve() if cand.is_file() else None
    for env_key in ("GFLOW_CLI_DB_PATH", "GFLOW_DB_PATH"):
        env_raw = os.environ.get(env_key, "").strip()
        if env_raw:
            if env_raw.lower() in {"none", "off", "disable", "disabled"}:
                return None
            cand = Path(env_raw).expanduser()
            return cand.resolve() if cand.is_file() else None
    cand = _default_gflow_home() / "gflow.db"
    try:
        return cand.resolve() if cand.is_file() else None
    except OSError:
        return None


def load_gflow_db_project_media_map(
    target_project_id: str,
    *,
    db_path: str | Path | None = None,
    profile: str = "",
    exclude_media_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """只读查询 gflow.db，按同 flow_project_id + profile + sha256 + 非空 display_name（按 created_at DESC 排最新）提取站内 UUID。"""
    target = str(target_project_id or "").strip()
    if not target:
        return {}
    excluded_ids = {
        str(x or "").strip().lower()
        for x in (exclude_media_ids or ())
        if str(x or "").strip()
    }
    resolved_db = resolve_gflow_db_path(db_path)
    if resolved_db is None:
        return {}
    uri = _sqlite_readonly_uri(resolved_db)
    explicit_profile = str(profile or "").strip()
    eff_profile = explicit_profile or resolve_effective_gflow_profile("")
    entries: list[dict[str, str]] = []
    path_map: dict[str, str] = {}
    sha_map: dict[str, str] = {}
    resolved_profile_used = eff_profile
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            cur = conn.cursor()
            asset_cols = {str(r[1]).lower() for r in cur.execute("PRAGMA table_info(assets)").fetchall()}
            lf_cols = {str(r[1]).lower() for r in cur.execute("PRAGMA table_info(local_files)").fetchall()}
            has_a_created = "created_at" in asset_cols
            has_lf_created = "created_at" in lf_cols
            has_lf_superseded = "superseded_at" in lf_cols
            has_lf_profile = "profile_name" in lf_cols

            if not explicit_profile and not eff_profile:
                db_profiles = [
                    str(r[0] or "").strip()
                    for r in cur.execute(
                        "SELECT DISTINCT profile_name FROM assets WHERE flow_project_id = ? AND kind = 'image' AND status = 'ready'",
                        (target,),
                    ).fetchall()
                    if str(r[0] or "").strip()
                ]
                if len(db_profiles) == 1:
                    resolved_profile_used = db_profiles[0]
                elif len(db_profiles) > 1:
                    print(
                        f"[FlowDB复用警告] {resolved_db} 中项目 {target[:8]} 存在多个 profile {db_profiles} 且未解析出默认 profile，已跳过自动 DB 复用防串号。",
                        file=sys.stderr,
                    )
                    return {}
                else:
                    return {}

            select_created = "a.created_at" if has_a_created else "''"
            where_clauses = [
                "a.flow_project_id = ?",
                "a.kind = 'image'",
                "a.status = 'ready'",
            ]
            params: list[Any] = [target]
            if resolved_profile_used:
                where_clauses.append("a.profile_name = ?")
                params.append(resolved_profile_used)
                if has_lf_profile:
                    where_clauses.append("lf.profile_name = ?")
                    params.append(resolved_profile_used)
            if has_lf_superseded:
                where_clauses.append("lf.superseded_at IS NULL")
            order_parts: list[str] = []
            if has_a_created:
                order_parts.append("a.created_at DESC")
            if has_lf_created:
                order_parts.append("lf.created_at DESC")
            order_parts.append("a.id DESC")
            sql = (
                f"SELECT a.flow_media_id, a.metadata_json, lf.path, lf.sha256, {select_created}, a.profile_name "
                f"FROM assets AS a INNER JOIN local_files AS lf ON lf.asset_id = a.id "
                f"WHERE {' AND '.join(where_clauses)} "
                f"ORDER BY {', '.join(order_parts)}"
            )
            rows = cur.execute(sql, tuple(params)).fetchall()
    except (sqlite3.Error, OSError) as exc:
        print(f"[FlowDB复用警告] 只读查询 {resolved_db} 失败（自动降级为本地上传）: {exc}", file=sys.stderr)
        return {}

    for row in rows:
        mid = str(row[0] or "").strip().lower()
        if not MEDIA_UUID_RE.fullmatch(mid):
            continue
        if excluded_ids and mid in excluded_ids:
            continue
        raw_meta = row[1]
        if isinstance(raw_meta, str):
            try:
                meta_obj = json.loads(raw_meta)
            except ValueError:
                meta_obj = None
        elif isinstance(raw_meta, dict):
            meta_obj = raw_meta
        else:
            meta_obj = None
        display_name = meta_obj.get("display_name") if isinstance(meta_obj, dict) else None
        if not isinstance(display_name, str) or not display_name.strip():
            continue
        p_str = str(row[2] or "").strip()
        sha_str = str(row[3] or "").strip().lower()
        valid_sha = sha_str if SHA256_HEX_RE.fullmatch(sha_str) else ""
        # 自动 DB 复用必须具备可验证的内容 SHA-256，严禁无哈希行进入纯路径匹配
        if not valid_sha:
            continue
        if p_str and Path(p_str).is_absolute():
            path_map.setdefault(p_str, mid)
        sha_map.setdefault(valid_sha, mid)
        entries.append({
            "path": p_str if (p_str and Path(p_str).is_absolute()) else "",
            "media_id": mid,
            "sha256": valid_sha,
            "display_name": display_name.strip(),
            "created_at": str(row[4] or ""),
            "profile": str(row[5] or ""),
        })

    if not entries and not path_map and not sha_map:
        return {}
    return {
        "project_id": target,
        "profile": resolved_profile_used,
        "source": "gflow.db",
        "entries": entries,
        "map": path_map,
        "sha256_map": sha_map,
    }


def _is_non_portrait_ref_path(ref_path: Path) -> bool:
    """判定参考图路径是否明确属于非肖像用途（检查全部祖先目录名与文件名关键词，覆盖嵌套目录）。"""
    for part in ref_path.parent.parts:
        clean = str(part or "").strip().strip("\\/:").lower()
        if clean and clean != "." and clean in _NON_PORTRAIT_DIR_NAMES:
            return True
    return _stem_has_keyword(ref_path.stem, _NON_PORTRAIT_STEM_KEYWORDS)


def extract_prompt_mentions(prompt: str, known_names: list[str] | set[str] | tuple[str, ...] | None = None) -> list[str]:
    """按 gflow_cli/services/mentions.py 契约解析 prompt 中的 @Name（跳过 @@，尊重 Unicode \\w 词边界，不吞句号）。"""
    text = str(prompt or "")
    if "@" not in text:
        return []
    sorted_names = sorted({str(n).strip() for n in (known_names or []) if str(n).strip()}, key=len, reverse=True)
    found: list[str] = []
    for match in _SDK_MENTION_RE.finditer(text):
        cand = match.group(1)
        if cand is None or not cand:
            continue
        if sorted_names:
            cand_low = cand.lower()
            matched_name = ""
            for name in sorted_names:
                nlen = len(name)
                if cand_low.startswith(name.lower()) and (
                    len(cand) == nlen or not re.match(r"\w", cand[nlen], re.UNICODE)
                ):
                    matched_name = name
                    break
            if matched_name:
                found.append(matched_name)
        else:
            m_tok = re.match(r"^(\w[\w-]*)", cand, re.UNICODE)
            if m_tok:
                found.append(m_tok.group(1))
    return found


def extract_character_registry(raw_data: Any, target_project_id: str = "") -> list[dict[str, Any]]:
    """从 flow_project_index / flow_run_state / jobs.json / 已标准化列表 提取已立档角色记录（幂等，防双重标准化丢字段）。"""
    if not raw_data:
        return []
    target = str(target_project_id or "").strip()
    entries: list[tuple[str, dict[str, Any], str]] = []

    def _collect(container: Any, inherited_pid: str = "") -> None:
        if isinstance(container, dict):
            for k, v in container.items():
                if isinstance(v, dict):
                    rec_pid = str(v.get("project_id") or v.get("flow_project_id") or inherited_pid or "").strip()
                    entries.append((str(k), v, rec_pid))
        elif isinstance(container, list):
            for it in container:
                if isinstance(it, dict):
                    rec_pid = str(it.get("project_id") or it.get("flow_project_id") or inherited_pid or "").strip()
                    entries.append((str(it.get("role_key") or it.get("neutral_name") or it.get("name") or ""), it, rec_pid))

    if isinstance(raw_data, list):
        _collect(raw_data)
    elif isinstance(raw_data, dict):
        if raw_data.get("_normalized") is True:
            _collect([raw_data])
        else:
            proj_chars = raw_data.get("project_characters")
            if isinstance(proj_chars, dict):
                if target:
                    if isinstance(proj_chars.get(target), dict):
                        _collect(proj_chars[target], target)
                elif len(proj_chars) == 1:
                    only_pid, only_map = next(iter(proj_chars.items()))
                    if isinstance(only_map, dict):
                        _collect(only_map, str(only_pid or "").strip())
            for key in ("characters", "character_entities", "character_registry"):
                sub = raw_data.get(key)
                if sub:
                    src_pid = str(raw_data.get("flow_project_id") or raw_data.get("project_id") or "").strip()
                    if not target or not src_pid or src_pid == target:
                        _collect(sub, src_pid)
            if not entries and all(isinstance(v, dict) for v in raw_data.values()):
                looks_like_map = any(
                    isinstance(v, dict) and any(
                        f in v for f in ("entity_id", "neutral_name", "role_name", "portrait_path", "subject_path", "local_files")
                    )
                    for v in raw_data.values()
                )
                if looks_like_map:
                    _collect(raw_data)

    normalized: list[dict[str, Any]] = []
    for role_k, info, rec_pid in entries:
        if target and rec_pid and rec_pid != target:
            continue
        if info.get("_normalized") is True:
            normalized.append({
                "_normalized": True,
                "project_id": rec_pid,
                "entity_id": str(info.get("entity_id") or "").strip(),
                "role_key": str(info.get("role_key") or "").strip(),
                "display_name": str(info.get("display_name") or "").strip(),
                "names": {str(x).strip() for x in (info.get("names") or []) if str(x or "").strip()},
                "paths": {str(x).strip() for x in (info.get("paths") or []) if str(x or "").strip()},
                "hashes": {str(x).strip().lower() for x in (info.get("hashes") or []) if SHA256_HEX_RE.fullmatch(str(x or "").strip())},
                "raw_paths": [str(x).strip() for x in (info.get("raw_paths") or []) if str(x or "").strip()],
            })
            continue
        eid = str(info.get("entity_id") or info.get("id") or "").strip()
        primary_role_key = str(info.get("role_key") or role_k or "").strip()
        primary_display = ""
        for df in ("neutral_name", "display_name", "name", "role_name", "role_key"):
            dv = str(info.get(df) or "").strip()
            if dv and not re.search(r"\s", dv):
                primary_display = dv
                break
        names: set[str] = set()
        for nf in ("neutral_name", "name", "role_name", "role_key", "display_name"):
            nv = str(info.get(nf) or "").strip()
            if nv:
                names.add(nv)
        if role_k.strip():
            names.add(role_k.strip())
        for al in (info.get("aliases") or []):
            av = str(al or "").strip()
            if av:
                names.add(av)
        paths: set[str] = set()
        raw_paths: list[str] = []
        for pf in ("portrait_path", "subject_path", "path"):
            pv = str(info.get(pf) or "").strip()
            if pv:
                p_obj = Path(pv)
                if not _is_non_portrait_ref_path(p_obj):
                    paths.add(_norm_path_key(str(p_obj.resolve()) if p_obj.exists() else pv))
                    raw_paths.append(pv)
        for lf in (info.get("local_files") or info.get("files") or []):
            lv = str(lf or "").strip()
            if lv:
                p_obj = Path(lv)
                if not _is_non_portrait_ref_path(p_obj):
                    paths.add(_norm_path_key(str(p_obj.resolve()) if p_obj.exists() else lv))
                    raw_paths.append(lv)
        hashes: set[str] = set()
        for hf in ("portrait_sha256", "subject_sha256", "sha256"):
            hv = str(info.get(hf) or "").strip().lower()
            if SHA256_HEX_RE.fullmatch(hv):
                hashes.add(hv)
        for hv in (info.get("sha256s") or info.get("hashes") or []):
            hs = str(hv or "").strip().lower()
            if SHA256_HEX_RE.fullmatch(hs):
                hashes.add(hs)
        if eid or names or paths or hashes:
            normalized.append({
                "_normalized": True,
                "project_id": rec_pid,
                "entity_id": eid,
                "role_key": primary_role_key,
                "display_name": primary_display,
                "names": names,
                "paths": paths,
                "hashes": hashes,
                "raw_paths": list(dict.fromkeys(raw_paths)),
            })
    return normalized


def _extract_role_match_tokens(name: str) -> list[str]:
    raw = str(name or "").strip().lstrip("@")
    if not raw:
        return []
    tokens = [raw]
    stripped = _ROLE_PREFIX_RE.sub("", raw).strip("_- ")
    if stripped and stripped != raw and len(stripped) >= 2:
        tokens.append(stripped)
    return [t for t in dict.fromkeys(tokens) if len(t) >= 2]


def _stem_contains_role_token(stem: str, token: str) -> bool:
    if not stem or not token:
        return False
    if token.isascii():
        # ASCII 名称要求词边界、分隔符或驼峰边界，避免短串误匹配无关英文单词
        pat = re.compile(rf"(?:^|[_\-\s\u4e00-\u9fff]){re.escape(token)}(?:$|[_\-\s\u4e00-\u9fff])", re.IGNORECASE)
        if pat.search(stem):
            return True
        return stem.lower() == token.lower()
    return token in stem


def _stem_has_keyword(stem: str, keywords: tuple[str, ...]) -> bool:
    low = stem.lower()
    parts = [p for p in re.split(r"[\s_\-]+", low) if p]
    for kw in keywords:
        if kw.isascii():
            if kw in parts or re.search(rf"(?:^|[_\-\s]){re.escape(kw)}(?:$|[_\-\s])", low):
                return True
        else:
            if kw in stem:
                return True
    return False


def _match_character_portrait_ref(ref_path: Path, bound_names: set[str]) -> str:
    """仅当路径确认为肖像目录或含肖像关键词（且无非肖像信号）时按角色名匹配，歧义同名文件一律保留。"""
    stem = ref_path.stem
    if not stem or not bound_names:
        return ""
    if _is_non_portrait_ref_path(ref_path):
        return ""
    parent_name = ref_path.parent.name.strip().lower()
    in_portrait_dir = parent_name in _PORTRAIT_DIR_NAMES
    has_portrait_kw = _stem_has_keyword(stem, _PORTRAIT_STEM_KEYWORDS)
    if not (in_portrait_dir or has_portrait_kw):
        return ""

    for bname in sorted(bound_names):
        for tok in _extract_role_match_tokens(bname):
            if _stem_contains_role_token(stem, tok):
                return bname
    return ""


def dedupe_character_local_refs(
    jobs: list[dict[str, Any]],
    *,
    character_registry: Any = None,
    target_project_id: str = "",
    keep_character_local_refs: bool = False,
    emit_log: bool = True,
    sha_cache: dict[Any, str] | None = None,
) -> list[dict[str, Any]]:
    """已立档角色（reference_entities / reference_entity_names 或 prompt @Name 命中档案表）自动剔除冗余本地肖像 --ref。"""
    if keep_character_local_refs:
        return list(jobs)
    registry_entries = extract_character_registry(character_registry, target_project_id=target_project_id)
    reg_by_eid: dict[str, list[dict[str, Any]]] = {}
    reg_by_name_low: dict[str, list[dict[str, Any]]] = {}
    all_reg_names: set[str] = set()
    for entry in registry_entries:
        if entry["entity_id"]:
            reg_by_eid.setdefault(entry["entity_id"], []).append(entry)
        for nm in entry["names"]:
            reg_by_name_low.setdefault(nm.lower(), []).append(entry)
            all_reg_names.add(nm)

    local_sha_cache: dict[Any, str] = sha_cache if sha_cache is not None else {}

    def _file_sha(path_str: str) -> str:
        return cached_sha256_file(path_str, local_sha_cache)

    out_jobs: list[dict[str, Any]] = []
    for job in jobs:
        refs = [str(r).strip() for r in (job.get("refs") or []) if str(r).strip()]
        if not refs:
            out_jobs.append(job)
            continue
        ent_ids = [str(x).strip() for x in (job.get("reference_entities") or []) if str(x).strip()]
        raw_ent_names = normalize_entity_names(job.get("reference_entity_names") or [])
        prompt = str(job.get("prompt") or "")
        mentions = extract_prompt_mentions(prompt, known_names=all_reg_names) if all_reg_names else []

        matched_entries: list[dict[str, Any]] = []
        seen_entry_ids: set[int] = set()
        ambiguous_names: list[str] = []

        def _add_entries(cands: list[dict[str, Any]]) -> None:
            for c in cands:
                cid = id(c)
                if cid not in seen_entry_ids:
                    seen_entry_ids.add(cid)
                    matched_entries.append(c)

        def _distinct_eids(cands: list[dict[str, Any]]) -> set[str]:
            return {str(c.get("entity_id") or "").strip() for c in cands if str(c.get("entity_id") or "").strip()}

        explicit_eid_set = set(ent_ids)
        for eid in ent_ids:
            _add_entries(reg_by_eid.get(eid, []))

        safe_ent_names: list[str] = []
        for idx_n, en in enumerate(raw_ent_names):
            if not en:
                continue
            paired_eid = ent_ids[idx_n] if idx_n < len(ent_ids) else ""
            hits = reg_by_name_low.get(en.lower(), [])
            if paired_eid and paired_eid in reg_by_eid:
                safe_ent_names.append(en)
                continue
            if len(_distinct_eids(hits)) > 1:
                if paired_eid:
                    narrowed = [h for h in hits if h.get("entity_id") == paired_eid]
                    if narrowed:
                        _add_entries(narrowed)
                        safe_ent_names.append(en)
                    else:
                        ambiguous_names.append(en)
                else:
                    ambiguous_names.append(en)
            else:
                _add_entries(hits)
                safe_ent_names.append(en)

        matched_mentions: list[str] = []
        for m in mentions:
            hits = reg_by_name_low.get(m.lower(), [])
            if not hits:
                continue
            d_eids = _distinct_eids(hits)
            if len(d_eids) > 1:
                narrowed = [h for h in hits if h.get("entity_id") in explicit_eid_set]
                if len(_distinct_eids(narrowed)) == 1:
                    _add_entries(narrowed)
                    matched_mentions.append(m)
                else:
                    ambiguous_names.append(m)
            else:
                _add_entries(hits)
                matched_mentions.append(m)

        has_bound_character = bool(ent_ids or safe_ent_names or matched_mentions)
        if not has_bound_character:
            if ambiguous_names:
                old_meta = dict(job.get("meta") or {})
                old_meta["ambiguous_character_names"] = sorted(set(ambiguous_names))
                out_jobs.append({**job, "meta": old_meta})
            else:
                out_jobs.append(job)
            continue

        bound_paths: set[str] = set()
        bound_hashes: set[str] = set()
        bound_names: set[str] = set(safe_ent_names) | set(matched_mentions)
        for entry in matched_entries:
            bound_paths.update(entry["paths"])
            bound_hashes.update(entry["hashes"])
            bound_names.update(entry["names"])
            for rp in entry["raw_paths"]:
                h = _file_sha(rp)
                if h:
                    bound_hashes.add(h)
        for lp in (job.get("character_local_files") or (job.get("meta") or {}).get("character_local_files") or []):
            lv = str(lp or "").strip()
            if lv and not _is_non_portrait_ref_path(Path(lv)):
                bound_paths.add(_norm_path_key(lv))
                h = _file_sha(lv)
                if h:
                    bound_hashes.add(h)

        kept_refs: list[str] = []
        deduped: list[dict[str, str]] = []
        for ref in refs:
            if is_media_uuid(ref):
                kept_refs.append(ref)
                continue
            p_ref = Path(ref)
            if _is_non_portrait_ref_path(p_ref):
                kept_refs.append(ref)
                continue
            norm_ref = _norm_path_key(str(p_ref.resolve()) if p_ref.exists() else ref)
            raw_norm_ref = _norm_path_key(ref)
            reason = ""
            matched_entity = ""
            ref_sha = ""
            if norm_ref in bound_paths or raw_norm_ref in bound_paths:
                reason = "entity_path_match"
                matched_entity = next(iter(sorted(bound_names)), ent_ids[0] if ent_ids else "")
            else:
                ref_sha = _file_sha(ref) if bound_hashes else ""
                if ref_sha and ref_sha in bound_hashes:
                    reason = "entity_sha256_match"
                    matched_entity = next(iter(sorted(bound_names)), ent_ids[0] if ent_ids else "")
                else:
                    hit_name = _match_character_portrait_ref(p_ref, bound_names)
                    if hit_name:
                        reason = "character_portrait_name_match"
                        matched_entity = hit_name
            if reason:
                recorded_sha = ref_sha or (_file_sha(ref) if p_ref.is_file() else "")
                deduped_item: dict[str, str] = {"ref": ref, "matched_entity": matched_entity, "reason": reason}
                if recorded_sha:
                    deduped_item["sha256"] = recorded_sha
                deduped.append(deduped_item)
            else:
                kept_refs.append(ref)

        if deduped:
            old_meta = dict(job.get("meta") or {})
            if ambiguous_names:
                old_meta["ambiguous_character_names"] = sorted(set(ambiguous_names))
            prev_deduped = list(old_meta.get("deduped_character_refs") or [])
            existing_refs = {str(x.get("ref") or "") for x in prev_deduped if isinstance(x, dict)}
            for item in deduped:
                if item["ref"] not in existing_refs:
                    prev_deduped.append(item)
                    existing_refs.add(item["ref"])
            old_meta["deduped_character_refs"] = prev_deduped
            old_meta.setdefault("canonical_refs", list(refs))
            old_meta.setdefault("pre_dedup_refs", list(refs))
            new_subcmd = "i2i" if kept_refs else "t2i"
            new_job = {**job, "refs": kept_refs, "meta": old_meta}
            if "subcmd" in new_job:
                new_job["subcmd"] = new_subcmd
            if "quota_pool" in new_job and new_job.get("model"):
                new_job["quota_pool"] = image_quota_pool(new_subcmd, str(new_job["model"]))
            if emit_log:
                dropped_names = [Path(d["ref"]).name for d in deduped]
                route_note = "（已降为 0 上传 image_t2i 路由）" if not kept_refs else ""
                print(
                    f"[Flow角色防重传] {job.get('job_id', '')} 已绑定角色档案 {sorted(bound_names or set(ent_ids))}，"
                    f"剔除 {len(deduped)} 张冗余本地肖像 {dropped_names}{route_note}（传 --keep-character-local-refs 可强制保留）",
                    file=sys.stderr,
                )
            out_jobs.append(new_job)
        else:
            if ambiguous_names:
                old_meta = dict(job.get("meta") or {})
                old_meta["ambiguous_character_names"] = sorted(set(ambiguous_names))
                out_jobs.append({**job, "meta": old_meta})
            else:
                out_jobs.append(job)
    return out_jobs


def apply_project_media_id_map(
    jobs: list[dict[str, Any]],
    media_id_map: dict[str, Any],
    target_project_id: str = "",
    *,
    sha_cache: dict[Any, str] | None = None,
    exclude_media_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """按同 Flow 项目 + 内容 SHA-256 校验（严禁被覆盖的陈旧路径误用旧 UUID）将本地路径替换为站内 UUID。"""
    target = str(target_project_id or "").strip()
    if not target or not isinstance(media_id_map, dict):
        return list(jobs)
    excluded_ids = {
        str(x or "").strip().lower()
        for x in (exclude_media_ids or ())
        if str(x or "").strip()
    }
    project = str(media_id_map.get("project_id") or media_id_map.get("flow_project_id") or "").strip()
    source_label = str(media_id_map.get("source") or "explicit_media_map").strip() or "explicit_media_map"
    is_auto_source = source_label in ("gflow.db", "runtime_state")
    strict_job_project = bool(media_id_map.get("_strict_job_project_id", True))
    expected_profile = str(media_id_map.get("_expected_profile") or "").strip()
    map_profile = str(media_id_map.get("profile") or "").strip()
    if expected_profile and map_profile and map_profile != expected_profile:
        return list(jobs)
    if expected_profile and is_auto_source and not map_profile and source_label == "gflow.db":
        return list(jobs)

    verified_paths: dict[str, list[tuple[str, str]]] = {}
    unhashed_paths: dict[str, set[str]] = {}
    hashes: dict[str, list[str]] = {}
    local_sha_cache: dict[Any, str] = sha_cache if sha_cache is not None else {}

    def _safe_sha256(path_str: str) -> str:
        return cached_sha256_file(path_str, local_sha_cache)

    def add_sha(sha_val: Any, media_id: Any) -> None:
        if not isinstance(sha_val, str) or not SHA256_HEX_RE.fullmatch(sha_val.strip()):
            return
        if isinstance(media_id, str) and MEDIA_UUID_RE.fullmatch(media_id.strip()):
            s_low = sha_val.strip().lower()
            mid = media_id.strip().lower()
            if excluded_ids and mid in excluded_ids:
                return
            bucket = hashes.setdefault(s_low, [])
            if mid not in bucket:
                bucket.append(mid)

    def add(path: Any, media_id: Any, sha_val: Any = None, *, allow_unhashed: bool = False) -> None:
        if not (isinstance(media_id, str) and MEDIA_UUID_RE.fullmatch(media_id.strip())):
            return
        mid = media_id.strip().lower()
        if excluded_ids and mid in excluded_ids:
            return
        clean_sha = sha_val.strip().lower() if isinstance(sha_val, str) and SHA256_HEX_RE.fullmatch(sha_val.strip()) else ""
        if not clean_sha and not allow_unhashed:
            return
        if isinstance(path, str) and path.strip() and Path(path).is_absolute():
            pk = _norm_path_key(path)
            if clean_sha:
                pair = (mid, clean_sha)
                lst = verified_paths.setdefault(pk, [])
                if pair not in lst:
                    lst.append(pair)
            elif allow_unhashed:
                unhashed_paths.setdefault(pk, set()).add(mid)
        if clean_sha:
            add_sha(clean_sha, mid)

    # 独立兼容契约：显式传入的旧式静态映射允许纯路径配对（自动源 gflow.db / runtime_state 强制要求 SHA-256）
    allow_explicit_static_path = bool(not is_auto_source or media_id_map.get("_allow_explicit_static_map", False))
    if project == target:
        raw_entries = media_id_map.get("entries")
        if isinstance(raw_entries, list):
            for ent in raw_entries:
                if isinstance(ent, dict):
                    ent_prof = str(ent.get("profile") or "").strip()
                    if expected_profile and ent_prof != expected_profile:
                        continue
                    add(ent.get("path"), ent.get("media_id"), ent.get("sha256"), allow_unhashed=False)
        else:
            mapping = media_id_map.get("media_id_map", media_id_map.get("map", media_id_map))
            if isinstance(mapping, dict) and allow_explicit_static_path:
                for path, media_id in mapping.items():
                    add(path, media_id, allow_unhashed=True)
            sha_mapping = media_id_map.get("sha256_map") or media_id_map.get("by_sha256")
            if isinstance(sha_mapping, dict):
                for sha_k, media_id in sha_mapping.items():
                    add_sha(sha_k, media_id)
    state_jobs = media_id_map.get("jobs")
    if isinstance(state_jobs, dict):
        for entry in state_jobs.values():
            if not isinstance(entry, dict):
                continue
            entry_status = str(entry.get("status") or "").strip().upper()
            if entry_status != "DONE":
                continue
            entry_pid = str(entry.get("project_id") or "").strip()
            eff_pid = entry_pid if strict_job_project else (entry_pid or project)
            if eff_pid != target:
                continue
            entry_prof = str(entry.get("profile") or "").strip()
            if expected_profile and entry_prof != expected_profile:
                continue
            add(entry.get("out_file"), entry.get("media_id"), entry.get("sha256"), allow_unhashed=False)
            for candidate in entry.get("candidates") or []:
                if isinstance(candidate, dict):
                    add(candidate.get("local_path"), candidate.get("media_id"), candidate.get("sha256"), allow_unhashed=False)

    if not verified_paths and not unhashed_paths and not hashes:
        return list(jobs)

    mapped_jobs = []
    for job in jobs:
        refs = job.get("refs") or []
        reused: dict[str, str] = {}
        reused_by: dict[str, str] = {}
        reused_src: dict[str, str] = {}
        reused_shas: dict[str, str] = {}
        for ref in refs:
            if is_media_uuid(ref):
                continue
            pk = _norm_path_key(ref)
            cur_sha = _safe_sha256(ref)

            vp_list = verified_paths.get(pk)
            matched_mid = ""
            matched_mode = ""
            if vp_list and cur_sha:
                valid_mids = [m for m, rsha in vp_list if rsha == cur_sha]
                if valid_mids:
                    matched_mid = valid_mids[0]
                    matched_mode = "path+sha256"

            if not matched_mid and not vp_list:
                u_ids = unhashed_paths.get(pk)
                if u_ids and len(u_ids) == 1:
                    matched_mid = next(iter(u_ids))
                    matched_mode = "path"

            if not matched_mid and cur_sha and hashes:
                h_ids = hashes.get(cur_sha)
                if h_ids:
                    if source_label == "gflow.db" or len(h_ids) == 1:
                        matched_mid = h_ids[0]
                        matched_mode = "sha256"

            if matched_mid:
                reused[ref] = matched_mid
                reused_by[ref] = matched_mode
                reused_src[ref] = source_label
                if cur_sha:
                    reused_shas[ref] = cur_sha

        if reused:
            old_meta = dict(job.get("meta") or {})
            same_proj = old_meta.get("reused_media_project_id") == target
            merged_reused = {**(old_meta.get("reused_media_refs") or {}), **reused} if same_proj else dict(reused)
            merged_by = {**(old_meta.get("reused_media_match_by") or {}), **reused_by} if same_proj else dict(reused_by)
            merged_src = {**(old_meta.get("reused_media_sources") or {}), **reused_src} if same_proj else dict(reused_src)
            merged_shas = {**(old_meta.get("reused_media_sha256s") or {}), **reused_shas} if same_proj else dict(reused_shas)
            orig_refs = (
                list(old_meta["reused_media_original_refs"])
                if (same_proj and old_meta.get("reused_media_original_refs"))
                else list(refs)
            )
            meta = {
                **old_meta,
                "reused_media_refs": merged_reused,
                "reused_media_match_by": merged_by,
                "reused_media_sources": merged_src,
                "reused_media_sha256s": merged_shas,
                "reused_media_project_id": target,
                "reused_media_original_refs": orig_refs,
            }
            meta.setdefault("canonical_refs", list(orig_refs))
            job = {**job, "refs": [reused.get(ref, ref) for ref in refs], "meta": meta}
        mapped_jobs.append(job)
    return mapped_jobs


def apply_project_media_reuse(
    jobs: list[dict[str, Any]],
    target_project_id: str,
    *,
    media_id_map: dict[str, Any] | None = None,
    db_path: str | Path | None = None,
    profile: str = "",
    use_gflow_db: bool = True,
    db_media_map: dict[str, Any] | None = None,
    emit_log: bool = False,
    sha_cache: dict[Any, str] | None = None,
    exclude_media_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """组合应用 --reuse-project-media-map 与只读 gflow.db 同项目站内 UUID 复用。"""
    target = str(target_project_id or "").strip()
    if not target:
        return list(jobs)
    result = list(jobs)
    shared_cache: dict[Any, str] = sha_cache if sha_cache is not None else {}
    if isinstance(media_id_map, dict) and media_id_map:
        result = apply_project_media_id_map(
            result, media_id_map, target, sha_cache=shared_cache, exclude_media_ids=exclude_media_ids,
        )
    if use_gflow_db:
        effective_db_map = (
            db_media_map
            if db_media_map is not None
            else load_gflow_db_project_media_map(
                target, db_path=db_path, profile=profile, exclude_media_ids=exclude_media_ids,
            )
        )
        if effective_db_map:
            result = apply_project_media_id_map(
                result, effective_db_map, target, sha_cache=shared_cache, exclude_media_ids=exclude_media_ids,
            )
    if emit_log:
        for orig_j, new_j in zip(jobs, result):
            if new_j.get("refs") != orig_j.get("refs"):
                reused_map = (new_j.get("meta") or {}).get("reused_media_refs") or {}
                by_map = (new_j.get("meta") or {}).get("reused_media_match_by") or {}
                src_map = (new_j.get("meta") or {}).get("reused_media_sources") or {}
                details = [f"{Path(k).name}->{v[:8]}({src_map.get(k, 'map')}:{by_map.get(k, 'map')})" for k, v in reused_map.items()]
                print(
                    f"[Flow同项目UUID复用] {new_j.get('job_id', '')} 复用项目 {target[:8]} 站内资产 {details}（0 UPLOAD_IMAGE）",
                    file=sys.stderr,
                )
    return result


def validate_and_wave_jobs(
    jobs: list[dict[str, Any]],
    batch_size: int = 7,
    strict_missing_refs: bool = True,
    normal_count: int = 0,
    group_by_refs: bool = False,
) -> tuple[bool, list[str], list[dict[str, Any]]]:
    errors: list[str] = []
    if not jobs:
        return False, ["任务清单为空，未发现任何待生图单元"], []
    eff_batch = max(1, min(8, int(batch_size)))
    eff_normal_count = int(normal_count or 0)
    seen_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []

    for idx, j in enumerate(jobs):
        jid = str(j.get("job_id") or "").strip()
        if not jid:
            errors.append(f"第 {idx + 1} 条缺少 job_id")
            continue
        if jid in seen_ids:
            errors.append(f"重复的 job_id: {jid}")
            continue
        seen_ids.add(jid)

        prio = str(j.get("priority") or "normal").strip().lower()
        if prio not in ALLOWED_PRIORITIES:
            errors.append(f"[{jid}] 非法 priority={prio!r}（仅支持 {sorted(ALLOWED_PRIORITIES)}）")
            continue

        explicit_count = j.get("_explicit_count")
        if explicit_count is None:
            explicit_count = j.get("count") is not None
        if eff_normal_count in (1, 2, 3, 4) and not explicit_count and prio == "normal":
            cnt = eff_normal_count
        else:
            cnt = int(j.get("count") if j.get("count") is not None else 4)
        if not (1 <= cnt <= 4):
            errors.append(f"[{jid}] 非法 count={cnt}（Google Flow 生图仅支持 1–4，Ultra 默认 4x）")
            continue
        prompt = str(j.get("prompt") or "").strip()
        if not prompt:
            errors.append(f"[{jid}] 提示词为空")
            continue
        try:
            norm_model = normalize_image_model(str(j.get("model") or "nano3"))
        except ValueError as exc:
            errors.append(f"[{jid}] {exc}")
            continue
        aspect = str(j.get("aspect") or "16:9").strip()
        if aspect not in ALLOWED_ASPECTS:
            errors.append(f"[{jid}] 不支持的画幅 {aspect!r}（仅支持 {sorted(ALLOWED_ASPECTS)}）")
            continue
        fb = str(j.get("fallback_policy") or "strict").strip().lower()
        if fb not in ALLOWED_FALLBACKS:
            errors.append(f"[{jid}] 非法 fallback_policy={fb!r}（仅支持 {sorted(ALLOWED_FALLBACKS)}）")
            continue
        ups = str(j.get("upscale_scale") or "").strip().lower()
        if ups not in ALLOWED_SCALES:
            errors.append(f"[{jid}] 非法 upscale_scale={ups!r}（仅支持 '', '2k', '4k'）")
            continue

        raw_refs_field = j.get("refs") if j.get("refs") is not None else (j.get("reference_images") or [])
        refs = [str(r).strip() for r in raw_refs_field if str(r).strip()]
        ent_ids = [str(x).strip() for x in (j.get("reference_entities") or []) if str(x).strip()]
        ent_names = normalize_entity_names(j.get("reference_entity_names") or [])

        ref_cap = image_ref_cap(norm_model)
        existing_ent_names_low = {n.lower() for n in ent_names if n}
        prompt_mentions = extract_prompt_mentions(prompt)
        extra_mentions = list(dict.fromkeys(
            m.lower() for m in prompt_mentions if m.lower() not in existing_ent_names_low
        ))
        total_refs = len(refs) + len(ent_ids) + len(extra_mentions)
        if total_refs > ref_cap:
            errors.append(
                f"[{jid}] 参考图与角色实体总数 {total_refs} (refs={len(refs)}, entities={len(ent_ids)}, @mentions={len(extra_mentions)}) "
                f"超过 {norm_model} 上限 {ref_cap}（超限会被 Flow 静默截断）"
            )
            continue
        if strict_missing_refs:
            for r in refs:
                if not is_media_uuid(r) and not Path(r).is_file():
                    errors.append(f"[{jid}] 参考图不存在: {r}")

        invalid_eids = [eid for eid in ent_ids if not FLOW_ENTITY_ID_RE.fullmatch(eid)]
        if invalid_eids:
            errors.append(
                f"[{jid}] 非法 reference_entities ID {invalid_eids}（gflow CLI 仅允许 1–128 位 [A-Za-z0-9-]）"
            )
            continue
        if ent_names and len(ent_names) > len(ent_ids):
            errors.append(f"[{jid}] reference_entity_names 数量 ({len(ent_names)}) 不能超过 reference_entities ({len(ent_ids)})")
            continue
        for name in ent_names:
            if name and re.search(r"\s", name):
                errors.append(f"[{jid}] 角色实体名 {name!r} 含空格（flow.google.com 的 @Name 仅识别首个无空格单词）")

        subcmd = "i2i" if refs else "t2i"
        item = dict(j)
        item.pop("_explicit_count", None)
        item.update({
            "model": norm_model,
            "quota_pool": image_quota_pool(subcmd, norm_model),
            "subcmd": subcmd,
            "aspect": aspect,
            "count": cnt,
            "refs": refs,
            "reference_entities": ent_ids,
            "reference_entity_names": ent_names,
            "priority": prio,
            "fallback_policy": fb,
            "upscale_scale": ups,
            "prompt_sha256": sha256_text(prompt),
        })
        normalized.append(item)

    if group_by_refs and normalized:
        first_seen: dict[tuple[tuple[str, ...], tuple[str, ...]], int] = {}
        indexed: list[tuple[int, int, dict[str, Any]]] = []
        for orig_i, item in enumerate(normalized):
            sig = (tuple(sorted(item["refs"])), tuple(sorted(item["reference_entities"])))
            if sig not in first_seen:
                first_seen[sig] = orig_i
            indexed.append((first_seen[sig], orig_i, item))
        indexed.sort(key=lambda x: (x[0], x[1]))
        normalized = [x[2] for x in indexed]

    for i, item in enumerate(normalized):
        item["wave_id"] = (i // eff_batch) + 1

    return (len(errors) == 0), errors, normalized


def _max_rgb256_tile_mae(im_out_rgb: Any, im_ref: Any, *, grid_n: int = 8, size: int = 256) -> float:
    """Compute max normalized RGB MAE across grid_n x grid_n tiles at size x size."""
    from PIL import ImageChops

    rgb_ref = im_ref.convert("RGB").resize((size, size))
    diff_bytes = ImageChops.difference(im_out_rgb, rgb_ref).tobytes()
    tile_px = size // grid_n
    row_stride = size * 3
    tile_stride = tile_px * 3
    denom = float(tile_px * tile_px * 3 * 255)
    max_mae = 0.0
    for ty in range(grid_n):
        y0 = ty * tile_px
        y1 = y0 + tile_px
        for tx in range(grid_n):
            x0 = tx * tile_stride
            x1 = x0 + tile_stride
            s = sum(sum(diff_bytes[y * row_stride + x0 : y * row_stride + x1]) for y in range(y0, y1))
            mae = s / denom
            if mae > max_mae:
                max_mae = mae
    return round(max_mae, 6)


def check_same_image_bug(
    out_png: Path,
    ref_paths: list[str],
    threshold: float = 0.96,
    min_bytes: int = 1024,
    *,
    out_media_id: str = "",
    ref_media_ids: list[str] | set[str] | None = None,
    ref_sha256s: list[str] | set[str] | None = None,
    extra_unverifiable: list[str] | None = None,
    local_tile_diff_threshold: float = 0.03,
) -> tuple[bool, dict[str, Any]]:
    """
    Stage 2A 零成本规则门禁：检测输出图是否损坏或几乎原样吐回输入参考图（Same Image Bug）。
    支持本地参考文件、站内 UUID media_id 比对与登记 SHA-256 比对，并显式标出无法验证的参考项。
    当全局 gray32_mae >= threshold 时，进一步在 256×256 RGB 8×8 分块上核验局部最大块差异，
    避免暗夜大远景仅局部新增/修改主体的镜头被全局均值误判为同图复制。
    """
    out_p = Path(out_png)
    if not out_p.is_file() or out_p.stat().st_size <= int(min_bytes):
        return False, {"reason": f"输出图片缺失或字节过小(<={int(min_bytes)}B)", "max_similarity": 0.0, "corrupt": True}

    norm_out_mid = str(out_media_id or "").strip().lower()
    known_ref_mids = {str(m).strip().lower() for m in (ref_media_ids or []) if str(m or "").strip()}
    known_ref_shas = {
        str(h).strip().lower() for h in (ref_sha256s or []) if SHA256_HEX_RE.fullmatch(str(h or "").strip())
    }
    local_refs: list[Path] = []
    unverifiable_refs: list[str] = [str(u) for u in (extra_unverifiable or []) if str(u or "").strip()]
    for raw_r in (ref_paths or []):
        r_str = str(raw_r or "").strip()
        if not r_str:
            continue
        if is_media_uuid(r_str):
            known_ref_mids.add(r_str.lower())
            unverifiable_refs.append(r_str)
            continue
        rp = Path(r_str)
        if rp.is_file():
            local_refs.append(rp)
        else:
            unverifiable_refs.append(r_str)

    if norm_out_mid and norm_out_mid in known_ref_mids:
        return False, {
            "reason": f"输出 media_id 与输入参考 UUID 完全相同: {norm_out_mid}",
            "max_similarity": 1.0,
            "matched_ref": norm_out_mid,
            "method": "media_id",
        }

    out_sha = sha256_file(out_p).lower()
    if out_sha in known_ref_shas:
        return False, {
            "reason": f"输出图与已登记参考资产 SHA-256 完全相同: {out_sha[:12]}",
            "max_similarity": 1.0,
            "matched_ref": out_sha,
            "method": "registered_sha256",
        }
    for rp in local_refs:
        if sha256_file(rp).lower() == out_sha:
            return False, {"reason": f"输出图与参考图 SHA-256 完全相同: {rp.name}", "max_similarity": 1.0, "matched_ref": str(rp), "method": "sha256"}

    try:
        from PIL import Image
    except ImportError:
        return True, {
            "checked_refs": len(local_refs),
            "unverifiable_refs": unverifiable_refs,
            "unverifiable_ref_count": len(unverifiable_refs),
            "method": "sha256_only" if (local_refs or known_ref_shas or known_ref_mids) else "none",
            "max_similarity": 0.0,
        }

    try:
        with Image.open(out_p) as im_out:
            a = list(im_out.convert("L").resize((32, 32)).getdata())
            im_out_rgb256 = im_out.convert("RGB").resize((256, 256))
    except Exception as exc:
        return False, {
            "reason": f"输出图片损坏无法解码: {type(exc).__name__}: {exc}",
            "max_similarity": 0.0,
            "corrupt": True,
            "method": "decode_check",
        }

    if not local_refs:
        has_meta_check = bool(known_ref_mids or known_ref_shas)
        return True, {
            "checked_refs": 0,
            "checked_meta_refs": len(known_ref_mids) + len(known_ref_shas),
            "unverifiable_refs": unverifiable_refs,
            "unverifiable_ref_count": len(unverifiable_refs),
            "method": "uuid_meta_only" if has_meta_check else "none",
            "max_similarity": 0.0,
        }

    max_sim = 0.0
    matched = ""
    tile_check_triggered = False
    max_tile_mae_at_hit: float | None = None
    suspect_sim = -1.0
    suspect_ref = ""
    suspect_tile_mae: float | None = None
    for rp in local_refs:
        try:
            with Image.open(rp) as im_ref:
                b = list(im_ref.convert("L").resize((32, 32)).getdata())
                mae = sum(abs(x - y) for x, y in zip(a, b)) / (len(a) * 255.0)
                sim = round(1.0 - mae, 4)
                if sim > max_sim:
                    max_sim = sim
                    matched = str(rp)
                if sim >= threshold:
                    tile_check_triggered = True
                    tile_mae = _max_rgb256_tile_mae(im_out_rgb256, im_ref)
                    if max_tile_mae_at_hit is None or tile_mae > max_tile_mae_at_hit:
                        max_tile_mae_at_hit = tile_mae
                    if tile_mae < local_tile_diff_threshold and sim > suspect_sim:
                        suspect_sim = sim
                        suspect_ref = str(rp)
                        suspect_tile_mae = tile_mae
        except Exception:
            unverifiable_refs.append(str(rp))
            continue

    if suspect_tile_mae is not None:
        return False, {
            "reason": (
                f"疑似 Same Image Bug（与参考图相似度 {suspect_sim:.4f} >= {threshold}"
                f" 且局部最大块差异 {suspect_tile_mae:.6f} < {local_tile_diff_threshold}）"
            ),
            "max_similarity": max_sim,
            "max_tile_mae": suspect_tile_mae,
            "matched_ref": suspect_ref,
            "method": "gray32_mae+local_tile_diff",
            "unverifiable_refs": unverifiable_refs,
            "unverifiable_ref_count": len(unverifiable_refs),
        }
    out_meta: dict[str, Any] = {
        "checked_refs": len(local_refs),
        "method": "gray32_mae+local_tile_diff" if tile_check_triggered else "gray32_mae",
        "max_similarity": max_sim,
        "matched_ref": matched,
        "unverifiable_refs": unverifiable_refs,
        "unverifiable_ref_count": len(unverifiable_refs),
    }
    if max_tile_mae_at_hit is not None:
        out_meta["max_tile_mae"] = max_tile_mae_at_hit
    return True, out_meta


def commit_adapter_output(job: dict[str, Any], generated_png: Path) -> tuple[bool, str]:
    """按适配器类型执行后置回写（复刻 P2 调 batch_ops.py save-unit；动漫故事板补转纯灰）。"""
    adapter = str(job.get("adapter") or "generic")
    meta = job.get("meta") or {}
    if adapter == "video-recreation-p2":
        batch_ops = Path(__file__).resolve().parent / "batch_ops.py"
        if not batch_ops.is_file():
            return False, f"未找到复刻回写脚本: {batch_ops}"
        cmd = [
            sys.executable, str(batch_ops), "save-unit",
            "--jobs-file", str(meta["jobs_file"]),
            "--unit", str(meta["unit"]),
            "--tool-png", str(generated_png),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode != 0:
            return False, f"batch_ops.py save-unit 失败 (exit={res.returncode}): {(res.stderr or res.stdout)[-400:]}"
        return True, "已通过 batch_ops.py save-unit 归位并校验"

    if adapter == "anime-prompts" and meta.get("is_storyboard"):
        sb_ops = Path.home() / ".gemini" / "config" / "skills" / "anime-s3-storyboard-jimeng" / "scripts" / "storyboard_ops.py"
        if sb_ops.is_file():
            cmd = [sys.executable, str(sb_ops), "to-gray", str(generated_png)]
            res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if res.returncode != 0:
                return False, f"storyboard_ops.py to-gray 失败 (exit={res.returncode}): {(res.stderr or res.stdout)[-300:]}"
            return True, "故事板已自动转为 100% 纯灰"
    return True, "OK"
