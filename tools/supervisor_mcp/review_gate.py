"""Web-side automated review engine: MCP ImageContent probe, image/text bundler, and hard local gates."""

from __future__ import annotations

import base64
import io
import json
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from mcp.types import ImageContent, TextContent
from PIL import Image, ImageDraw

from .config import SupervisorConfig, ensure_safe_path, redact_secrets
from .storage import SupervisorStore

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}

# 7-segment digit patterns so probe numbers render crisp with zero font dependencies
_SEGMENTS: dict[str, tuple[int, ...]] = {
    "0": (1, 1, 1, 1, 1, 1, 0),
    "1": (0, 1, 1, 0, 0, 0, 0),
    "2": (1, 1, 0, 1, 1, 0, 1),
    "3": (1, 1, 1, 1, 0, 0, 1),
    "4": (0, 1, 1, 0, 0, 1, 1),
    "5": (1, 0, 1, 1, 0, 1, 1),
    "6": (1, 0, 1, 1, 1, 1, 1),
    "7": (1, 1, 1, 0, 0, 0, 0),
    "8": (1, 1, 1, 1, 1, 1, 1),
    "9": (1, 1, 1, 1, 0, 1, 1),
}


def _draw_seven_seg_digit(draw: ImageDraw.ImageDraw, digit: str, x: int, y: int, w: int, h: int, t: int, color: tuple[int, int, int]) -> None:
    seg = _SEGMENTS.get(digit, _SEGMENTS["0"])
    half = h // 2
    rects = (
        (x + t, y, x + w - t, y + t),  # top
        (x + w - t, y + t, x + w, y + half - t // 2),  # top-right
        (x + w - t, y + half + t // 2, x + w, y + h - t),  # bottom-right
        (x + t, y + h - t, x + w - t, y + h),  # bottom
        (x, y + half + t // 2, x + t, y + h - t),  # bottom-left
        (x, y + t, x + t, y + half - t // 2),  # top-left
        (x + t, y + half - t // 2, x + w - t, y + half + t // 2),  # middle
    )
    for active, box in zip(seg, rects):
        if active:
            draw.rectangle(box, fill=color)


def generate_vision_probe_image(code: str) -> bytes:
    """Render a crisp 560x240 verification image (blue circle + 4-digit code + orange box)."""
    img = Image.new("RGB", (560, 240), (248, 250, 252))
    draw = ImageDraw.Draw(img)
    # Left blue circle
    draw.ellipse((24, 60, 134, 170), fill=(37, 99, 235), outline=(30, 58, 138), width=4)
    # Center framed code box
    draw.rectangle((156, 44, 404, 196), fill=(255, 255, 255), outline=(15, 23, 42), width=4)
    for idx, ch in enumerate(code[:4]):
        _draw_seven_seg_digit(draw, ch, 174 + idx * 54, 72, 40, 96, 8, (15, 23, 42))
    # Right orange square
    draw.rectangle((426, 60, 536, 170), fill=(249, 115, 22), outline=(154, 52, 18), width=4)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def create_vision_probe(store: SupervisorStore) -> list[TextContent | ImageContent]:
    code = f"{secrets.randbelow(9000) + 1000}"
    png_bytes = generate_vision_probe_image(code)
    store.set_meta(
        "vision_probe_pending",
        {
            "expected_code": code,
            "expected_shapes": ["blue_circle", "orange_square"],
            "created_at": time.time(),
        },
    )
    b64 = base64.b64encode(png_bytes).decode("ascii")
    instruction = {
        "purpose": "Gemini 网页端 MCP ImageContent 多模态直审能力探针",
        "instruction": (
            "如果你能直接看到本工具返回的图片，请读出中间方框内的 4 位数字以及左右两侧图形的颜色和形状，"
            "然后立即调用 confirm_vision_probe(observed_code='<4位数字>', observed_shapes='<描述>') 完成登记。"
            "如果你看不到任何图片（只能看到这段文本），请调用 confirm_vision_probe(observed_code='', can_see_image=False)。"
        ),
        "current_capability": store.get_meta("web_vision_capability", "unknown"),
    }
    return [
        TextContent(type="text", text=json.dumps(instruction, ensure_ascii=False, indent=2)),
        ImageContent(type="image", data=b64, mimeType="image/png"),
    ]


def confirm_vision_probe(
    store: SupervisorStore,
    *,
    observed_code: str = "",
    observed_shapes: str = "",
    can_see_image: bool = True,
) -> dict[str, Any]:
    pending = store.get_meta("vision_probe_pending")
    if not can_see_image or not observed_code.strip():
        store.set_meta("web_vision_capability", "unsupported")
        return {
            "web_vision_capability": "unsupported",
            "matched": False,
            "policy": "网页端暂无法直看 MCP ImageContent，后续视觉审核自动切换为『本机 api_vision (gpt-6.3-astra) 一审 + 网页端复核裁决』轨道",
        }
    if not isinstance(pending, dict) or not pending.get("expected_code"):
        return {"error": "没有待校验的探针记录，请先调用 vision_probe()"}
    expected = str(pending["expected_code"]).strip()
    matched = observed_code.strip() == expected
    capability = "supported" if matched else "unsupported"
    store.set_meta("web_vision_capability", capability)
    store.set_meta(
        "vision_probe_last_result",
        {
            "matched": matched,
            "observed_code": observed_code.strip(),
            "observed_shapes": observed_shapes[:200],
            "checked_at": time.time(),
        },
    )
    return {
        "web_vision_capability": capability,
        "matched": matched,
        "policy": (
            "实测通过！Gemini 网页端支持直看 MCP ImageContent，视觉审图将优先走网页端 Ultra 免费直审，定时受限时可降级 api_vision。"
            if matched
            else "数字未匹配，已标记为 unsupported，视觉审图将自动走本机 api_vision 兜底 + 网页端复核裁决。"
        ),
    }


def _encode_image_for_mcp(path: Path, config: SupervisorConfig) -> tuple[str, str, dict[str, Any]]:
    with Image.open(path) as im:
        orig_w, orig_h = im.size
        work = im.copy()
        long_edge = max(orig_w, orig_h)
        if long_edge > config.max_image_long_edge:
            scale = config.max_image_long_edge / float(long_edge)
            new_size = (max(1, int(orig_w * scale)), max(1, int(orig_h * scale)))
            work = work.resize(new_size, Image.Resampling.LANCZOS)

        buf = io.BytesIO()
        mime = "image/png"
        if path.suffix.lower() in {".jpg", ".jpeg"}:
            work.convert("RGB").save(buf, format="JPEG", quality=90, optimize=True)
            mime = "image/jpeg"
        else:
            work.save(buf, format="PNG", optimize=True)

        if buf.tell() > config.max_image_bytes:
            rgb = work.convert("RGB")
            for quality in (88, 78, 68):
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=quality, optimize=True)
                mime = "image/jpeg"
                if buf.tell() <= config.max_image_bytes:
                    break

        raw_bytes = buf.getvalue()
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        meta = {
            "path": str(path),
            "filename": path.name,
            "orig_size": [orig_w, orig_h],
            "sent_size": list(work.size),
            "mime_type": mime,
            "bytes": len(raw_bytes),
        }
        return b64, mime, meta


def fetch_review_images(
    store: SupervisorStore,
    config: SupervisorConfig,
    *,
    job_id: str = "",
    image_paths: list[str] | None = None,
    directory: str = "",
    page: int = 1,
    max_images: int = 4,
) -> list[TextContent | ImageContent]:
    job = store.get_job(job_id) if str(job_id or "").strip() else None
    if str(job_id or "").strip() and not job:
        return [TextContent(type="text", text=json.dumps({"error": f"任务不存在: {job_id}"}, ensure_ascii=False))]

    capability = store.get_meta("web_vision_capability", "unknown")
    review_mode = str((job or {}).get("review_mode") or config.default_review_mode)
    if review_mode == "api_vision_only" or capability == "unsupported":
        fallback_hint = {
            "mode": "API_VISION_FALLBACK",
            "web_vision_capability": capability,
            "review_mode": review_mode,
            "message": (
                "当前任务策略或探针结果为非网页直看图模式。请改为直接调用 submit_gpt_task / submit_gpt_vision_batch"
                "（主力 openai-compatible-gateway gpt-6.3-astra，非高峰期自动备用 SecondaryAPI）进行多图审图，"
                "或调 submit_local_step 执行 hist_qc_frames / ext_run_p2_qc / hist_qc_batch，随后由网页端做终审裁决并落盘。"
            ),
        }
        return [TextContent(type="text", text=json.dumps(fallback_hint, ensure_ascii=False, indent=2))]

    max_images = max(1, min(int(max_images), 6))
    page = max(1, int(page))

    candidates: list[Path] = []
    if image_paths:
        for raw in image_paths:
            p = ensure_safe_path(raw, config, must_exist=True)
            if p.suffix.lower() not in _IMAGE_EXTS:
                raise ValueError(f"非图片文件: {p}")
            candidates.append(p)
    else:
        search_root = directory or (job or {}).get("work_dir") or (job or {}).get("episode_dir") or ""
        if not search_root:
            return [TextContent(type="text", text=json.dumps({"error": "未提供 image_paths / directory 且任务未绑定目录"}, ensure_ascii=False))]
        root_p = ensure_safe_path(search_root, config, must_exist=True)
        for p in sorted(root_p.rglob("*")):
            if p.is_file() and p.suffix.lower() in _IMAGE_EXTS:
                candidates.append(p)

    total = len(candidates)
    start = (page - 1) * max_images
    batch = candidates[start : start + max_images]
    if not batch:
        return [
            TextContent(
                type="text",
                text=json.dumps({"job_id": job_id, "total_images": total, "page": page, "sent": 0, "message": "本页无待审图片"}, ensure_ascii=False),
            )
        ]

    contents: list[TextContent | ImageContent] = []
    sent_meta: list[dict[str, Any]] = []
    image_blocks: list[ImageContent] = []
    for p in batch:
        b64, mime, meta = _encode_image_for_mcp(p, config)
        sent_meta.append(meta)
        image_blocks.append(ImageContent(type="image", data=b64, mimeType=mime))

    header = {
        "job_id": job_id,
        "job_type": (job or {}).get("job_type", "direct_review"),
        "web_vision_capability": capability,
        "page": page,
        "page_size": max_images,
        "total_images": total,
        "has_more": (start + len(batch)) < total,
        "images": sent_meta,
        "audit_reminder": (
            "严禁放水！逐图核查水印/字幕穿帮/贴纸平光/跑脸/首尾跳变/构图遗漏。"
            "审完必须调用 submit_review_decision 回写结构化 verdict JSON，本机将自动执行硬门禁校核。"
        ),
    }
    contents.append(TextContent(type="text", text=json.dumps(header, ensure_ascii=False, indent=2)))
    contents.extend(image_blocks)
    return contents


def read_review_bundle(
    store: SupervisorStore,
    config: SupervisorConfig,
    *,
    job_id: str = "",
    target_path: str = "",
    page: int = 1,
    page_chars: int = 6000,
) -> dict[str, Any]:
    job = store.get_job(job_id) if str(job_id or "").strip() else None
    if str(job_id or "").strip() and not job:
        return {"error": f"任务不存在: {job_id}"}
    if not job and not target_path.strip():
        return {"error": "未提供 job_id 时必须传入 target_path"}

    page = max(1, int(page))
    page_chars = max(500, min(int(page_chars), 16000))

    if target_path.strip():
        tp = ensure_safe_path(target_path, config, must_exist=True)
        if tp.is_dir():
            files = [
                {"path": str(f), "name": f.name, "size": f.stat().st_size}
                for f in sorted(tp.iterdir())
                if f.is_file()
            ]
            return {"job_id": job_id, "directory": str(tp), "file_count": len(files), "files": files[:80]}
        text = redact_secrets(tp.read_text(encoding="utf-8", errors="replace"))
        start = (page - 1) * page_chars
        chunk = text[start : start + page_chars]
        return {
            "job_id": job_id,
            "file": str(tp),
            "page": page,
            "total_chars": len(text),
            "has_more": (start + len(chunk)) < len(text),
            "content": chunk,
        }

    # Auto-discover key reviewable artifacts for the job
    base_raw = job.get("work_dir") or job.get("episode_dir") or ""
    discovered: list[dict[str, Any]] = []
    if base_raw:
        base_p = ensure_safe_path(base_raw, config, must_exist=False)
        if base_p.is_dir():
            candidates = [
                base_p / "receipt.json",
                base_p / "last_message.txt",
                base_p / "stderr.log",
                base_p / "qc_summary.json",
                base_p / "run_summary.json",
                base_p / "shots_manifest.json",
                base_p / "l3_production" / "production_sheet.csv",
                base_p / "_ext_handoff" / "ext_state.json",
                base_p / "_ext_handoff" / "RESUME_NOW.md",
            ]
            for c in candidates:
                if c.is_file():
                    discovered.append({"path": str(c), "name": c.name, "size": c.stat().st_size})
    return {
        "job_id": job_id,
        "job_type": job.get("job_type"),
        "stage": job.get("stage"),
        "discovered_artifacts": discovered,
        "hint": "传入 target_path 可分页阅读任意白名单产物内容（自动脱敏）。",
    }


def _atomic_write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def _enforce_historical_gate(verdict: dict[str, Any], stage_kind: str, shot_id: str | None, workspace_root: Path) -> dict[str, Any]:
    for candidate in (str(workspace_root), str(workspace_root / "tools")):
        if candidate not in sys.path:
            sys.path.insert(0, candidate)
    from ext_collab.ab_split_qc import enforce_qc_gate

    return enforce_qc_gate(verdict, stage_kind=stage_kind, shot_id=shot_id)


def _check_non_repetitive_reasons(reasons: list[str], min_len: int = 12) -> list[str]:
    errs: list[str] = []
    short_cnt = sum(1 for r in reasons if len(r.strip()) < min_len)
    if short_cnt:
        errs.append(f"存在 {short_cnt} 条审核说明不足 {min_len} 字（禁止敷衍放水）")
    cleaned = [r.strip() for r in reasons if r.strip()]
    if len(cleaned) >= 4:
        unique_ratio = len(set(cleaned)) / float(len(cleaned))
        if unique_ratio < 0.6:
            errs.append(f"审核说明高度撞词（唯一占比 {unique_ratio:.0%} < 60%），疑似批量套话放水")
    return errs


def submit_review_decision(
    store: SupervisorStore,
    config: SupervisorConfig,
    *,
    job_id: str,
    review_type: str,
    verdict: dict[str, Any],
    reviewer: str = "gemini-web-supervisor",
    artifact_out_path: str = "",
    update_stage: bool = True,
    shot_id: str = "",
    shard_name: str = "",
    round_num: int = 1,
    page_num: int = 1,
) -> dict[str, Any]:
    """Validate a web-side review decision through hard local Python gates and persist it."""
    job = store.get_job(job_id)
    if not job:
        return {"error": f"任务不存在: {job_id}"}
    if not isinstance(verdict, dict):
        return {"error": "verdict 必须为 JSON 对象"}

    rtype = review_type.strip().lower()
    gate_errors: list[str] = []
    gate_overridden = False
    passed = False
    final_verdict: dict[str, Any] = dict(verdict)
    written_artifact = ""

    if rtype in {"historical_keyframe", "historical_video"}:
        stage_kind = "static_keyframe" if rtype == "historical_keyframe" else "video_clip"
        final_verdict = _enforce_historical_gate(
            verdict,
            stage_kind=stage_kind,
            shot_id=shot_id or str(verdict.get("shot_id") or "") or None,
            workspace_root=config.workspace_root,
        )
        passed = bool(final_verdict.get("overall_pass"))
        gate_overridden = bool(final_verdict.get("gate_overridden"))
        if not passed and final_verdict.get("gate_override_reason"):
            gate_errors.append(str(final_verdict["gate_override_reason"]))

        if artifact_out_path:
            out_p = ensure_safe_path(artifact_out_path, config, for_write=True)
            written_artifact = str(_atomic_write_json(out_p, final_verdict))
        elif job.get("work_dir") and (shot_id or final_verdict.get("shot_id")):
            sid = shot_id or str(final_verdict["shot_id"])
            suffix = "web_kf_qc.json" if rtype == "historical_keyframe" else "web_video_qc.json"
            out_p = ensure_safe_path(Path(job["work_dir"]) / "qc_frames" / f"{sid}_{suffix}", config, for_write=True)
            written_artifact = str(_atomic_write_json(out_p, final_verdict))

    elif rtype == "p1_audit":
        units = verdict.get("units")
        if not isinstance(units, dict) or not units:
            gate_errors.append("p1_audit 缺少非空 units 字典")
        else:
            reasons: list[str] = []
            failed_units: list[str] = []
            for uid, info in units.items():
                if not isinstance(info, dict):
                    gate_errors.append(f"单元 {uid} 格式非法")
                    continue
                st = str(info.get("status") or "").strip().upper()
                if st not in {"PASS", "FAIL"}:
                    gate_errors.append(f"单元 {uid} status 必须为 PASS 或 FAIL")
                elif st == "FAIL":
                    failed_units.append(str(uid))
                reasons.append(str(info.get("notes") or info.get("reason") or ""))
            gate_errors.extend(_check_non_repetitive_reasons(reasons, min_len=12))
            if failed_units:
                gate_errors.append(f"存在 {len(failed_units)} 个未通过盲审单元: {failed_units[:10]}")
        passed = not gate_errors
        if verdict.get("overall_pass") and not passed:
            gate_overridden = True
        final_verdict["overall_pass"] = passed
        final_verdict["gate_errors"] = gate_errors
        final_verdict["inspector_agent"] = reviewer

        target_out = artifact_out_path
        if not target_out and job.get("episode_dir"):
            sname = shard_name.strip() or f"web_{int(time.time())}"
            target_out = str(Path(job["episode_dir"]) / "_ext_handoff" / "p1_audit" / f"audit_{sname}.json")
        if target_out:
            out_p = ensure_safe_path(target_out, config, for_write=True)
            written_artifact = str(_atomic_write_json(out_p, final_verdict))

    elif rtype == "p2_qc":
        items = verdict.get("items") or verdict.get("units")
        if not isinstance(items, (dict, list)) or not items:
            gate_errors.append("p2_qc 缺少非空 items/units 选优结果")
        else:
            entries = list(items.values()) if isinstance(items, dict) else items
            reasons = []
            remedy_cnt = 0
            for idx, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    gate_errors.append(f"条目 #{idx} 格式非法")
                    continue
                dec = str(entry.get("decision") or entry.get("status") or "").strip().upper()
                if dec in {"REMEDY", "FAIL", "REJECT", "FALLBACK"}:
                    remedy_cnt += 1
                reasons.append(str(entry.get("reason") or entry.get("notes") or ""))
            gate_errors.extend(_check_non_repetitive_reasons(reasons, min_len=12))
            if remedy_cnt:
                gate_errors.append(f"存在 {remedy_cnt} 项需要 REMEDY/补救")
        passed = not gate_errors
        if verdict.get("overall_pass") and not passed:
            gate_overridden = True
        final_verdict["overall_pass"] = passed
        final_verdict["gate_errors"] = gate_errors
        final_verdict["reviewer"] = reviewer

        target_out = artifact_out_path
        if not target_out and job.get("episode_dir"):
            target_out = str(
                Path(job["episode_dir"])
                / "_ext_handoff"
                / "p2_qc"
                / f"round{max(1, int(round_num))}"
                / f"page_{max(1, int(page_num)):02d}_review.json"
            )
        if target_out:
            out_p = ensure_safe_path(target_out, config, for_write=True)
            written_artifact = str(_atomic_write_json(out_p, final_verdict))

    else:
        # codex_delivery / worker_delivery / flow_batch / generic
        summary_text = str(verdict.get("summary") or "").strip()
        if len(summary_text) < 12:
            gate_errors.append("summary 审核摘要不得少于 12 字")
        blocking = verdict.get("blocking_issues") or []
        if isinstance(blocking, list) and len(blocking) > 0:
            gate_errors.append(f"存在 {len(blocking)} 项阻断问题: {blocking[:5]}")
        checks = verdict.get("checks") or []
        if isinstance(checks, list):
            for ck in checks:
                if isinstance(ck, dict) and ck.get("required", True) and not bool(ck.get("passed")):
                    gate_errors.append(f"必检项未通过: {ck.get('name', 'unnamed')}")
        model_pass = bool(verdict.get("overall_pass", False))
        passed = model_pass and (not gate_errors)
        if model_pass and not passed:
            gate_overridden = True
        final_verdict["overall_pass"] = passed
        final_verdict["gate_errors"] = gate_errors
        final_verdict["reviewer"] = reviewer
        if artifact_out_path:
            out_p = ensure_safe_path(artifact_out_path, config, for_write=True)
            written_artifact = str(_atomic_write_json(out_p, final_verdict))

    review_id = store.record_review(
        job_id=job_id,
        review_type=rtype,
        reviewer=reviewer,
        passed=passed,
        gate_overridden=gate_overridden,
        verdict=final_verdict,
        artifact_path=written_artifact,
    )

    stage_result = None
    if update_stage:
        next_stage = "DONE" if passed else "NEEDS_FIX"
        summary_msg = (
            str(final_verdict.get("summary") or f"{rtype} 审核通过 ({review_id})")
            if passed
            else f"{rtype} 门禁拦截 ({review_id}): " + "；".join(gate_errors or [str(final_verdict.get("verdict") or "FAILED")])
        )
        stage_result = store.update_job_stage(
            job_id=job_id,
            next_stage=next_stage,
            summary=summary_msg,
            needs_human_qc=(not passed and gate_overridden),
            enforce_gate=False,  # 已在上方完成硬门禁校验并写入 review_logs
            verdict=final_verdict,
        )

    return {
        "review_id": review_id,
        "job_id": job_id,
        "review_type": rtype,
        "passed": passed,
        "gate_overridden": gate_overridden,
        "gate_errors": gate_errors,
        "artifact_path": written_artifact,
        "stage_update": stage_result,
        "verdict": final_verdict,
    }
