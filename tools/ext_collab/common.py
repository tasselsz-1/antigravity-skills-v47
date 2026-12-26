"""Shared path resolution, atomic IO, SHA-256, and episode state scanner."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

try:
    from tools.core.aspect_contract import (
        EffectiveRequest,
        ProjectPreference,
        detect_project_preference as _core_detect_project_preference,
        normalize_aspect_ratio as _core_normalize_aspect_ratio,
        ratio_to_float as _core_ratio_to_float,
    )
except ModuleNotFoundError:
    from core.aspect_contract import (
        EffectiveRequest,
        ProjectPreference,
        detect_project_preference as _core_detect_project_preference,
        normalize_aspect_ratio as _core_normalize_aspect_ratio,
        ratio_to_float as _core_ratio_to_float,
    )

GEMINI_APP_URL = "https://gemini.google.com/app"
_GEMINI_ALLOWED_PATH = re.compile(r"^/(?:u/\d+/)?(?:app|(?:gem|notebook)/[A-Za-z0-9_-]{4,128})/?\Z")


def validate_gemini_gem_url(raw: Any) -> str | None:
    """Validate an optional Gemini web / Gem / Notebook URL under strict host/path rules."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("审图链接须为字符串")
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned) > 512 or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("审图链接包含非法空白或超长字符")
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme.lower() != "https"
        or parsed.netloc.lower() != "gemini.google.com"
        or parsed.query
        or parsed.fragment
        or not _GEMINI_ALLOWED_PATH.fullmatch(parsed.path)
    ):
        raise ValueError("审图链接须为 https://gemini.google.com/notebook/...、/gem/... 或 /app")
    normalized_path = parsed.path.rstrip("/") or "/app"
    return f"https://gemini.google.com{normalized_path}"


@dataclass(frozen=True)
class EpisodePaths:
    project_dir: Path
    episode: str
    work_dir: Path
    analysis_dir: Path
    delivery_dir: Path
    handoff_dir: Path
    batches_dir: Path
    gate_status_dir: Path


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def make_run_id(prefix: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}_{stamp}"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest().upper()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def read_json(
    path: Path,
    default: Any = None,
    *,
    tolerate_decode_error: bool = False,
) -> Any:
    for attempt in range(5):
        if not path.is_file():
            return default
        try:
            with path.open("r", encoding="utf-8-sig") as f:
                return json.load(f)
        except OSError as exc:
            if getattr(exc, "winerror", None) in (5, 32, 33) and attempt < 4:
                time.sleep(0.02 * (attempt + 1))
                continue
            if tolerate_decode_error:
                return default
            raise
        except json.JSONDecodeError:
            if tolerate_decode_error:
                return default
            raise
    return default


