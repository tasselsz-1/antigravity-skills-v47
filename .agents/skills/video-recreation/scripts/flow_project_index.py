#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V4.7 Google Flow 多 Project 索引、按项目隔离中性人物卡与确定性脱敏缓存模块 (flow_project_index.py)
- 维护 <在制工作区/第NN集>/flow_project_index.json：
  1) projects: 多 Project 台账（project_id / title / status / submitted_count / 50 段轮换阈值）
  2) neutral_role_aliases: 角色键到纯英文中性代号的稳定映射（严禁历史公众人物真名）
  3) project_characters: 按 project_id 隔离的中性人物卡表（role_key / neutral_name / entity_id / portrait_sha256）
  4) segment_projects: 片段归属表（segment_id -> project_id / media_id / status），支撑跨项目 1080p upscale 自动路由
  5) uploads: 确定性脱敏缓存与上传历史账本
- 提供工作区确定性脱敏缓存 neutral_refs_cache/<sha256_12>_<neutral_stem>.png（纯 ASCII、幂等复用）
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
from pathlib import Path
from typing import Any

from flow_traffic_guard import atomic_write_json, iso_now, load_json_safe

DEFAULT_ROTATE_EVERY_SEGMENTS = 50
UPLOAD_OPTIMIZE_THRESHOLD_BYTES = 512 * 1024  # > 512KB 的大图自动转高质量 JPEG 提速上传（保留小图与测试夹具原样）
UPLOAD_MAX_LONG_EDGE = 1920  # 1080p 满分辨率上限（9:16 -> 1080x1920 / 16:9 -> 1920x1080），匹配 720p/1080p 视频输入
UPLOAD_JPEG_QUALITY = 92
UPLOAD_JPEG_FALLBACK_QUALITY = 88
UPLOAD_TARGET_MAX_BYTES = 900 * 1024  # 颗粒度极高帧若 q92 仍 > 900KB 自动微调至 q88 稳控上传耗时
NEUTRAL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,31}$")
_CAMEL_TOKEN_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)|\d+")

_FORBIDDEN_HISTORY_SUBSTRINGS: tuple[str, ...] = (
    "yanghuimin",
    "huimin",
    "xiejinyuan",
    "jinyuan",
    "sunyuanliang",
    "yuanliang",
    "chiangkaishek",
    "kaishek",
    "songmeiling",
    "meiling",
    "zhangzizhong",
    "zizhong",
    "duyuesheng",
    "yuesheng",
)

_FORBIDDEN_HISTORY_TOKENS: frozenset[str] = frozenset({
    "yang",
    "huimin",
    "xie",
    "jinyuan",
    "sun",
    "yuanliang",
    "chiang",
    "jiang",
    "kaishek",
    "song",
    "meiling",
    "zhang",
    "zizhong",
    "du",
    "yuesheng",
})

_FORBIDDEN_ZH_HISTORY_NAMES: tuple[str, ...] = (
    "杨惠敏",
    "谢晋元",
    "孙元良",
    "蒋介石",
    "蒋中正",
    "宋美龄",
    "张自忠",
    "杜月笙",
)

DEFAULT_NEUTRAL_ROLE_MAP: dict[str, str] = {
    "杨惠敏": "RoleScoutA",
    "女童军同伴": "RoleScoutB",
    "谢晋元": "RoleOfficerA",
    "孙元良": "RoleCommanderA",
    "租界执勤交警": "RolePoliceA",
    "闸北难民孩童": "RoleChildA",
}


