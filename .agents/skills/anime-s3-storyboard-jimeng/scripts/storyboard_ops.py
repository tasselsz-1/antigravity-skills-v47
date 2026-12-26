# -*- coding: utf-8 -*-
"""第三步故事板拼图、180°局部裁图、小比例人物垫图、纯灰锁死与双分叉交接校验。

用法：
  python storyboard_ops.py assemble --out 故事板.png --panels p1.png p2.png p3.png p4.png
  python storyboard_ops.py patch --board 故事板.png --panel 2 --src 新单帧.png
  python storyboard_ops.py to-gray 图.png
  python storyboard_ops.py check-gray 图.png
  python storyboard_ops.py crop-scene --src 场景母图.png --out 局部参考.png --box 0.45,0.15,1.0,0.95
  python storyboard_ops.py scale-cast --src 多人物合一.png --out 小比例垫图.png --ratio 0.33
  python storyboard_ops.py check-handoff SERIES ep01 --target h3 --write-handoff
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import make_prompts as prompts  # noqa: E402

GAP = 4
RATIOS = {"16:9", "9:16", "1:1", "4:3"}


def speaking_cast_for_part(part, cast):
    """筛选本段实际开口说话的出场角色，用于按说话人绑定 H3 音色参考（上限 3 段）。"""
    if not part:
        return list(cast)

    raw_speakers = []
    has_dialogue = False

    if "lines" in part and part["lines"] is not None:
        for item in part["lines"]:
            if not isinstance(item, dict):
                continue
            sp = (item.get("speaker") or "").strip()
            tx = (item.get("text") or "").strip()
            if sp or tx:
                has_dialogue = True
            if sp:
                raw_speakers.append(sp)
        if not has_dialogue:
            return []
    else:
        for sh in part.get("shots") or []:
            raw = (sh.get("dialogue") or "").strip()
            if not raw or raw == "无":
                continue
            has_dialogue = True
            for seg in re.split(r"[\r\n]+", raw):
                seg = seg.strip()
                if not seg or seg == "无":
                    continue
                m = re.match(r"^([^：（(:]+)(?:（[^）]*）)?[：:]\s*(.+)$", seg)
                if m:
                    sp = m.group(1).strip()
                    if sp:
                        raw_speakers.append(sp)
        if not has_dialogue:
            return []

    if not raw_speakers:
        return list(cast)

    matched_ids = set()
    for sp in raw_speakers:
        cleaned = re.sub(r"[（(][^）)]*[）)]", "", sp).strip()
        if not cleaned:
            continue
        tokens = [t.strip() for t in re.split(r"[、,，/&+和与\s]+", cleaned) if t.strip()]
        for c in cast:
            cid = str(c.get("id") or c.get("name") or "")
            name = (c.get("name") or "").strip()
            if not name:
                continue
            if cleaned == name or name in tokens or (cid and cid in tokens) or (len(name) >= 2 and name in cleaned):
                matched_ids.add(cid)
        for tok in tokens:
            if len(tok) < 2:
                continue
            uniq = [
                str(c.get("id") or c.get("name") or "")
                for c in cast
                if tok in ((c.get("name") or "").strip())
            ]
            if len(uniq) == 1:
                matched_ids.add(uniq[0])

    return [c for c in cast if str(c.get("id") or c.get("name") or "") in matched_ids]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def png_path(path):
    path = Path(path)
    require(path.suffix.lower() == ".png", f"输出/编辑目标必须为 .png，防止有损编码: {path}")
    return path


def atomic_png(im, path, force_gray=True):
    path = png_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.stem + ".", suffix=".tmp", dir=path.parent)
    os.close(fd)
    try:
        out_im = im.convert("L").convert("RGB") if force_gray else im.convert("RGB")
        out_im.save(tmp, format="PNG")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def boxes(width, height):
    require(width >= 100 and height >= 100, "画布宽高至少 100 像素，以容纳序号及 4px 分隔线")
    x0, y0 = (width - GAP) // 2, (height - GAP) // 2
    return [
        (0, 0, x0, y0),
        (x0 + GAP, 0, width, y0),
        (0, y0 + GAP, x0, height),
        (x0 + GAP, y0 + GAP, width, height),
    ]


def font():
    for path in (
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/msyhbd.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if Path(path).is_file():
            return ImageFont.truetype(path, 20)
    return ImageFont.load_default()


def stamp(im, rect, number):
    x, y = rect[0] + 6, rect[1] + 6
    draw = ImageDraw.Draw(im)
    draw.rectangle((x, y, x + 28, y + 28), fill="white", outline="black", width=2)
    text = str(number)
    f = font()
    left, top, right, bottom = draw.textbbox((0, 0), text, font=f)
    draw.text(
        (x + (28 - right + left) // 2 - left, y + (28 - bottom + top) // 2 - top),
        text,
        font=f,
        fill="black",
    )


def lock(im):
    rects = boxes(*im.size)
    draw = ImageDraw.Draw(im)
    x0, y0 = rects[0][2], rects[0][3]
    draw.rectangle((x0, 0, x0 + GAP - 1, im.height - 1), fill="black")
    draw.rectangle((0, y0, im.width - 1, y0 + GAP - 1), fill="black")
    for i, rect in enumerate(rects, 1):
        stamp(im, rect, i)


def panel_image(src, rect):
    with Image.open(src) as raw:
        im = ImageOps.exif_transpose(raw).convert("L")
        return ImageOps.fit(
            im,
            (rect[2] - rect[0], rect[3] - rect[1]),
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        ).convert("RGB")


def assemble(args):
    out = png_path(args.out)
    require(out.resolve() not in [Path(p).resolve() for p in args.panels], "输出不得覆盖输入单帧")
    im = Image.new("RGB", (args.width, args.height), "black")
    for rect, src in zip(boxes(*im.size), args.panels):
        im.paste(panel_image(src, rect), rect[:2])
    lock(im)
    atomic_png(im, out, force_gray=True)
    print(f"ASSEMBLED | {out} | {im.width}x{im.height} | gray=true")


def patch(args):
    board = png_path(args.board)
    require(board.resolve() != Path(args.src).resolve(), "新单帧不能是故事板本身")
    with Image.open(board) as raw:
        require(raw.format == "PNG", "故事板必须为真实 PNG")
        im = raw.convert("L").convert("RGB")
    rect = boxes(*im.size)[args.panel - 1]
    im.paste(panel_image(args.src, rect), rect[:2])
    lock(im)
    atomic_png(im, board, force_gray=True)
    print(f"PATCHED | {board} | panel={args.panel} | gray=true")


def is_gray(path):
    with Image.open(path) as raw:
        rgb = raw.convert("RGB")
        r, g, b = rgb.split()
        return ImageChops.difference(r, g).getbbox() is None and ImageChops.difference(g, b).getbbox() is None


def to_gray(args):
    path = png_path(args.image)
    with Image.open(path) as raw:
        im = raw.copy()
    atomic_png(im, path, force_gray=True)
    print(f"GRAY | {path} | R=G=B")


def check_gray(args):
    require(is_gray(args.image), f"彩色像素泄露: {args.image}")
    print(f"PASS | {args.image} | R=G=B")


def crop_scene(args):
    """按 0~1 比例框从封板场景母图裁出 16:9 局部参考图（不镜像，严守 180° 轴线）。"""
    coords = [float(x.strip()) for x in args.box.split(",")]
    require(len(coords) == 4, "--box 须为 x0,y0,x1,y1 四个 0~1 比例值")
    x0, y0, x1, y1 = coords
    require(0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0, "--box 范围须满足 0 <= x0 < x1 <= 1 且 0 <= y0 < y1 <= 1")
    with Image.open(args.src) as raw:
        im = ImageOps.exif_transpose(raw).convert("RGB")
        w, h = im.size
        cropped = im.crop((int(round(x0 * w)), int(round(y0 * h)), int(round(x1 * w)), int(round(y1 * h))))
        fitted = ImageOps.fit(cropped, (args.width, args.height), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    atomic_png(fitted, args.out, force_gray=False)
    print(f"CROPPED_SCENE | {args.out} | {args.width}x{args.height} | box={args.box}")


def scale_cast(args):
    """将纯白无底人物联图精确缩放到目标画高比例并居中落底，供远景/全景双垫图控比例。"""
    require(0.15 <= args.ratio <= 0.90, "--ratio 须在 0.15~0.90 之间（远景建议 0.30–0.35，中景 0.55）")
    with Image.open(args.src) as raw:
        im = ImageOps.exif_transpose(raw).convert("RGB")
        # 自动裁剪纯白外边，按真实人物高度缩放
        bg = Image.new("RGB", im.size, (255, 255, 255))
        diff = ImageChops.difference(im, bg).convert("L")
        mask = diff.point(lambda v: 255 if v > 12 else 0)
        bbox = mask.getbbox()
        subject = im.crop(bbox) if bbox else im
        target_h = int(round(args.height * args.ratio))
        scale = target_h / max(1, subject.height)
        target_w = int(round(subject.width * scale))
        if target_w > int(args.width * 0.92):
            scale = (args.width * 0.92) / max(1, subject.width)
            target_w = int(round(subject.width * scale))
            target_h = int(round(subject.height * scale))
        resized = subject.resize((max(1, target_w), max(1, target_h)), Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", (args.width, args.height), (255, 255, 255))
        px = (args.width - resized.width) // 2
        bottom_margin = int(round(args.height * args.bottom_margin))
        py = max(0, args.height - resized.height - bottom_margin)
        canvas.paste(resized, (px, py))
    atomic_png(canvas, args.out, force_gray=False)
    print(f"SCALED_CAST | {args.out} | {args.width}x{args.height} | height_ratio={resized.height / args.height:.2f}")


def read_json(path):
    with path.open(encoding="utf-8") as f:
        value = json.load(f)
    require(isinstance(value, dict), f"JSON 顶层须为对象: {path}")
    return value


def inside(root, rel):
    require(isinstance(rel, str) and bool(rel.strip()), "文件引用必须为非空相对路径")
    path = Path(rel)
    require(not path.is_absolute() and not path.drive, f"引用不得为绝对路径: {rel}")
    resolved = (root / path).resolve()
    require(resolved.is_relative_to(root), f"引用越出 SERIES: {rel}")
    return resolved


def existing(root, rel):
    path = inside(root, rel)
    require(path.is_file(), f"缺少引用文件: {rel}")
    require(path.stat().st_size > 0, f"引用为空文件: {rel}")
    return path


def positive_number(value, label):
    require(
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0,
        f"{label} 须为有限正数",
    )
    return float(value)


def collection(s, key, root, target):
    items = s.get(key, [])
    require(isinstance(items, list), f"{key} 须为数组")
    ids = set()
    for item in items:
        require(isinstance(item, dict), f"{key} 元素须为对象")
        for field in ("id", "name", "look"):
            require(isinstance(item.get(field), str) and item[field].strip(), f"{key} 缺少 {field}")
        require(item["id"] not in ids, f"{key} id 重复: {item['id']}")
        ids.add(item["id"])
        require(isinstance(item.get("ref", ""), str), f"{key}.ref 须为字符串")
        if key == "characters":
            require(bool(item.get("ref")), f"角色 {item['id']} 缺少 ref")
            if target == "h3":
                require(isinstance(item.get("brief"), str) and item["brief"].strip(), f"H3 角色 {item['id']} 缺少 brief")
        if item.get("ref"):
            image = existing(root, item["ref"])
            with Image.open(image) as im:
                im.verify()
        if item.get("voice_ref"):
            existing(root, item["voice_ref"])
    return items


def normalized(text):
    return text.replace("\r\n", "\n").rstrip() + "\n"


def validate_handoff(series, ep, target):
    root = Path(series).resolve()
    require(re.fullmatch(r"ep\d+", ep, re.IGNORECASE), "集号须为 epNN")
    ep_dir = inside(root, ep)
    s = read_json(root / "series.json")
    e = read_json(ep_dir / "episode.json")
    require(s.get("ratio", "16:9") in RATIOS, "ratio 须为 16:9、9:16、1:1、4:3 之一")
    require(isinstance(s.get("dialogue", False), bool), "dialogue 须为布尔值")
    if target == "h3":
        require("dialogue" in s, "H3 工程须明确 dialogue")
        require(isinstance(s.get("scale_rule"), str) and s["scale_rule"].strip(), "H3 工程缺少 scale_rule")
    require(isinstance(s.get("style"), str) and s["style"].strip(), "series.json 缺少 style")
    chars = collection(s, "characters", root, target)
    collection(s, "groups", root, target)
    collection(s, "scenes", root, target)
    require(isinstance(e.get("title"), str) and e["title"].strip(), "episode 缺少 title")
    positive_number(e.get("duration"), "全集 duration")
    parts = e.get("parts")
    require(isinstance(parts, list) and bool(parts), "parts 须为非空数组")
    tags = set()
    for k, p in enumerate(parts):
        require(isinstance(p, dict), "part 须为对象")
        tag = prompts.part_tag(k, p)
        require(isinstance(tag, str) and re.fullmatch(r"[A-Za-z0-9_-]+", tag), f"不安全的 part.id: {tag}")
        require(tag.lower() not in tags, f"part.id 重复: {tag}")
        tags.add(tag.lower())
        dur = positive_number(p.get("duration", e["duration"] / len(parts)), f"{tag} duration")
        if target == "h3":
            require(10 <= dur <= 15, f"H3 {tag} 为 {dur:g} 秒，必须 10–15 秒；30 秒请拆段")
        else:
            require(dur <= 30, f"即梦 {tag} 超过 30 秒")
        shots = p.get("shots")
        require(isinstance(shots, list) and bool(shots), f"{tag} 无镜头")
        for shot in shots:
            require(isinstance(shot, dict), f"{tag} shot 须为对象")
            require(positive_number(shot.get("dur"), f"{tag} shot.dur") >= 2, f"{tag} 镜头不足 2 秒")
            require(isinstance(shot.get("desc"), str) and shot["desc"].strip(), f"{tag} 镜头缺少 desc")
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            prompts.check_parts(e)
        except SystemExit as exc:
            raise ValueError(str(exc)) from exc

    multi = len(parts) > 1
    summary = []
    cursor = 0.0
    for k, p in enumerate(parts):
        tag = prompts.part_tag(k, p)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                refs, cast, groups, scenes = prompts.refs_for(str(root), s, e, p, tag, multi, ep)
        except SystemExit as exc:
            raise ValueError(str(exc)) from exc
        require(len(refs) <= 9, f"{tag} 参考图超过 9 张")
        speaking_cast = speaking_cast_for_part(p, cast)
        voice_refs = list(dict.fromkeys(c["voice_ref"] for c in speaking_cast if c.get("voice_ref")))
        require(len(voice_refs) <= 3, f"{tag} 开口角色音色引用超过 3 段（共 {len(voice_refs)} 段）")
        for ref in refs:
            path = existing(root, ref["file"])
            if ref["kind"] == "board":
                if target == "h3":
                    allowed = (
                        {f"{ep}/storyboards/故事板_{tag}.png"}
                        if multi
                        else {f"{ep}/storyboards/故事板.png", f"{ep}/故事板.png"}
                    )
                    require(path in {inside(root, rel) for rel in allowed}, f"H3 故事板不符合标准命名: {ref['file']}")
                with Image.open(path) as im:
                    require(im.format == "PNG", f"故事板必须为 PNG: {ref['file']}")
                    im.verify()
                require(is_gray(path), f"故事板含彩色像素: {ref['file']}")
        per = float(p.get("duration", e["duration"] / len(parts)))
        suffix = f"_{tag}" if multi else ""
        video_rel = f"{ep}/prompts/2_视频{suffix}.txt"
        board_prompt = f"{ep}/prompts/1_故事板{suffix}.txt"
        video_file = existing(root, video_rel)
        expected_video = prompts.video_prompt(s, e, p, p["shots"], refs, cast, groups, scenes, k + 1, cursor, per)
        require(normalized(video_file.read_text(encoding="utf-8")) == normalized(expected_video), f"{tag} 视频提示词与当前 JSON 不一致，请重跑 make_prompts.py")
        expected_board = prompts.storyboard_prompt(s, e, p, refs, groups, scenes, ep, tag, multi)
        board_text = existing(root, board_prompt).read_text(encoding="utf-8")
        require(normalized(board_text) == normalized(expected_board), f"{tag} 故事板提示词过期，请重跑 make_prompts.py")
        summary.append({
            "id": tag,
            "duration": per,
            "references": [r["file"] for r in refs],
            "reference_count": len(refs),
            "board": refs[-1]["file"],
            "voice_refs": voice_refs,
            "video_prompt": video_rel,
        })
        cursor += per

    existing(root, "log.md")
    for sub in ("refs", f"{ep}/clips", f"{ep}/review"):
        require(inside(root, sub).is_dir(), f"缺少工程目录: {sub}")

    rendered = {}
    def capture(path, text):
        rendered[Path(path)] = normalized(text)
    with contextlib.redirect_stdout(io.StringIO()):
        prompts.episode(str(root), s, ep, [], write_output=capture)
    for path, expected in rendered.items():
        rel = path.relative_to(root).as_posix()
        actual = existing(root, rel).read_text(encoding="utf-8")
        require(normalized(actual) == expected, f"交付文本过期: {rel}；请重跑 make_prompts.py")

    return {
        "status": "PASS",
        "scope": "static_only",
        "target": target,
        "series": str(root),
        "episode": ep,
        "parts": summary,
        "duration": cursor,
        "dialogue": s.get("dialogue", False),
        "voice_ref_present": any(c.get("voice_ref") for c in chars),
        "visual_qc": "待附独立视觉子代理原尺寸 PASS 与图文对齐记录；静态检查不代表视觉封板",
    }


def write_handoff(result):
    root = Path(result["series"])
    ep = result["episode"]
    text = [
        f"# {ep.upper()} 第三步封板与 AGY 第四/五/六步交接清单",
        "",
        f"- SERIES：`{root}`",
        f"- 集号：`{ep}`",
        f"- 总段数：{len(result['parts'])}；总时长：{result['duration']:g} 秒；每段均 10–15 秒（符合 H3 原生上限）",
        "- 静态验收：PASS（全部引用与纯灰 PNG 故事板真实存在，单段图 ≤9、音色 ≤3，即梦 18 槽位提示词与当前 JSON 100% 同步）",
        f"- 有声模式：{'中文普通话' if result['dialogue'] else '无台词动作喜剧'}；voice_ref：{'有' if result['voice_ref_present'] else '无'}",
        f"- 视觉与图文封板：{result['visual_qc']}",
        "",
        "| 段号 | 时长/秒 | 图数 | 故事板 | 即梦提示词 | 音色引用 |",
        "|---|---:|---:|---|---|---|",
    ]
    for p in result["parts"]:
        text.append(
            f"| {p['id']} | {p['duration']:g} | {p['reference_count']} | `{p['board']}` | `{p['video_prompt']}` | {', '.join(p['voice_refs']) or '无'} |"
        )
    text += [
        "",
        "## 分叉点 1：转交 AGY 执行第四步（转 H3 提示词）→ 第五步（网盘上传）→ 第六步（Colab 生视频）",
        "",
        f"> 第四步即梦转H3：处理 {root} 的 {ep}，从即梦提示词转换并硬校验生成 H3 专用提示词与 manifest.json（默认 h200-max + 768p）。",
        f"> 第五步网盘上传：将 {root} 的 {ep} 素材与 manifest.json 上传至 Google Drive（gdrive:）并做远端核验。",
        f"> 第六步Colab生视频：按 {root} 的 {ep} 已校验 manifest.json 与 upload_receipt.json 启动 Colab G4 96GB 无损出片并抽帧质检。",
        "",
        "## 分叉点 2：走即梦画布生视频（`anime-b2-jimeng-video`）",
        "",
        f"打开 `{ep}/即梦画布制作总控索引.md` 与逐段 `prompts/2_视频*.txt`，按 `@图` 顺序框选节点先出 480p 验片再超清；成片落入 `{ep}/clips/` 后跑抽帧质检与拼接。",
        "",
    ]
    dest = root / ep / "AGY_H3交接清单.md"
    content = "\n".join(text)
    fd, tmp = tempfile.mkstemp(prefix="handoff.", suffix=".tmp", dir=dest.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return str(dest)


def check_handoff(args):
    require(not args.write_handoff or args.target == "h3", "--write-handoff 仅用于 --target h3")
    result = validate_handoff(args.series, args.episode, args.target)
    if args.write_handoff:
        result["handoff_file"] = write_handoff(result)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("assemble")
    p.add_argument("--out", required=True)
    p.add_argument("--panels", nargs=4, required=True)
    p.add_argument("--width", type=int, default=1376)
    p.add_argument("--height", type=int, default=768)
    p.set_defaults(action=assemble)

    p = sub.add_parser("patch")
    p.add_argument("--board", required=True)
    p.add_argument("--panel", type=int, choices=range(1, 5), required=True)
    p.add_argument("--src", required=True)
    p.set_defaults(action=patch)

    for name, action in (("to-gray", to_gray), ("check-gray", check_gray)):
        p = sub.add_parser(name)
        p.add_argument("image")
        p.set_defaults(action=action)

    p = sub.add_parser("crop-scene")
    p.add_argument("--src", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--box", required=True, help="x0,y0,x1,y1 (0~1)")
    p.add_argument("--width", type=int, default=1376)
    p.add_argument("--height", type=int, default=768)
    p.set_defaults(action=crop_scene)

    p = sub.add_parser("scale-cast")
    p.add_argument("--src", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--ratio", type=float, default=0.33, help="目标人物占画高比例（远景0.30-0.35，中景0.55）")
    p.add_argument("--bottom-margin", type=float, default=0.08, help="底部留白比例（默认 0.08）")
    p.add_argument("--width", type=int, default=1376)
    p.add_argument("--height", type=int, default=768)
    p.set_defaults(action=scale_cast)

    p = sub.add_parser("check-handoff")
    p.add_argument("series")
    p.add_argument("episode")
    p.add_argument("--target", choices=("h3", "jimeng"), default="h3")
    p.add_argument("--write-handoff", action="store_true")
    p.set_defaults(action=check_handoff)

    args = parser.parse_args()
    try:
        args.action(args)
    except (ValueError, OSError, KeyError, TypeError, IndexError) as exc:
        print(f"FAIL | {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