def write_text_atomic(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 4:
                    raise
                time.sleep(.05 * (attempt + 1))
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return path


def write_json_atomic(path: Path, data: Any) -> Path:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    return write_text_atomic(path, text)


_PROFILE_ASPECT_DEFAULTS: dict[str, str] = {
    "historical_9x16": "9:16",
    "16x9_to_9x16": "9:16",
    "historical_16x9": "16:9",
    "16x9_to_16x9": "16:9",
}


def normalize_aspect_ratio(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    return _core_normalize_aspect_ratio(raw, allow_auto=False)


def is_vertical_aspect_ratio(aspect_ratio: str | None) -> bool:
    val = _core_ratio_to_float(normalize_aspect_ratio(aspect_ratio))
    return val is not None and val < 1.0


def _extract_aspect_from_mapping(data: Any, *, include_visual_lens: bool = False) -> str | None:
    if not isinstance(data, Mapping):
        return None
    for key in ("aspect_ratio", "target_aspect_ratio", "画幅比例", "画幅"):
        norm = normalize_aspect_ratio(data.get(key))
        if norm:
            return norm
    for nest_key in ("project", "spec", "global_settings", "style", "visual_genes", "meta"):
        sub = data.get(nest_key)
        if isinstance(sub, Mapping):
            hit = _extract_aspect_from_mapping(sub, include_visual_lens=False)
            if hit:
                return hit
    if include_visual_lens:
        genes = data.get("visual_genes")
        if isinstance(genes, Mapping):
            norm = normalize_aspect_ratio(genes.get("镜"))
            if norm:
                return norm
    return None


def resolve_project_aspect_preference(
    paths: EpisodePaths,
    *,
    reg_json: dict[str, Any] | None = None,
    bible: dict[str, Any] | None = None,
    style_cast: dict[str, Any] | None = None,
) -> ProjectPreference:
    """Resolve Layer-1 ProjectPreference using AspectContract with 0agy precedence:
    global registry -> episode bible -> style_and_cast (incl. visual_genes.镜) -> core fallback files.
    """
    chain: list[dict[str, str]] = []
    warnings: list[str] = []
    chosen_ratio: str | None = None
    chosen_source = "none"

    def _record(layer: str, path_str: str, val: str | None) -> None:
        nonlocal chosen_ratio, chosen_source
        chain.append({"layer": layer, "path": path_str, "value": val or ""})
        if val and chosen_ratio is None:
            chosen_ratio = val
            chosen_source = layer
        elif val and chosen_ratio and val != chosen_ratio:
            warnings.append(
                f"项目画幅配置冲突：{chosen_source}={chosen_ratio} vs {layer}={val}（按优先级保留 {chosen_ratio}）"
            )

    reg_fp = paths.project_dir / "全局设定" / "全剧世界观与角色注册表.json"
    reg = reg_json
    if reg is None and reg_fp.is_file():
        loaded = read_json(reg_fp, None, tolerate_decode_error=True)
        if isinstance(loaded, dict):
            reg = loaded
    if isinstance(reg, Mapping):
        _record("project.global_registry", str(reg_fp), _extract_aspect_from_mapping(reg))

    bible_fp = paths.work_dir / "episode_director_bible.json"
    ep_bible = bible
    if ep_bible is None and bible_fp.is_file():
        loaded = read_json(bible_fp, None, tolerate_decode_error=True)
        if isinstance(loaded, dict):
            ep_bible = loaded
    if isinstance(ep_bible, Mapping):
        _record("work_dir.episode_director_bible", str(bible_fp), _extract_aspect_from_mapping(ep_bible))

    style_fp = paths.work_dir / "style_and_cast.json"
    ep_style = style_cast
    if ep_style is None and style_fp.is_file():
        loaded = read_json(style_fp, None, tolerate_decode_error=True)
        if isinstance(loaded, dict):
            ep_style = loaded
    if isinstance(ep_style, Mapping):
        _record(
            "work_dir.style_and_cast",
            str(style_fp),
            _extract_aspect_from_mapping(ep_style, include_visual_lens=True),
        )

    # Supplement with core AspectContract detection (e.g., 分集索引.json, project_dir/style_and_cast.json)
    core_pref = _core_detect_project_preference(paths.project_dir, paths.work_dir)
    seen_layers = {entry["layer"] for entry in chain}
    for item in core_pref.source_chain:
        layer = item.get("layer", "")
        if layer in seen_layers:
            continue
        _record(layer, item.get("path", ""), normalize_aspect_ratio(item.get("value")))
    for w in core_pref.warnings:
        if w not in warnings and "项目画幅配置冲突" not in w:
            warnings.append(w)

    return ProjectPreference(
        aspect_ratio=chosen_ratio,
        source=chosen_source,
        source_chain=chain,
        warnings=warnings,
    )


def resolve_explicit_project_aspect_ratio(
    paths: EpisodePaths,
    *,
    reg_json: dict[str, Any] | None = None,
    bible: dict[str, Any] | None = None,
    style_cast: dict[str, Any] | None = None,
) -> str | None:
    """Resolve explicitly configured project aspect ratio, or None if unconfigured."""
    return resolve_project_aspect_preference(
        paths,
        reg_json=reg_json,
        bible=bible,
        style_cast=style_cast,
    ).aspect_ratio


def resolve_effective_aspect_request(
    paths: EpisodePaths,
    *,
    explicit_aspect: Any = None,
    profile: str | None = None,
    reg_json: dict[str, Any] | None = None,
    bible: dict[str, Any] | None = None,
    style_cast: dict[str, Any] | None = None,
    default: str = "16:9",
) -> EffectiveRequest:
    """Resolve Layer-2 EffectiveRequest: explicit_aspect > profile > ProjectPreference > default."""
    warnings: list[str] = []
    chain: list[dict[str, str]] = []

    norm_explicit = normalize_aspect_ratio(explicit_aspect) if explicit_aspect is not None else None
    if explicit_aspect not in (None, "") and norm_explicit is None:
        raise ValueError(f"Invalid explicit aspect ratio: {explicit_aspect!r}")

    norm_profile: str | None = None
    profile_key = str(profile or "").strip().lower()
    if profile_key:
        norm_profile = _PROFILE_ASPECT_DEFAULTS.get(profile_key) or normalize_aspect_ratio(profile_key)

    pref = resolve_project_aspect_preference(
        paths,
        reg_json=reg_json,
        bible=bible,
        style_cast=style_cast,
    )
    warnings.extend(pref.warnings)
    norm_default = normalize_aspect_ratio(default) or "16:9"

    if norm_explicit and norm_profile and norm_explicit != norm_profile:
        warnings.append(
            f"ASPECT_OVERRIDE_CONFLICT: explicit_aspect={norm_explicit!r} overrides profile={profile_key!r} ({norm_profile!r})"
        )

    candidates = [
        ("explicit_aspect", norm_explicit, True),
        (f"profile({profile_key})" if profile_key else "profile", norm_profile, True),
        (f"project_preference({pref.source})", pref.aspect_ratio, False),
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


def resolve_project_aspect_ratio(
    paths: EpisodePaths,
    *,
    reg_json: dict[str, Any] | None = None,
    bible: dict[str, Any] | None = None,
    style_cast: dict[str, Any] | None = None,
    default: str = "16:9",
    explicit_aspect: Any = None,
    profile: str | None = None,
) -> str:
    """Resolve target aspect ratio from explicit/profile -> global registry -> episode bible -> style_and_cast -> default."""
    return resolve_effective_aspect_request(
        paths,
        explicit_aspect=explicit_aspect,
        profile=profile,
        reg_json=reg_json,
        bible=bible,
        style_cast=style_cast,
        default=default,
    ).aspect_ratio


def build_aspect_ratio_framing_guidance(aspect_ratio: str, *, for_audit: bool = False) -> str:
    """Return authoritative target-aspect-ratio & story-driven reframing instructions."""
    ar = normalize_aspect_ratio(aspect_ratio) or "16:9"
    if not is_vertical_aspect_ratio(ar):
        if for_audit:
            return f"目标画幅锁定为 `{ar}`：核查所有待审单元的画幅声明与 `{ar}` 一致，构图与人数对齐原片参考帧。"
        return f"目标画幅锁定为 `{ar}`：所有单元的 `aspect_ratio` 字段与 `image_prompt` 第 1 槽均须声明 `{ar}`。"
    if for_audit:
        return (
            f"目标画幅锁定为 **`{ar}` 竖屏**（审图拼板保留完整横屏原片参考帧以呈现完整剧情上下文，不做硬裁剪）：\n"
            f"1. **画幅红线**：所有待审单元的 `aspect_ratio`（Stage A）及 `image_prompt` 第 1 槽必须声明 `{ar}` 竖屏构图；若错写为 `16:9` 直接判 `FAIL`（`aspect_ratio_mismatch`）。\n"
            f"2. **按剧情 `{ar}` 竖屏重构图判定（非机械居中裁剪）**：横屏原片转 `{ar}` 是围绕本镜头剧情焦点、人物关系、关键动作/道具与竖屏纵深做电影级重构图，严禁按机械居中硬裁或死套横屏最外侧边缘判错——横屏最左/最右与剧情无关的边缘裁切半肩/衣袖残影在 `{ar}` 竖屏中合理省略**不判错**；但核心剧情人物、有效后景空间以及群像大场面（如沙盘围桌、列队、战场）应有的密集规模感不得偷懒流失，且 `exact_person_count`、`subjects_inventory` 与 `STRICTLY N PERSON(S)` 必须三者严格自洽。"
        )
    return (
        f"目标画幅硬锁为 **`{ar}` 竖屏**（优先于模板中的默认 `16:9` 示例）：\n"
        f"- Stage A 全部单元的 `aspect_ratio` 字段必须精确填写 `\"{ar}\"`，且所有 Stage A / W3 的 `image_prompt` 第 1 槽必须写明 `{ar}` vertical framing（严禁写 `16:9` / `widescreen`）。\n"
        f"- **横屏原片转 `{ar}` 竖屏重构图铁律（非机械居中裁剪）**：若原片视频与净参考帧为横屏宽银幕，严禁机械居中硬切左右；必须围绕本镜头的核心剧情焦点、人物互动张力、关键动作/道具与空间纵深重新组织 `{ar}` 竖屏电影构图（双人对手戏保住核心人物互动与有效后景层次；群像/指挥部大场面在竖屏纵深中保持与原片一致的密集人群规模，不得把十几二十人的大场面偷懒缩成孤零零几个人）。\n"
        f"- `exact_person_count`、`subjects_inventory` 与 `STRICTLY N PERSON(S)` 须如实对应**按剧情重构后的 `{ar}` 竖屏有效入画人数**，三者严格自洽。"
    )


def _validate_episode_name(value: str) -> str:
    cleaned = str(value or "").strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or Path(cleaned).is_absolute()
        or Path(cleaned).name != cleaned
    ):
        raise ValueError(f"episode 必须是单一分集目录名，禁止路径分隔符或遍历组件：{value!r}")
    return cleaned


def resolve_episode_paths(
    episode_dir: str | Path | None = None,
    project_dir: str | Path | None = None,
    episode: str | None = None,
    out_dir: str | Path | None = None,
) -> EpisodePaths:
    if episode_dir:
        raw = Path(episode_dir).resolve()
        ep = _validate_episode_name(episode or raw.name)
        parts = raw.parts
        proj: Path | None = None
        if len(parts) >= 4 and parts[-3] == "中间文件" and parts[-2] in ("在制工作区", "原片分析"):
            proj = raw.parents[2]
        elif len(parts) >= 3 and parts[-2] == "分集":
            proj = raw.parents[1]
        elif project_dir:
            proj = Path(project_dir).resolve()
        else:
            proj = raw.parent
    elif project_dir and episode:
        proj = Path(project_dir).resolve()
        ep = _validate_episode_name(episode)
    else:
        raise ValueError("必须提供 --episode-dir 或同时提供 --project-dir 与 --episode")

    work_dir = proj / "中间文件" / "在制工作区" / ep
    analysis_dir = proj / "中间文件" / "原片分析" / ep
    delivery_dir = proj / "分集" / ep
    handoff_dir = Path(out_dir).resolve() if out_dir else (work_dir / "_ext_handoff")
    return EpisodePaths(
        project_dir=proj,
        episode=ep,
        work_dir=work_dir,
        analysis_dir=analysis_dir,
        delivery_dir=delivery_dir,
        handoff_dir=handoff_dir,
        batches_dir=work_dir / "生成批次",
        gate_status_dir=proj / "中间文件" / "索引与制作记录" / "交付自查状态",
    )


def _count_files(directory: Path, pattern: str) -> int:
    return sum(1 for _ in directory.glob(pattern)) if directory.is_dir() else 0


def _read_json_for_scan(path: Path, default: Any, invalid_files: list[str]) -> Any:
    if not path.is_file():
        return default
    try:
        return read_json(path, default)
    except (json.JSONDecodeError, OSError):
        invalid_files.append(str(path))
        return default


def _read_gate_passed(path: Path, invalid_files: list[str] | None = None) -> bool:
    data = (
        _read_json_for_scan(path, {}, invalid_files)
        if invalid_files is not None
        else read_json(path, {}, tolerate_decode_error=True)
    )
    if not isinstance(data, dict):
        return False
    return bool(data.get("passed")) or str(data.get("status", "")).upper() == "PASS"


def _scan_micro_scenes(paths: EpisodePaths, invalid_files: list[str] | None = None) -> dict[str, Any]:
    inv = invalid_files if invalid_files is not None else []
    bible = _read_json_for_scan(paths.work_dir / "episode_director_bible.json", {}, inv) or {}
    if not isinstance(bible, dict):
        bible = {}
    expected: list[str] = []
    if isinstance(bible.get("micro_scenes"), list):
        for item in bible["micro_scenes"]:
            if isinstance(item, dict):
                mid = item.get("micro_scene_id") or item.get("id")
                if mid:
                    expected.append(str(mid))
    found_files = sorted(
        list(paths.work_dir.glob("scene_prompts_s*.json"))
        + list(paths.work_dir.glob("ms_*.json"))
    )
    completed_ids: list[str] = []
    for fp in found_files:
        doc = _read_json_for_scan(fp, {}, inv)
        mid = doc.get("micro_scene_id") if isinstance(doc, dict) else None
        completed_ids.append(str(mid or fp.stem))
    pending = [m for m in expected if m not in completed_ids]
    return {
        "expected": expected,
        "files": [fp.name for fp in found_files],
        "completed_ids": completed_ids,
        "pending_ids": pending,
        "ready": bool(found_files) and not pending,
    }


def _scan_batches(paths: EpisodePaths, invalid_files: list[str] | None = None) -> dict[str, Any]:
    inv = invalid_files if invalid_files is not None else []
    items: list[dict[str, Any]] = []
    if paths.batches_dir.is_dir():
        for bdir in sorted(p for p in paths.batches_dir.iterdir() if p.is_dir() and p.name.startswith("批次")):
            jobs_doc = _read_json_for_scan(bdir / "jobs.json", {}, inv)
            job_list = jobs_doc.get("jobs", jobs_doc) if isinstance(jobs_doc, dict) else jobs_doc
            job_count = len(job_list) if isinstance(job_list, list) else 0
            saved = sum(1 for p in bdir.glob("*/result.json"))
            qc_batch_dir = paths.handoff_dir / "p2_qc" / bdir.name
            qc_pages_done = (
                _count_files(qc_batch_dir, "page_*_review.json")
                + _count_files(qc_batch_dir / "round1", "page_*_review.json")
                + _count_files(qc_batch_dir / "round2", "page_*_review.json")
            )
            has_flow_state = any(
                (cand / "flow_image_state.json").is_file()
                for cand in (bdir, bdir / "_flow_work", bdir / "flow_work")
            )
            has_qc_manifest = any(
                fp.is_file()
                for fp in (
                    bdir / "qc_review" / "qc_manifest.json",
                    bdir / "qc_manifest.json",
                    bdir / "_flow_work" / "qc_review" / "qc_manifest.json",
                )
            )
            has_qc_result = any(
                fp.is_file()
                for fp in (
                    bdir / "qc_review" / "qc_result.json",
                    bdir / "qc_result.json",
                    bdir / "_flow_work" / "qc_review" / "qc_result.json",
                )
            )
            items.append({
                "batch_id": bdir.name,
                "job_count": job_count,
                "saved_results": saved,
                "has_flow_state": has_flow_state,
                "has_qc_manifest": has_qc_manifest,
                "has_qc_result": has_qc_result,
                "has_batch_audit": (bdir / "批次审核结论.json").is_file(),
                "has_remedy_jobs": (bdir / "remedy_jobs.json").is_file(),
                "has_fallback_jobs": (bdir / "fallback_jobs.json").is_file(),
                "qc_pages_reviewed": qc_pages_done,
                "finalized": (bdir / "finalize_receipt.json").is_file(),
            })
    pending = [b["batch_id"] for b in items if not b["finalized"]]
    return {
        "window_plan_exists": (paths.work_dir / "window_plan.json").is_file(),
        "total_batches": len(items),
        "finalized_batches": len(items) - len(pending),
        "pending_batches": pending,
        "all_finalized": bool(items) and not pending,
        "items": items,
    }


def _determine_next(paths: EpisodePaths, st: dict[str, Any]) -> tuple[str, str, str]:
    ep_arg = f'"{paths.work_dir}"'
    if not st["w1"]["ready"]:
        return ("W1_COLAB_SPLIT", "先完成本地/Colab P1-W1 物理切分、ASR 与净参考抽帧", "执行视频复刻 P1-W1 (init / cloud_pipeline / clean-source-frames / build-storyboards)")
    if not st["w2"]["ready"]:
        return ("W2_AI_STUDIO_BIBLE", "打包原片母本与切点投喂 AI Studio 反推导演圣经与 Stage A", f"python tools/ext_collab/ext_bridge.py autopilot --episode-dir {ep_arg}")
    if not st["w2"]["cuts_csv"] or not st["w2"]["segment_videos_count"]:
        return ("W2_CUTS", "核验 W2 段界并物化 W3 输入", f"python tools/ext_collab/ext_bridge.py autopilot --episode-dir {ep_arg}")
    if not st["w3"]["ready"]:
        return ("W3_AI_STUDIO_PROMPTS", "按微场次打包投喂 AI Studio 编写双轨提示词", f"python tools/ext_collab/ext_bridge.py autopilot --episode-dir {ep_arg}")
    if not st["p1_audit"]["passed"]:
        return ("P1_GEMINI_DESKTOP_AUDIT", "离线体检后打包图板交 Gemini 桌面端独立盲审并合流盖章", f"python tools/ext_collab/ext_bridge.py validate-p1 --episode-dir {ep_arg}")
    if not st["w4"]["ready"]:
        return ("W4_MERGE_AND_GATE", "本地/Codex 合稿三表、生成待生图帧清单并跑脚本对齐终检", "执行 P1-W4 合稿与 batch_ops.py verify-script-alignment --require-visual-audit")
    if not st["p2"]["window_plan_exists"] or st["p2"]["total_batches"] == 0:
        return ("P2_PLAN_BATCHES", "本地/Codex 跑 plan-batches 与 build-char-sheets 物化 P2 批次", "执行 batch_ops.py plan-batches 与 build-char-sheets")
    if not st["p2"]["all_finalized"]:
        nxt = st["p2"]["pending_batches"][0]
        b = next(x for x in st["p2"]["items"] if x["batch_id"] == nxt)
        if not b["has_flow_state"] and b["saved_results"] < b["job_count"]:
            return ("P2_FLOW_GENERATE", f"使用 Flow 0 积分 4x 本地脚本跑 {nxt} 生图", "等待外部 P2 生图执行器接入")
        if not b["has_batch_audit"]:
            return ("P2_GEMINI_DESKTOP_QC", f"为 {nxt} 合成单单元对比图板交 Gemini 桌面端选优双检并双写结论", f"python tools/ext_collab/ext_bridge.py pack-p2-qc --episode-dir {ep_arg} --batch {nxt}")
        return ("P2_FINALIZE_BATCH", f"对 {nxt} 执行补救/校验与 batch_ops.py finalize 归位", f"执行 batch_ops.py finalize ({nxt})")
    if not st["p3_p4"]["phase3_passed"]:
        return ("P3_DUBBING_AND_DELIVERY", "本地/Codex 执行第三棒云端配音、投喂手册与九项静态终检", "执行视频复刻 P3 全程（Colab 云端配音 + 九项静态核验）")
    if not st["p3_p4"]["fcpxml_exists"]:
        return ("P4A_VIDEO_VSR_FCPXML", "本地/Codex 执行 P4-0 出片与 P4A 超分/时间线生成", "执行视频复刻 P4-0 与 P4A")
    if not st["p3_p4"]["phase4b_passed"]:
        return ("P4B_MASTER_VERIFY_SEAL", "本地/Codex 执行 P4B 成片母带终检与人工回看封板", "执行视频复刻 P4B 终检封板")
    return ("EPISODE_COMPLETE", "本集 P1–P4 全部门禁已通过", "无需继续，可归档本集交付物")



def _autopilot_status(paths, state):
    from ext_collab.autopilot_state import Checkpoint

    path = paths.handoff_dir / "autopilot" / "checkpoint.json"
    if not path.is_file():
        return None
    cp = Checkpoint(path, str(paths.work_dir))
    steps = cp.data["steps"]
    completed = lambda key: cp.get(key).get("status") == "COMPLETE"
    open_step = next((key for key, value in steps.items()
                      if value.get("status") in ("AWAITING_HUMAN_REPLY", "PENDING_SUBMISSION", "REPAIR_READY",
                                                 "VISUAL_REJECTED", "CANDIDATE_REJECTED")), None)
    repair_scope = next((scope for scope, record in cp.data.get("repairs", {}).items()
                         if record.get("status") in ("APPLYING", "AWAITING_REPLY")), None)
    if repair_scope is None and open_step and cp.get(open_step).get("status") == "VISUAL_REJECTED":
        scope = open_step.split(".", 1)[1]
        if scope not in cp.data.get("repairs", {}):
            repair_scope = scope
    if repair_scope:
        next_step = f"p1_repair.{repair_scope}"
    elif open_step:
        next_step = open_step
    elif not completed("w2"):
        next_step = "w2"
    elif not completed("w2_cuts"):
        next_step = "w2_cuts"
    elif not all(completed(f"w3.{scope}") for scope in state["w3"]["expected"]):
        next_step = "w3"
    elif not completed("p1_validate"):
        next_step = "p1_validate"
    elif not completed("p1_merge"):
        next_step = "p1_audit" if not all(completed(f"p1_audit.{scope}") for scope in
                                        ["stage_a", *state["w3"]["expected"]]) else "p1_merge"
    elif not completed("p1_stamp"):
        next_step = "p1_stamp" if state["w4"]["manifest_unit_count"] else "P1_W4_MANIFEST_REQUIRED"
    else:
        next_step = "P2_FLOW_SLOT_EXTERNAL"
    suffix = f' --episode-dir "{paths.work_dir}" --out-dir "{paths.handoff_dir}"'
    options = cp.data.get("resume_options", {})
    if repair_scope:
        cmd = f"autopilot-repair --scope {repair_scope}"
        repair_record = cp.data.get("repairs", {}).get(repair_scope, {})
        account = repair_record.get("account") or options.get("account") or "main"
        model = repair_record.get("model")
        cmd += f" --account {account}" + (f' --aistudio-model "{model}"' if model else "")
    elif next_step == "P2_FLOW_SLOT_EXTERNAL":
        cmd = ""
    else:
        cmd = "autopilot"
        for option, value in options.items():
            if value is True:
                cmd += " --" + option.replace("_", "-")
            elif value not in (None, False, ""):
                cmd += f' --{option.replace("_", "-")} "{value}"'
    return {
        "checkpoint": str(path), "next_step": next_step,
        "steps": {key: {"status": row.get("status"), "attempt": row.get("attempt"),
                        "pending_submission": bool(row.get("pending_submission"))} for key, row in steps.items()},
        "next_command": f"python tools/ext_collab/ext_bridge.py {cmd}{suffix}" if cmd else "",
    }


def scan_episode_state(paths: EpisodePaths) -> dict[str, Any]:
    ep = paths.episode
    w1 = {
        "phase1_colab_done": (paths.analysis_dir / "phase1_colab_done.json").is_file(),
        "shots_json": (paths.analysis_dir / "物理切点清单.json").is_file(),
        "asr_json": (paths.analysis_dir / "asr_transcript.json").is_file() or (paths.work_dir / "asr_transcript.json").is_file(),
        "cfr_video": (paths.analysis_dir / "正片母本_CFR.mp4").is_file(),
        "storyboard_index": (paths.analysis_dir / "storyboard_grids" / "storyboard_index.json").is_file(),
        "ref_clean_frames_count": _count_files(paths.analysis_dir / "ref_clean_frames", "*.*"),
    }
    w1["ready"] = bool(w1["shots_json"] and w1["cfr_video"] and w1["asr_json"] and w1["ref_clean_frames_count"] > 0)

    w2 = {
        "cuts_csv": (paths.work_dir / "cuts.csv").is_file() or (paths.analysis_dir / "cuts.csv").is_file(),
        "bible_json": (paths.work_dir / "episode_director_bible.json").is_file(),
        "style_and_cast": (paths.work_dir / "style_and_cast.json").is_file(),
        "segment_videos_count": _count_files(paths.delivery_dir / "原视频段落", "segment_*.mp4"),
    }
    w2["stage_a"] = (paths.work_dir / "stage_a_prompts.json").is_file()
    w2["ready"] = bool(w2["bible_json"] and w2["style_and_cast"] and w2["stage_a"])

    invalid_json_files: list[str] = []
    w3 = _scan_micro_scenes(paths, invalid_json_files)

    audit_path = paths.work_dir / "prompt_visual_audit.json"
    if not audit_path.is_file():
        audit_path = paths.delivery_dir / "prompt_visual_audit.json"
    audit_doc = _read_json_for_scan(audit_path, {}, invalid_json_files) or {}
    audit_units = audit_doc.get("units") if isinstance(audit_doc, dict) else None
    audited_count = (
        len(audit_units)
        if isinstance(audit_units, (dict, list))
        else (int(audit_doc.get("audited_count", 0)) if isinstance(audit_doc, dict) else 0)
    )
    p1_audit = {
        "stage_a_audit": (paths.work_dir / "stage_a_visual_audit.json").is_file()
        or (paths.work_dir / "audit" / "stage_a_visual_audit.json").is_file()
        or (paths.handoff_dir / "p1_audit" / "audit_stage_a.json").is_file(),
        "shard_count": _count_files(paths.handoff_dir / "p1_audit", "audit_*.json"),
        "prompt_visual_audit_exists": audit_path.is_file(),
        "passed": _read_gate_passed(audit_path),
        "audited_count": audited_count,
    }

    manifest_path = paths.work_dir / "待生图帧清单.json"
    if not manifest_path.is_file():
        manifest_path = paths.delivery_dir / "待生图帧清单.json"
    manifest_doc = _read_json_for_scan(manifest_path, {}, invalid_json_files)
    units = manifest_doc.get("units", manifest_doc) if isinstance(manifest_doc, dict) else manifest_doc
    w4 = {
        "manifest_exists": manifest_path.is_file(),
        "manifest_unit_count": len(units) if isinstance(units, (list, dict)) else 0,
        "storyboard_xlsx": (paths.delivery_dir / f"{ep}_分镜头脚本.xlsx").is_file() or (paths.work_dir / f"{ep}_分镜头脚本.xlsx").is_file(),
        "video_prompt_md": (paths.delivery_dir / f"{ep}_视频提示词.md").is_file() or (paths.work_dir / f"{ep}_视频提示词.md").is_file(),
        "dialogue_csv": (paths.delivery_dir / f"{ep}_台词生成表.csv").is_file(),
        "srt_exists": (paths.delivery_dir / f"{ep}_字幕.srt").is_file(),
    }
    w4["ready"] = bool(w4["manifest_exists"] and w4["storyboard_xlsx"] and w4["video_prompt_md"] and p1_audit["passed"])

    p2 = _scan_batches(paths, invalid_json_files)
    p3_p4 = {
        "phase3_passed": _read_gate_passed(paths.gate_status_dir / f"{ep}_第三棒静态九项核验.json", invalid_json_files),
        "fcpxml_exists": (paths.delivery_dir / f"{ep}_达芬奇自动时间线.fcpxml").is_file(),
        "master_mp4_exists": (paths.delivery_dir / f"{ep}_4K24fps_成片.mp4").is_file(),
        "phase4b_passed": _read_gate_passed(paths.gate_status_dir / f"{ep}_第四棒成片母带终检.json", invalid_json_files),
    }

    state: dict[str, Any] = {
        "schema_version": "ext_state_v1",
        "scanned_at": utc_now_iso(),
        "project_dir": str(paths.project_dir),
        "episode": ep,
        "work_dir": str(paths.work_dir),
        "handoff_dir": str(paths.handoff_dir),
        "w1": w1,
        "w2": w2,
        "w3": w3,
        "p1_audit": p1_audit,
        "w4": w4,
        "p2": p2,
        "p3_p4": p3_p4,
        "invalid_json_files": invalid_json_files,
    }
    progress = _autopilot_status(paths, state)
    if progress is None:
        nxt_stage, nxt_summary, nxt_cmd = _determine_next(paths, state)
    else:
        state["autopilot"] = progress
        nxt_stage, nxt_cmd = progress["next_step"], progress["next_command"]
        nxt_summary = ("请先通过既有 W4 入口生成待生图帧清单，再续跑盖章"
                       if nxt_stage == "P1_W4_MANIFEST_REQUIRED" else "按外协检查点续跑或交接")
    state["next_stage"] = nxt_stage
    state["next_summary"] = nxt_summary
    state["next_command"] = nxt_cmd
    return state


def render_resume_md(state: dict[str, Any]) -> str:
    p2 = state["p2"]
    batch_lines = [
        f"- `{b['batch_id']}`: jobs={b['job_count']}, saved={b['saved_results']}, flow={b['has_flow_state']}, audit={b['has_batch_audit']}, finalized={b['finalized']}"
        for b in p2["items"]
    ] or ["- （尚未物化 P2 批次）"]
    return "\n".join([
        f"# 断点续跑指引 — {state['episode']}",
        "",
        f"- 扫描时间：`{state['scanned_at']}`",
        f"- 项目目录：`{state['project_dir']}`",
        f"- 当前断点：**`{state['next_stage']}`**",
        f"- 下一步说明：{state['next_summary']}",
        f"- 建议命令：`{state['next_command']}`",
        "",
        "## 阶段快照",
        f"- **P1-W1 切分与净参考**：ready=`{state['w1']['ready']}`（净参考帧={state['w1']['ref_clean_frames_count']}，切点={state['w1']['shots_json']}，ASR={state['w1']['asr_json']}）",
        f"- **P1-W2 导演圣经**：ready=`{state['w2']['ready']}`（cuts={state['w2']['cuts_csv']}，bible={state['w2']['bible_json']}，style_cast={state['w2']['style_and_cast']}，原片段落={state['w2']['segment_videos_count']}）",
        f"- **P1-W3 微场次提示词**：ready=`{state['w3']['ready']}`（已完成={len(state['w3']['files'])}，待补={state['w3']['pending_ids']}）",
        f"- **P1 独立盲审**：passed=`{state['p1_audit']['passed']}`（分片={state['p1_audit']['shard_count']}，已审单元={state['p1_audit']['audited_count']}）",
        f"- **P1-W4 合稿三表**：ready=`{state['w4']['ready']}`（待生图单元={state['w4']['manifest_unit_count']}）",
        f"- **P2 批量生图与质检**：all_finalized=`{p2['all_finalized']}`（{p2['finalized_batches']}/{p2['total_batches']}，待办={p2['pending_batches']}）",
        *batch_lines,
        f"- **P3/P4 成片封板**：P3九项=`{state['p3_p4']['phase3_passed']}`，FCPXML=`{state['p3_p4']['fcpxml_exists']}`，P4B终检=`{state['p3_p4']['phase4b_passed']}`",
        "",
    ])