def sha256_file_hex(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def is_valid_neutral_character_name(name: str) -> tuple[bool, str]:
    """校验人物卡名称是否为纯英文中性代号（禁中文、禁 @/空格、禁历史公众人物真名）。"""
    s = str(name or "").strip()
    if not s:
        return False, "人物卡名称不能为空"
    if "@" in s:
        return False, f"人物卡名称禁止含 @ 符号: {s}"
    for zh in _FORBIDDEN_ZH_HISTORY_NAMES:
        if zh in s:
            return False, f"人物卡名称禁止出现历史人物姓名: {s}"
    if not NEUTRAL_NAME_RE.fullmatch(s):
        return False, f"人物卡名称必须为 2–32 位纯英文 ASCII 标识符（字母开头，仅含字母/数字/下划线）: {s}"
    compact = re.sub(r"[^a-z0-9]", "", s.lower())
    for bad in _FORBIDDEN_HISTORY_SUBSTRINGS:
        if bad in compact:
            return False, f"人物卡名称疑似包含历史公众人物姓名片段 '{bad}': {s}"
    tokens = {t.lower() for t in _CAMEL_TOKEN_RE.findall(s)}
    hit_tokens = sorted(tokens & _FORBIDDEN_HISTORY_TOKENS)
    if hit_tokens:
        return False, f"人物卡名称命中历史人物禁词 {hit_tokens}: {s}"
    return True, "OK"


def resolve_neutral_character_name(
    role_key: str,
    neutral_aliases: dict[str, str] | None = None,
    used_names: set[str] | None = None,
) -> str:
    """为角色键解析稳定、合规的纯英文中性代号。"""
    key = str(role_key or "").strip()
    used = set(used_names or set())
    aliases = neutral_aliases or {}

    for cand in (aliases.get(key, ""), DEFAULT_NEUTRAL_ROLE_MAP.get(key, ""), key):
        c = str(cand or "").strip()
        if not c:
            continue
        ok, _ = is_valid_neutral_character_name(c)
        if ok and c not in used:
            return c

    idx = 1
    while True:
        cand = f"RoleCast{idx:02d}"
        if cand not in used:
            return cand
        idx += 1


def sanitize_ascii_stem(raw: str, fallback: str = "ref") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw or "").strip()).strip("_-")
    if not cleaned:
        cleaned = fallback
    ok, _ = is_valid_neutral_character_name(cleaned.replace("-", "_"))
    if not ok:
        compact = re.sub(r"[^a-z0-9]", "", cleaned.lower())
        if any(bad in compact for bad in _FORBIDDEN_HISTORY_SUBSTRINGS):
            return fallback
    return cleaned[:48]


def _encode_optimized_upload_jpeg(
    src_path: Path,
    *,
    max_long_edge: int = UPLOAD_MAX_LONG_EDGE,
    jpeg_quality: int = UPLOAD_JPEG_QUALITY,
    fallback_quality: int = UPLOAD_JPEG_FALLBACK_QUALITY,
    target_max_bytes: int = UPLOAD_TARGET_MAX_BYTES,
) -> bytes | None:
    """将超大不透明本地帧压缩为高质量 JPEG（上限 1920 长边），含透明通道或非有效图像时返回 None 回退原文件。"""
    try:
        from PIL import Image, ImageOps
    except Exception:
        return None
    try:
        with Image.open(src_path) as raw_im:
            im = ImageOps.exif_transpose(raw_im)
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                alpha_min = im.convert("RGBA").getchannel("A").getextrema()[0]
                if alpha_min < 255:
                    return None
            rgb = im.convert("RGB")
            if max_long_edge > 0 and max(rgb.size) > max_long_edge:
                rgb.thumbnail((max_long_edge, max_long_edge), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=int(jpeg_quality), optimize=True)
            data = buf.getvalue()
            if (
                target_max_bytes > 0
                and len(data) > target_max_bytes
                and int(fallback_quality) < int(jpeg_quality)
            ):
                buf2 = io.BytesIO()
                rgb.save(buf2, format="JPEG", quality=int(fallback_quality), optimize=True)
                data2 = buf2.getvalue()
                if data2 and len(data2) < len(data):
                    data = data2
            return data if data.startswith(b"\xff\xd8\xff") else None
    except Exception:
        return None


