"""Pillow visual board renderer for Gemini Desktop (<=10 attachments, anti-filename-swallow)."""

from __future__ import annotations

import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

_FONT_CANDIDATES_BOLD = [
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\msyh.ttc",
]
_FONT_CANDIDATES_REG = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\arial.ttf",
]


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = _FONT_CANDIDATES_BOLD if bold else _FONT_CANDIDATES_REG
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def save_png_atomic(img: Image.Image, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".png", dir=str(path.parent))
    os.close(fd)
    try:
        img.save(tmp_name, format="PNG", optimize=True)
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return path


def save_jpeg_atomic(
    img: Image.Image,
    path: Path,
    *,
    quality: int = 95,
    subsampling: int = 0,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".jpg", dir=str(path.parent))
    os.close(fd)
    try:
        img.convert("RGB").save(tmp_name, format="JPEG", quality=quality, subsampling=subsampling, optimize=True)
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return path


def render_native_qc_image(
    src_path: Path,
    out_path: Path,
    *,
    badge: str | None = None,
    quality: int = 95,
) -> dict[str, Any]:
    """Export a single full-resolution JPEG Q95 (4:4:4) image for API QC with zero downscaling.

    When `badge` is set (e.g. '#1'..'#4'), stamps a compact high-contrast inset corner badge
    while keeping outer border pixels (>=14px inset on >=120px images) untouched so 4px edge
    defects remain fully inspectable.
    """
    with Image.open(src_path) as raw:
        canvas = raw.convert("RGB")
    w, h = canvas.size
    stamped_badge: str | None = None
    if badge and min(w, h) >= 120:
        draw = ImageDraw.Draw(canvas)
        font_sz = max(18, min(32, int(round(min(w, h) * 0.038))))
        font = load_font(font_sz, bold=True)
        inset = max(14, min(20, min(w, h) // 48))
        pad_x = max(10, font_sz // 3)
        pad_y = max(6, font_sz // 5)
        try:
            l, t, r, b = draw.textbbox((0, 0), badge, font=font)
            tw, th = max(1, r - l), max(1, b - t)
        except Exception:
            tw, th = max(20, len(badge) * font_sz // 2), font_sz
        box_w = tw + pad_x * 2
        box_h = th + pad_y * 2
        if inset + box_w < w and inset + box_h < h:
            draw.rectangle(
                [inset, inset, inset + box_w, inset + box_h],
                fill=(255, 204, 32),
                outline=(12, 14, 18),
                width=3,
            )
            draw.text((inset + pad_x, inset + pad_y - 2), badge, fill=(15, 17, 22), font=font)
            stamped_badge = badge
    save_jpeg_atomic(canvas, out_path, quality=quality, subsampling=0)
    return {
        "file": str(out_path),
        "filename": out_path.name,
        "width": w,
        "height": h,
        "bytes": out_path.stat().st_size,
        "badge": stamped_badge,
        "quality": quality,
    }


def fit_image_contain(
    img: Image.Image,
    target_w: int,
    target_h: int,
    bg: tuple[int, int, int] = (22, 24, 30),
) -> Image.Image:
    src = img.convert("RGB")
    scale = min(target_w / max(src.width, 1), target_h / max(src.height, 1))
    new_w = max(1, int(round(src.width * scale)))
    new_h = max(1, int(round(src.height * scale)))
    resized = src.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (target_w, target_h), bg)
    canvas.paste(resized, ((target_w - new_w) // 2, (target_h - new_h) // 2))
    return canvas


def make_placeholder(target_w: int, target_h: int, message: str) -> Image.Image:
    img = Image.new("RGB", (target_w, target_h), (48, 22, 24))
    draw = ImageDraw.Draw(img)
    draw.rectangle([2, 2, target_w - 3, target_h - 3], outline=(220, 70, 70), width=3)
    font = load_font(max(14, min(22, target_w // 26)), bold=True)
    draw.text((16, target_h // 2 - 14), message[:64], fill=(255, 210, 210), font=font)
    return img


def _truncate_text(text: str, max_chars: int) -> str:
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"


def _choose_grid(total_items: int, max_boards: int) -> tuple[int, int]:
    """Choose (cols, rows) so total boards never exceeds max_boards (keeps attachments <= 10)."""
    for cols, rows in ((2, 3), (3, 3), (3, 4), (4, 4), (4, 5)):
        if math.ceil(total_items / (cols * rows)) <= max_boards:
            return cols, rows
    per_board = math.ceil(total_items / max(1, max_boards))
    cols = max(4, math.ceil(math.sqrt(per_board)))
    rows = math.ceil(per_board / cols)
    return cols, rows


def render_p1_audit_boards(
    items: list[dict[str, Any]],
    out_dir: Path,
    title_prefix: str,
    file_prefix: str = "audit_board",
    max_boards: int = 9,
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Composite labeled ref_clean_frames into <= max_boards PNG sheets for Gemini Desktop."""
    if not items:
        return []
    cols, rows = _choose_grid(len(items), max_boards=max_boards)
    per_board = cols * rows
    total_boards = math.ceil(len(items) / per_board)

    cell_img_w = 560 if cols <= 2 else (440 if cols == 3 else 360)
    cell_img_h = int(round(cell_img_w * 9 / 16))
    cell_hdr_h = 44
    cell_w = cell_img_w + 16
    cell_h = cell_img_h + cell_hdr_h + 16
    pad = 14
    top_bar_h = 56

    font_title = load_font(22, bold=True)
    font_label = load_font(17 if cols <= 3 else 14, bold=True)
    font_sub = load_font(12, bold=False)
    if strict:
        # Keep complete continuity identifiers readable, including long unit IDs.
        label_width = max(
            math.ceil(font_label.getlength(str(item.get("label") or f"frame_{i + 1:02d}")))
            for i, item in enumerate(items)
        )
        cell_w = max(cell_w, label_width + 20)

    results: list[dict[str, Any]] = []
    for b_idx in range(total_boards):
        chunk = items[b_idx * per_board : (b_idx + 1) * per_board]
        actual_rows = math.ceil(len(chunk) / cols)
        board_w = pad + cols * (cell_w + pad)
        board_h = top_bar_h + pad + actual_rows * (cell_h + pad)

        board = Image.new("RGB", (board_w, board_h), (15, 17, 22))
        draw = ImageDraw.Draw(board)
        draw.rectangle([0, 0, board_w, top_bar_h], fill=(28, 36, 52))
        header = f"{title_prefix}  |  BOARD {b_idx + 1}/{total_boards}  ({len(chunk)} frames)"
        draw.text((pad + 4, 14), header, fill=(255, 232, 130), font=font_title)

        labels_on_board: list[str] = []
        for idx, item in enumerate(chunk):
            r = idx // cols
            c = idx % cols
            x0 = pad + c * (cell_w + pad)
            y0 = top_bar_h + pad + r * (cell_h + pad)

            draw.rectangle([x0, y0, x0 + cell_w, y0 + cell_h], fill=(28, 31, 39), outline=(72, 82, 104), width=2)
            draw.rectangle([x0 + 2, y0 + 2, x0 + cell_w - 2, y0 + cell_hdr_h], fill=(38, 48, 68))

            label = str(item.get("label") or f"frame_{idx + 1:02d}")
            sub = str(item.get("sublabel") or "")
            labels_on_board.append(label)
            draw.text((x0 + 10, y0 + 5), label if strict else _truncate_text(label, 42), fill=(255, 255, 255), font=font_label)
            if sub:
                draw.text((x0 + 10, y0 + 26), _truncate_text(sub, 58), fill=(175, 196, 224), font=font_sub)

            raw_path = item.get("path")
            src_path = Path(raw_path) if raw_path else None
            if strict:
                if not raw_path:
                    raise ValueError(f"strict board item missing path: label={label}")
                if not src_path or not src_path.is_file():
                    raise ValueError(f"strict board source missing: label={label}, path={raw_path}")
                try:
                    with Image.open(src_path) as im:
                        tile = fit_image_contain(im, cell_img_w, cell_img_h)
                except Exception as exc:
                    raise ValueError(f"strict board source unreadable: label={label}, path={src_path}: {exc}") from exc
            elif src_path and src_path.is_file():
                try:
                    with Image.open(src_path) as im:
                        tile = fit_image_contain(im, cell_img_w, cell_img_h)
                except Exception as exc:
                    tile = make_placeholder(cell_img_w, cell_img_h, f"OPEN ERR: {exc}")
            else:
                tile = make_placeholder(cell_img_w, cell_img_h, f"MISSING: {label}")
            board.paste(tile, (x0 + 8, y0 + cell_hdr_h + 6))

        out_path = out_dir / f"{file_prefix}_{b_idx + 1:02d}.png"
        save_png_atomic(board, out_path)
        results.append({
            "board_index": b_idx + 1,
            "file": str(out_path),
            "filename": out_path.name,
            "width": board_w,
            "height": board_h,
            "labels": labels_on_board,
        })
    return results


def render_scene_continuity_strip(
    items: list[dict[str, Any]],
    out_dir: Path,
    *,
    title_prefix: str,
    file_prefix: str = "continuity_strip",
    max_boards: int = 9,
) -> list[dict[str, Any]]:
    """Render chronological P1 reference frames or P2 picks in caller-supplied order."""
    if max_boards < 1:
        raise ValueError("max_boards must be positive")
    frames = []
    for item in items:
        label = f"{item['segment_key']} | {item['unit_id']}"
        if not item.get("path"):
            raise ValueError(f"Missing continuity frame for {label}")
        pick = item.get("pick_index")
        frames.append({
            "label": label,
            "sublabel": f"pick #{pick}" if pick is not None else "",
            "path": item["path"],
        })
    return render_p1_audit_boards(
        frames, out_dir, title_prefix, file_prefix, min(max_boards, 9), strict=True,
    )


def _draw_index_badge(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    label: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int] = (255, 200, 32),
    text_fill: tuple[int, int, int] = (15, 17, 22),
) -> None:
    box_w = 54 if len(label) == 1 else max(68, 22 * len(label) + 20)
    box_h = 50
    draw.rectangle([x, y, x + box_w, y + box_h], fill=fill, outline=(12, 14, 18), width=4)
    draw.text((x + (16 if len(label) == 1 else 12), y + 4), label, fill=text_fill, font=font)


def _open_fitted_or_placeholder(path: Path | None, w: int, h: int, missing_msg: str) -> Image.Image:
    if path and path.is_file():
        try:
            with Image.open(path) as im:
                return fit_image_contain(im, w, h)
        except Exception as exc:
            return make_placeholder(w, h, f"OPEN ERR: {exc}")
    return make_placeholder(w, h, missing_msg)


def render_p2_qc_board(
    *,
    unit_id: str,
    batch_id: str,
    round_num: int,
    page_index: int,
    total_pages: int,
    ref_items: list[dict[str, Any]],
    candidate_items: list[dict[str, Any]],
    out_path: Path,
    pick_grid_path: Path | None = None,
    exact_person_count: int | None = None,
    white_bg_check: bool = False,
    terminal_error: str | None = None,
) -> dict[str, Any]:
    """Render 1 high-clarity comparison board PNG for a single P2 unit.

    Left pane: labeled references (clean source ref + Stage A masters [+ Round 1 initial in round 2]).
    Right pane: 2x2 Flow candidates with bold 1..4 corner badges (or pick_grid / terminal error box).
    """
    board_w = 1920
    board_h = 1040
    top_bar_h = 84
    pad = 16
    left_w = 600
    right_x = pad + left_w + pad
    right_w = board_w - right_x - pad
    content_y = top_bar_h + pad
    content_h = board_h - content_y - pad

    board = Image.new("RGB", (board_w, board_h), (14, 16, 22))
    draw = ImageDraw.Draw(board)

    # Top banner with prominent Unit_ID (anti-filename-swallowing lock)
    draw.rectangle([0, 0, board_w, top_bar_h], fill=(24, 34, 54))
    draw.line([(0, top_bar_h - 1), (board_w, top_bar_h - 1)], fill=(255, 204, 64), width=3)
    font_unit = load_font(30, bold=True)
    font_meta = load_font(17, bold=False)
    font_slot = load_font(16, bold=True)
    font_badge = load_font(34, bold=True)

    title_tag = f"UNIT_ID: {unit_id}"
    draw.text((pad + 4, 10), _truncate_text(title_tag, 72), fill=(255, 232, 118), font=font_unit)

    meta_parts = [
        f"Batch: {batch_id}",
        f"Round {round_num}",
        f"Page {page_index}/{total_pages}",
        f"Mode: {'补救复审' if round_num == 2 else '首轮4x选优'}",
    ]
    if exact_person_count is not None:
        meta_parts.append(f"Persons: {exact_person_count}")
    if white_bg_check:
        meta_parts.append("[CHECK #FFFFFF PURE WHITE BG]")
    if terminal_error:
        meta_parts.append(f"[TERMINAL: {terminal_error}]")
    draw.text((pad + 4, 50), _truncate_text("  |  ".join(meta_parts), 128), fill=(195, 214, 240), font=font_meta)

    # Left pane: Reference slots (up to 4 stacked panels so Round 2 keeps clean ref + scene + character + initial)
    refs_to_draw = ref_items[:4] if ref_items else [{"label": "REF · 缺失参考图", "path": None, "accent": False}]
    n_refs = len(refs_to_draw)
    slot_gap = 12
    slot_h = (content_h - slot_gap * (n_refs - 1)) // n_refs
    slot_hdr_h = 34

    for idx, ritem in enumerate(refs_to_draw):
        sy = content_y + idx * (slot_h + slot_gap)
        is_accent = bool(ritem.get("accent"))
        border_col = (80, 210, 235) if is_accent else (76, 90, 118)
        hdr_fill = (26, 74, 92) if is_accent else (34, 44, 64)
        draw.rectangle([pad, sy, pad + left_w, sy + slot_h], fill=(24, 27, 34), outline=border_col, width=2)
        draw.rectangle([pad + 2, sy + 2, pad + left_w - 2, sy + slot_hdr_h], fill=hdr_fill)
        rlabel = str(ritem.get("label") or f"REF {idx + 1}")
        draw.text((pad + 10, sy + 6), _truncate_text(rlabel, 42), fill=(255, 255, 255), font=font_slot)

        img_w = left_w - 12
        img_h = max(60, slot_h - slot_hdr_h - 10)
        rpath = Path(ritem["path"]) if ritem.get("path") else None
        tile = _open_fitted_or_placeholder(rpath, img_w, img_h, f"MISSING: {rlabel}")
        board.paste(tile, (pad + 6, sy + slot_hdr_h + 4))

    # Right pane: 2x2 Flow Candidates with bold 1..4 badges
    right_hdr_h = 36
    draw.rectangle([right_x, content_y, right_x + right_w, content_y + content_h], fill=(22, 25, 32), outline=(88, 102, 132), width=2)
    draw.rectangle([right_x + 2, content_y + 2, right_x + right_w - 2, content_y + right_hdr_h], fill=(40, 48, 68))
    right_title = (
        f"FLOW {'REMEDY ' if round_num == 2 else ''}CANDIDATES  (照抄角标 1 / 2 / 3 / 4 填写 pick_index)"
    )
    draw.text((right_x + 12, content_y + 7), right_title, fill=(255, 235, 160), font=font_slot)

    grid_x = right_x + 10
    grid_y = content_y + right_hdr_h + 10
    grid_w = right_w - 20
    grid_h = content_h - right_hdr_h - 20

    valid_cands = [c for c in candidate_items if c.get("path") and Path(c["path"]).is_file()]
    if len(valid_cands) > 4:
        raise ValueError(f"render_p2_qc_board supports at most 4 candidates, got {len(valid_cands)}")

    if terminal_error and not valid_cands and not (pick_grid_path and pick_grid_path.is_file()):
        err_tile = make_placeholder(grid_w, grid_h, f"FLOW TERMINAL BLOCKED: {terminal_error}")
        board.paste(err_tile, (grid_x, grid_y))
    elif valid_cands:
        # Render explicit 2x2 tiles (or 1x1 / 2x1 if count <= 2, while preserving exact candidate indices)
        n_cands = len(valid_cands)
        if n_cands == 1:
            cols, rows = 1, 1
        elif n_cands == 2:
            cols, rows = 2, 1
        else:
            cols, rows = 2, 2
        cell_gap = 12
        cw = (grid_w - cell_gap * (cols - 1)) // cols
        ch = (grid_h - cell_gap * (rows - 1)) // rows
        for pos, cand in enumerate(valid_cands[:4]):
            rr = pos // cols
            cc = pos % cols
            cx = grid_x + cc * (cw + cell_gap)
            cy = grid_y + rr * (ch + cell_gap)
            tile = _open_fitted_or_placeholder(Path(cand["path"]), cw, ch, f"CAND {cand.get('index', pos + 1)} ERR")
            board.paste(tile, (cx, cy))
            draw.rectangle([cx, cy, cx + cw - 1, cy + ch - 1], outline=(110, 126, 158), width=2)
            idx_num = str(cand.get("index", pos + 1))
            _draw_index_badge(draw, cx + 10, cy + 10, idx_num, font_badge)
    elif pick_grid_path and pick_grid_path.is_file():
        tile = _open_fitted_or_placeholder(pick_grid_path, grid_w, grid_h, "PICK GRID OPEN ERR")
        board.paste(tile, (grid_x, grid_y))
        half_w = grid_w // 2
        half_h = grid_h // 2
        for pos, (ox, oy) in enumerate([(0, 0), (half_w, 0), (0, half_h), (half_w, half_h)], start=1):
            _draw_index_badge(draw, grid_x + ox + 12, grid_y + oy + 12, str(pos), font_badge)
    else:
        empty_tile = make_placeholder(grid_w, grid_h, f"NO CANDIDATES FOUND FOR {unit_id}")
        board.paste(empty_tile, (grid_x, grid_y))

    save_png_atomic(board, out_path)
    return {
        "unit_id": unit_id,
        "file": str(out_path),
        "filename": out_path.name,
        "width": board_w,
        "height": board_h,
        "candidate_count": len(valid_cands),
        "used_pick_grid_fallback": (not valid_cands) and bool(pick_grid_path and pick_grid_path.is_file()),
        "terminal_error": terminal_error,
    }
