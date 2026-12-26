#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google Flow 生图质检接触表、1K vs 4K 放后对比图与进度看板渲染器 (flow_image_qc.py)
- 每页 <= 6 张拼接 1K 质检接触表，供独立 Gemini 4 Neon (High) 子代理审图
- 生成 1K vs 4K 左/右全图 + 中心 1:1 局部细节对比图，专防 Flow 放大器涂抹/塑料肌劣化
- 渲染 flow_image_progress.md 状态看板与续跑命令
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from flow_traffic_guard import atomic_write_json, atomic_write_text, iso_now


def _load_ui_font(size: int = 16) -> Any:
    """优先加载系统 CJK 字体（避免中文标题渲染成 □□），缺失时回退 PIL 默认字体。"""
    try:
        from PIL import ImageFont
    except ImportError:
        return None
    candidates = (
        Path("C:/Windows/Fonts/msyh.ttc"),
        Path("C:/Windows/Fonts/msyhbd.ttc"),
        Path("C:/Windows/Fonts/simhei.ttf"),
        Path("C:/Windows/Fonts/simsun.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/System/Library/Fonts/PingFang.ttc"),
    )
    for fp in candidates:
        if fp.is_file():
            try:
                return ImageFont.truetype(str(fp), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def build_qc_contact_sheets(
    items: list[dict[str, Any]],
    qc_dir: Path,
    per_page: int = 6,
) -> dict[str, Any]:
    """将待质检 1K 成图按 per_page(<=6) 拼成接触表并输出 qc_manifest.json。"""
    out_dir = Path(qc_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    cap = max(1, min(6, int(per_page)))
    pages: list[dict[str, Any]] = []

    pil_ok = True
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        pil_ok = False

    total_pages = math.ceil(len(items) / cap) if items else 0
    for page_idx in range(total_pages):
        chunk = items[page_idx * cap : (page_idx + 1) * cap]
        sheet_path = out_dir / f"qc_page_{page_idx + 1:02d}.png"
        sheet_created = False
        if pil_ok and chunk:
            cols = min(3, len(chunk))
            rows = math.ceil(len(chunk) / cols)
            cell_w, cell_h, hdr = 480, 360, 34
            canvas = Image.new("RGB", (cols * cell_w, rows * (cell_h + hdr)), (245, 245, 245))
            draw = ImageDraw.Draw(canvas)
            font = _load_ui_font(15)
            for i, it in enumerate(chunk):
                r, c = divmod(i, cols)
                x0, y0 = c * cell_w, r * (cell_h + hdr)
                draw.rectangle([x0, y0, x0 + cell_w - 1, y0 + hdr], fill=(32, 36, 44))
                label = f"{it['job_id']} | {it.get('model', '')} | sim={it.get('max_similarity', 0)}"
                draw.text((x0 + 8, y0 + 7), label[:58], fill=(255, 255, 255), font=font)
                p = Path(it["out_file"])
                if p.is_file():
                    with Image.open(p) as im:
                        im_rgb = im.convert("RGB")
                        im_rgb.thumbnail((cell_w - 8, cell_h - 8))
                        px = x0 + (cell_w - im_rgb.width) // 2
                        py = y0 + hdr + (cell_h - im_rgb.height) // 2
                        canvas.paste(im_rgb, (px, py))
            canvas.save(sheet_path)
            sheet_created = True
        pages.append({
            "page": page_idx + 1,
            "contact_sheet": str(sheet_path) if sheet_created else "",
            "jobs": [
                {
                    "job_id": it["job_id"],
                    "model": it.get("model", ""),
                    "out_file": it["out_file"],
                    "media_id": it.get("media_id", ""),
                    "pick_grid": it.get("pick_grid", ""),
                    "count": it.get("count", 1),
                    "candidates": it.get("candidates", []),
                    "prompt_preview": str(it.get("prompt", ""))[:160],
                }
                for it in chunk
            ],
        })

    manifest = {
        "generated_at": iso_now(),
        "total_items": len(items),
        "per_page": cap,
        "pil_available": pil_ok,
        "pages": pages,
        "qc_result_template": {
            "items": {
                it["job_id"]: {"qc_status": "PASS", "pick_index": None, "reason": "", "remedy_prompt": "",
                               "defect_notes": [], "candidate_notes": {}}
                for it in items
            }
        },
    }
    manifest_path = out_dir / "qc_manifest.json"
    atomic_write_json(manifest_path, manifest)
    return {"manifest_path": str(manifest_path), "pages": pages, "total_items": len(items)}


def write_manual_review_report(items: list[dict[str, Any]], qc_dir: Path) -> dict[str, Any]:
    queue = [it for it in items if it.get("qc_status") in {"FAIL", "MANUAL_REVIEW", "COMMIT_FAILED"}]
    md = Path(qc_dir) / "人工复核清单.md"
    data = Path(qc_dir) / "manual_review_queue.json"
    if queue or md.exists() or data.exists():
        lines = ["# 人工复核清单", "", f"待处理 {len(queue)} 项。"]
        for it in queue:
            lines.extend(["", f"## {it['job_id']} · {it['qc_status']}", "", it.get("qc_reason") or "未填写总评"])
            notes = it.get("defect_notes") or []
            lines.extend(str(note) for note in (notes if isinstance(notes, list) else [notes]))
            lines.extend(["", f"拼接图  {it.get('pick_grid') or '无'}", ""])
            candidates = {str(c["index"]): c for c in it.get("candidates", [])}
            remarks = it.get("candidate_notes") or {}
            for index in dict.fromkeys([*candidates, *remarks]):
                path = candidates.get(index, {}).get("local_path", "无可用文件")
                lines.append(f"- 候选 {index}  {path}  {remarks.get(index) or '未填写备注'}")
        atomic_write_text(md, "\n".join(lines) + "\n")
        atomic_write_json(data, {"items": queue})
    return {"manual_review_count": len(queue), "manual_review_md": str(md) if md.exists() else "",
            "manual_review_json": str(data) if data.exists() else "",
            "commit_failed_count": sum(it["qc_status"] == "COMMIT_FAILED" for it in queue)}


def build_upscale_compare_sheet(
    img_1k: Path,
    img_4k: Path,
    out_png: Path,
    label: str = "",
) -> bool:
    """生成 1K vs 4K 对比图（上排全图，下排中心 1:1 局部细节裁切），专防放大涂抹劣化。"""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return False
    p1, p4 = Path(img_1k), Path(img_4k)
    if not p1.is_file() or not p4.is_file():
        return False
    with Image.open(p1) as im1_raw, Image.open(p4) as im4_raw:
        im1 = im1_raw.convert("RGB")
        im4 = im4_raw.convert("RGB")
        w4, h4 = im4.size
        im1_aligned = im1.resize((w4, h4), Image.Resampling.BICUBIC)

        tile_w, tile_h, hdr = 640, 420, 32
        full1 = im1_aligned.copy()
        full1.thumbnail((tile_w, tile_h))
        full4 = im4.copy()
        full4.thumbnail((tile_w, tile_h))

        # 中心 1:1 局部细节裁切（用于对比小人脸/发丝/文字是否被放大器涂抹）
        cw, ch = min(tile_w, w4), min(tile_h, h4)
        cx0, cy0 = max(0, (w4 - cw) // 2), max(0, (h4 - ch) // 2)
        crop1 = im1_aligned.crop((cx0, cy0, cx0 + cw, cy0 + ch))
        crop4 = im4.crop((cx0, cy0, cx0 + cw, cy0 + ch))

        canvas = Image.new("RGB", (tile_w * 2 + 12, (tile_h + hdr) * 2 + 12), (24, 26, 30))
        draw = ImageDraw.Draw(canvas)
        font = _load_ui_font(15)
        panels = [
            (0, 0, f"{label} | 1K 原图 ({im1.size[0]}x{im1.size[1]})", full1),
            (tile_w + 12, 0, f"{label} | 放大图 ({w4}x{h4})", full4),
            (0, tile_h + hdr + 12, "1K 中心 1:1 局部对照", crop1),
            (tile_w + 12, tile_h + hdr + 12, "放大图 中心 1:1 局部对照（查涂抹/过锐）", crop4),
        ]
        for x0, y0, title, img in panels:
            draw.text((x0 + 8, y0 + 6), title[:64], fill=(245, 245, 245), font=font)
            canvas.paste(img, (x0, y0 + hdr))
        out_p = Path(out_png)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(out_p)
        return True


def build_pick_grid_sheet(
    image_paths: list[Path],
    out_png: Path,
    label: str = "",
    indices: list[int] | None = None,
) -> bool:
    """将单任务 2x/4x 候选题图拼成 2x2 带 #1..#N 编号的选优接触表。"""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return False
    numbers = indices if indices is not None else range(1, len(image_paths) + 1)
    valid = [(n, Path(p)) for n, p in zip(numbers, image_paths, strict=True) if p and Path(p).is_file()]
    if len(valid) <= 1:
        return False
    cols = 2
    rows = math.ceil(len(valid) / cols)
    cell_w, cell_h, hdr = 640, 420, 34
    canvas = Image.new("RGB", (cols * cell_w + 8, rows * (cell_h + hdr) + 8), (24, 26, 30))
    draw = ImageDraw.Draw(canvas)
    font = _load_ui_font(15)
    for idx, (number, p) in enumerate(valid):
        r, c = divmod(idx, cols)
        x0, y0 = c * cell_w + 4, r * (cell_h + hdr) + 4
        draw.rectangle([x0, y0, x0 + cell_w - 4, y0 + hdr], fill=(42, 48, 60))
        draw.text((x0 + 10, y0 + 7), f"#{number} | {label} | {p.name}"[:64], fill=(255, 255, 255), font=font)
        try:
            with Image.open(p) as im:
                rgb = im.convert("RGB")
                rgb.thumbnail((cell_w - 8, cell_h - 8))
                px = x0 + (cell_w - rgb.width) // 2
                py = y0 + hdr + (cell_h - rgb.height) // 2
                canvas.paste(rgb, (px, py))
        except Exception:
            draw.text((x0 + 16, y0 + hdr + 16), "[解码失败]", fill=(255, 110, 110), font=font)
    out_p = Path(out_png)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_p)
    return True


def render_image_progress_md(
    plan: dict[str, Any],
    state: dict[str, Any],
    img_traffic: dict[str, Any],
    out_path: Path,
) -> None:
    jobs = plan.get("jobs") or []
    st_map = state.get("jobs") or {}
    counts: dict[str, int] = {}
    for j in jobs:
        st = str((st_map.get(j["job_id"]) or {}).get("status") or "PENDING")
        counts[st] = counts.get(st, 0) + 1

    pools = img_traffic.get("pools") or {}
    proj_count = int(state.get("flow_project_count") or 0)
    proj_tiles = int(state.get("flow_project_tiles") if state.get("flow_project_tiles") is not None else proj_count)
    eff_waf_cap = img_traffic.get(
        "effective_max_recaptcha_per_window",
        img_traffic.get("max_recaptcha_per_window", 8),
    )
    daily_submits = int(img_traffic.get("daily_image_submits") or 0)
    heat_every = int(img_traffic.get("image_daily_heat_rest_every") or 0)
    heat_text = f"{daily_submits}/{heat_every}" if heat_every > 0 else f"{daily_submits} (heat_rest=off)"
    session_mode = str(state.get("session_mode") or img_traffic.get("session_mode") or plan.get("session_mode") or "cold")
    pm_raw = state.get("page_mints")
    pr_raw = state.get("page_rotations")
    pa_raw = state.get("page_age_sec")
    pi_raw = state.get("page_idle_sec")
    page_mints_s = "N/A" if pm_raw is None else str(int(pm_raw))
    page_rot_s = "N/A" if pr_raw is None else str(int(pr_raw))
    page_age_s = "N/A" if pa_raw is None else f"{float(pa_raw):.1f}s"
    page_idle_s = "N/A" if pi_raw is None else f"{float(pi_raw):.1f}s"
    lines = [
        "# Google Flow 0 积分生图进度看板",
        "",
        f"- **更新时间**：`{iso_now()}`",
        f"- **绑定 Flow Project ID**：`{state.get('flow_project_id') or plan.get('project_id') or '(首张自动绑定)'}`（当前 Project 已提交 `{proj_count}` 次 · `flow_project_tiles={proj_tiles}`）",
        f"- **会话与日内热度**：`session_mode={session_mode}` | `page_mints={page_mints_s}` · `page_rotations={page_rot_s}` · `page_age_sec={page_age_s}` · `page_idle_sec={page_idle_s}` | `daily_image_submits={heat_text}` | `effective_max_recaptcha_per_window={eff_waf_cap}`",
        f"- **状态汇总**：总计 `{len(jobs)}` | " + " · ".join(f"`{k}`: {v}" for k, v in sorted(counts.items())),
        f"- **今日配额池（0 积分）**：`nano3_1k` {pools.get('nano3_1k', {}).get('used', 0)}/{pools.get('nano3_1k', {}).get('cap', 560)} · "
        f"`nano_pro` {pools.get('nano_pro', {}).get('used', 0)}/{pools.get('nano_pro', {}).get('cap', 480)} · "
        f"`nano2_shared` {pools.get('nano2_shared', {}).get('used', 0)}/{pools.get('nano2_shared', {}).get('cap', 960)} · "
        f"`2k` {pools.get('image_upscale_2k', {}).get('used', 0)}/{pools.get('image_upscale_2k', {}).get('cap', 460)} · "
        f"`4k` {pools.get('image_upscale_4k', {}).get('used', 0)}/{pools.get('image_upscale_4k', {}).get('cap', 100)}",
        f"- **全局熔断**：`{'OPEN - ' + str(img_traffic.get('breaker_reason')) if img_traffic.get('breaker_open') else 'CLOSED'}` | "
        f"合并 10m 生成提交：`{img_traffic.get('waf_window_tokens', 0)}/{eff_waf_cap}`（配置上限 `{img_traffic.get('max_recaptcha_per_window', 8)}`）| "
        f"WAF恢复降速模式：`{img_traffic.get('recent_waf_recovery')}` | 高峰期：`{img_traffic.get('is_peak_hours')}`",
        "",
        "| Wave | Job ID | Model | Qty | Action | Status | Upscale | Output / Note |",
        "| :---: | :--- | :--- | :---: | :---: | :--- | :---: | :--- |",
    ]
    for j in jobs:
        jid = j["job_id"]
        info = st_map.get(jid) or {}
        st = str(info.get("status") or "PENDING")
        qty = f"{int(info.get('count') or j.get('count') or 4)}x"
        up_st = str(info.get("upscaled_scale") or j.get("upscale_scale") or "-")
        note = str(info.get("error") or info.get("upscale_compare") or info.get("pick_grid") or info.get("out_file") or j.get("out_file") or "")
        lines.append(
            f"| W{j.get('wave_id', 1)} | `{jid}` | `{info.get('model') or j.get('model')}` | `{qty}` | `{j.get('subcmd')}` | `{st}` | `{up_st}` | `{note[-72:]}` |"
        )
    atomic_write_text(out_path, "\n".join(lines) + "\n")