def stage_neutral_ref_file(
    src_path: Path,
    cache_dir: Path,
    neutral_stem: str = "ref",
    *,
    optimize_upload: bool = True,
    max_long_edge: int = UPLOAD_MAX_LONG_EDGE,
    jpeg_quality: int = UPLOAD_JPEG_QUALITY,
    compress_threshold_bytes: int = UPLOAD_OPTIMIZE_THRESHOLD_BYTES,
) -> tuple[Path, str]:
    """
    将本地图片以确定性纯 ASCII 路径落盘至工作区 neutral_refs_cache/<sha256_12>_<neutral_stem><ext>：
    - 相同文件与相同 neutral_stem 幂等复用，零重复拷贝；
    - 绝不暴露原始中文或历史人物文件名；
    - 对 > 512KB 的不透明大图（如 4–7MB 无损 PNG）自动降采至 <= 1920 长边高质量 JPEG（.jpg），
      避免代理上传阻塞 60–92s / maseQ 超时；若原格式同名缓存已存在且哈希一致（已入库 gflow.db 复用），优先沿用防重复上传。
    """
    resolved = src_path.resolve()
    digest = sha256_file_hex(resolved)
    h12 = digest[:12]
    stem = sanitize_ascii_stem(neutral_stem, fallback="ref")
    raw_suf = resolved.suffix.lower()
    suffix = raw_suf if (raw_suf and raw_suf.isascii() and re.fullmatch(r"\.[a-z0-9]{1,6}", raw_suf)) else ".png"
    cache_dir.mkdir(parents=True, exist_ok=True)
    dst_path = (cache_dir / f"{h12}_{stem}{suffix}").resolve()

    src_size = resolved.stat().st_size
    if dst_path.is_file() and dst_path.stat().st_size == src_size:
        if sha256_file_hex(dst_path) == digest:
            return dst_path, digest

    if optimize_upload and compress_threshold_bytes > 0 and src_size > compress_threshold_bytes:
        opt_path = (cache_dir / f"{h12}_{stem}.jpg").resolve()
        if opt_path.is_file() and opt_path.stat().st_size > 0:
            try:
                with opt_path.open("rb") as fh:
                    head = fh.read(3)
                if head == b"\xff\xd8\xff":
                    return opt_path, sha256_file_hex(opt_path)
            except OSError:
                pass
        encoded = _encode_optimized_upload_jpeg(
            resolved,
            max_long_edge=max_long_edge,
            jpeg_quality=jpeg_quality,
        )
        if encoded and len(encoded) < src_size:
            tmp_opt = cache_dir / f".{opt_path.name}.{os.getpid()}.tmp"
            tmp_opt.write_bytes(encoded)
            os.replace(str(tmp_opt), str(opt_path))
            return opt_path, hashlib.sha256(encoded).hexdigest()

    tmp_path = cache_dir / f".{dst_path.name}.{os.getpid()}.tmp"
    shutil.copy2(str(resolved), str(tmp_path))
    os.replace(str(tmp_path), str(dst_path))
    return dst_path, digest


def default_project_index(
    episode: str = "",
    project_root: str = "",
    rotate_every_segments: int = DEFAULT_ROTATE_EVERY_SEGMENTS,
) -> dict[str, Any]:
    return {
        "version": 1,
        "episode": str(episode or ""),
        "project_root": str(project_root or ""),
        "rotate_every_segments": max(1, int(rotate_every_segments or DEFAULT_ROTATE_EVERY_SEGMENTS)),
        "active_project_id": "",
        "projects": {},
        "neutral_role_aliases": {},
        "project_characters": {},
        "segment_projects": {},
        "uploads": [],
        "updated_at": iso_now(),
    }


def load_project_index(
    index_path: Path,
    episode: str = "",
    project_root: str = "",
) -> dict[str, Any]:
    raw = load_json_safe(index_path, default=None)
    if not isinstance(raw, dict):
        return default_project_index(episode=episode, project_root=project_root)
    data = dict(raw)
    data.setdefault("version", 1)
    if episode and not data.get("episode"):
        data["episode"] = str(episode)
    if project_root and not data.get("project_root"):
        data["project_root"] = str(project_root)
    data.setdefault("rotate_every_segments", DEFAULT_ROTATE_EVERY_SEGMENTS)
    data.setdefault("active_project_id", "")
    data.setdefault("projects", {})
    data.setdefault("neutral_role_aliases", {})
    data.setdefault("project_characters", {})
    data.setdefault("segment_projects", {})
    data.setdefault("uploads", [])
    return data


def save_project_index(index_path: Path, index_data: dict[str, Any]) -> None:
    index_data["updated_at"] = iso_now()
    atomic_write_json(index_path, index_data)


def ensure_project_entry(
    index_data: dict[str, Any],
    project_id: str,
    *,
    title: str = "",
    status: str | None = None,
    activate: bool = False,
    archive_others: bool = False,
    note: str = "",
) -> dict[str, Any]:
    pid = str(project_id or "").strip()
    if not pid:
        raise ValueError("project_id 不能为空")
    projects = index_data.setdefault("projects", {})
    if archive_others:
        now_s = iso_now()
        for other_pid, pinfo in projects.items():
            if other_pid != pid and isinstance(pinfo, dict) and pinfo.get("status") == "active":
                pinfo["status"] = "archived"
                pinfo.setdefault("archived_at", now_s)

    entry = projects.get(pid)
    if not isinstance(entry, dict):
        entry = {
            "project_id": pid,
            "title": str(title or ""),
            "status": str(status or "active"),
            "submitted_count": 0,
            "created_at": iso_now(),
        }
        projects[pid] = entry
    else:
        if title:
            entry["title"] = str(title)
        if status is not None and str(status).strip():
            entry["status"] = str(status).strip()
    if note:
        entry["note"] = str(note)
    if entry.get("status") == "archived" and not entry.get("archived_at"):
        entry["archived_at"] = iso_now()

    if activate or not index_data.get("active_project_id"):
        index_data["active_project_id"] = pid
    index_data.setdefault("project_characters", {}).setdefault(pid, {})
    return entry


def record_project_character(
    index_data: dict[str, Any],
    project_id: str,
    *,
    role_key: str,
    neutral_name: str,
    entity_id: str,
    portrait_path: str,
    portrait_sha256: str,
    subject_path: str = "",
    subject_sha256: str = "",
    local_files: list[str] | None = None,
) -> dict[str, Any]:
    pid = str(project_id or "").strip()
    rk = str(role_key or "").strip()
    nn = str(neutral_name or "").strip()
    ok, reason = is_valid_neutral_character_name(nn)
    if not ok:
        raise ValueError(reason)
    ensure_project_entry(index_data, pid)
    pchars = index_data.setdefault("project_characters", {}).setdefault(pid, {})
    files = list(local_files or [])
    if portrait_path and portrait_path not in files:
        files.insert(0, portrait_path)
    if subject_path and subject_path not in files:
        files.append(subject_path)
    rec = {
        "role_key": rk,
        "neutral_name": nn,
        "entity_id": str(entity_id or "").strip(),
        "portrait_path": str(portrait_path or ""),
        "portrait_sha256": str(portrait_sha256 or ""),
        "subject_path": str(subject_path or ""),
        "subject_sha256": str(subject_sha256 or ""),
        "local_files": files,
        "created_at": iso_now(),
    }
    pchars[rk] = rec
    index_data.setdefault("neutral_role_aliases", {})[rk] = nn
    return rec


def get_project_characters(index_data: dict[str, Any], project_id: str) -> dict[str, dict[str, Any]]:
    pid = str(project_id or "").strip()
    if not pid:
        return {}
    pchars = (index_data.get("project_characters") or {}).get(pid)
    return dict(pchars) if isinstance(pchars, dict) else {}


def record_segment_project(
    index_data: dict[str, Any],
    segment_id: str,
    *,
    project_id: str,
    media_id: str = "",
    status: str = "DONE",
    increment_submitted: bool = False,
) -> None:
    sid = str(segment_id or "").strip()
    pid = str(project_id or "").strip()
    if not sid or not pid:
        return
    entry = ensure_project_entry(index_data, pid)
    seg_map = index_data.setdefault("segment_projects", {})
    prev = seg_map.get(sid) if isinstance(seg_map.get(sid), dict) else {}
    seg_map[sid] = {
        "project_id": pid,
        "media_id": str(media_id or prev.get("media_id") or ""),
        "status": str(status or prev.get("status") or "DONE"),
        "updated_at": iso_now(),
    }
    if increment_submitted:
        entry["submitted_count"] = int(entry.get("submitted_count") or 0) + 1
    else:
        owned = sum(
            1
            for info in seg_map.values()
            if isinstance(info, dict)
            and info.get("project_id") == pid
            and info.get("status") in ("DONE", "UPSCALED")
        )
        entry["submitted_count"] = max(int(entry.get("submitted_count") or 0), owned)


def resolve_segment_project_id(
    index_data: dict[str, Any] | None,
    segment_id: str,
    seg_state: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    explicit_project_id: str = "",
) -> str:
    """跨 Project 精确路由优先级：显式参数 > flow_project_index.segment_projects > state.segments[sid].project_id > state.flow_project_id。"""
    if str(explicit_project_id or "").strip():
        return str(explicit_project_id).strip()
    sid = str(segment_id or "").strip()
    if isinstance(index_data, dict):
        seg_rec = (index_data.get("segment_projects") or {}).get(sid)
        if isinstance(seg_rec, dict) and str(seg_rec.get("project_id") or "").strip():
            return str(seg_rec["project_id"]).strip()
    if isinstance(seg_state, dict) and str(seg_state.get("project_id") or "").strip():
        return str(seg_state["project_id"]).strip()
    if isinstance(state, dict) and str(state.get("flow_project_id") or "").strip():
        return str(state["flow_project_id"]).strip()
    return ""


def record_upload_entries(
    index_data: dict[str, Any],
    records: list[dict[str, Any]],
    *,
    project_id: str = "",
    segment_id: str = "",
) -> None:
    uploads = index_data.setdefault("uploads", [])
    now_s = iso_now()
    for r in records:
        if not isinstance(r, dict):
            continue
        uploads.append({
            "sha256": str(r.get("sha256") or ""),
            "cache_path": str(r.get("cache_path") or ""),
            "cache_filename": str(r.get("cache_filename") or ""),
            "source_path": str(r.get("source_path") or ""),
            "kind": str(r.get("kind") or "ref"),
            "project_id": str(project_id or r.get("project_id") or ""),
            "segment_id": str(segment_id or r.get("segment_id") or ""),
            "recorded_at": now_s,
        })


def sync_index_from_state(
    index_data: dict[str, Any],
    state: dict[str, Any],
    *,
    plan: dict[str, Any] | None = None,
    role_aliases: dict[str, str] | None = None,
    rotate_every_segments: int | None = None,
) -> dict[str, Any]:
    """纯本地无损同步：将 state 中的项目、已完成片段归属与角色中性代号映射合入 flow_project_index.json。"""
    if rotate_every_segments is not None and int(rotate_every_segments) > 0:
        index_data["rotate_every_segments"] = int(rotate_every_segments)

    aliases = index_data.setdefault("neutral_role_aliases", {})
    if role_aliases:
        for rk, nn in role_aliases.items():
            ok, reason = is_valid_neutral_character_name(nn)
            if not ok:
                raise ValueError(f"角色别名 {rk} -> {nn} 非法: {reason}")
            aliases[str(rk).strip()] = str(nn).strip()

    # 为计划或 state 中已知角色补全合规中性代号（不覆写用户已有配置）
    known_roles: list[str] = []
    for card in ((plan or {}).get("flow_character_cards") or []):
        rk = str(card.get("role_id") or card.get("role_name") or "").strip()
        if rk and rk not in known_roles:
            known_roles.append(rk)
    for rk in (state.get("characters") or {}).keys():
        s = str(rk).strip()
        if s and s not in known_roles:
            known_roles.append(s)
    used_names = set(aliases.values())
    for rk in known_roles:
        if rk not in aliases:
            nn = resolve_neutral_character_name(rk, aliases, used_names=used_names)
            aliases[rk] = nn
            used_names.add(nn)

    state_pid = str(state.get("flow_project_id") or "").strip()
    if state_pid:
        ep = str(index_data.get("episode") or (plan or {}).get("episode") or "")
        proj_name = Path(str(index_data.get("project_root") or (plan or {}).get("project_root") or "FlowProject")).name
        default_title = f"{proj_name}-{ep}" if ep else proj_name
        ensure_project_entry(index_data, state_pid, title=default_title)

    # 同步所有 DONE / UPSCALED 片段归属（不覆盖已有更具体的 segment_projects 归属）
    seg_projects = index_data.setdefault("segment_projects", {})
    for sid, sinfo in sorted((state.get("segments") or {}).items()):
        if not isinstance(sinfo, dict):
            continue
        st = str(sinfo.get("status") or "")
        if st not in ("DONE", "UPSCALED"):
            continue
        existing = seg_projects.get(sid) if isinstance(seg_projects.get(sid), dict) else {}
        seg_pid = str(sinfo.get("project_id") or existing.get("project_id") or state_pid).strip()
        if seg_pid:
            record_segment_project(
                index_data,
                sid,
                project_id=seg_pid,
                media_id=str(sinfo.get("media_id") or existing.get("media_id") or ""),
                status=st,
                increment_submitted=False,
            )

    # 若 state.characters 里已有中性合规人物卡且归属明确，按项目同步（历史中文真名旧卡仅保留于 state，不污染新中性卡表）
    for rk, cinfo in (state.get("characters") or {}).items():
        if not isinstance(cinfo, dict):
            continue
        cid_pid = str(cinfo.get("project_id") or state_pid).strip()
        nn = str(cinfo.get("neutral_name") or "").strip()
        eid = str(cinfo.get("entity_id") or "").strip()
        if cid_pid and nn and eid:
            ok, _ = is_valid_neutral_character_name(nn)
            if ok and rk not in get_project_characters(index_data, cid_pid):
                lfiles = list(cinfo.get("local_files") or [])
                p_path = str(cinfo.get("portrait_path") or (lfiles[0] if lfiles else ""))
                s_path = str(cinfo.get("subject_path") or (lfiles[1] if len(lfiles) > 1 else ""))
                p_sha = str(cinfo.get("portrait_sha256") or "")
                if not p_sha and p_path and Path(p_path).is_file():
                    p_sha = sha256_file_hex(Path(p_path))
                s_sha = str(cinfo.get("subject_sha256") or "")
                if not s_sha and s_path and Path(s_path).is_file():
                    s_sha = sha256_file_hex(Path(s_path))
                record_project_character(
                    index_data,
                    cid_pid,
                    role_key=rk,
                    neutral_name=nn,
                    entity_id=eid,
                    portrait_path=p_path,
                    portrait_sha256=p_sha,
                    subject_path=s_path,
                    subject_sha256=s_sha,
                    local_files=lfiles,
                )

    return index_data


def summarize_project_index(index_data: dict[str, Any]) -> dict[str, Any]:
    active_pid = str(index_data.get("active_project_id") or "")
    rotate_cap = int(index_data.get("rotate_every_segments") or DEFAULT_ROTATE_EVERY_SEGMENTS)
    projects_summary: dict[str, Any] = {}
    for pid, info in (index_data.get("projects") or {}).items():
        if not isinstance(info, dict):
            continue
        sub_cnt = int(info.get("submitted_count") or 0)
        projects_summary[pid] = {
            "title": info.get("title", ""),
            "status": info.get("status", "active"),
            "submitted_count": sub_cnt,
            "rotation_due": sub_cnt >= rotate_cap,
            "neutral_characters": len(get_project_characters(index_data, pid)),
        }
    return {
        "active_project_id": active_pid,
        "rotate_every_segments": rotate_cap,
        "projects": projects_summary,
        "mapped_segments": len(index_data.get("segment_projects") or {}),
        "neutral_role_aliases": dict(index_data.get("neutral_role_aliases") or {}),
        "upload_records": len(index_data.get("uploads") or []),
    }
