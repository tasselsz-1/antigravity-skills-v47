# -*- coding: utf-8 -*-
"""成片拼接与局部补拍替换（兼容即梦与 MiniMax-H3 24fps/30fps）。

用法：
  python compile.py concat 输出.mp4 A.mp4 B.mp4 ... [--fps 24] [--titles "第1集" "第2集"]
  python compile.py replace 成片.mp4 开始秒 结束秒 补拍.mp4 输出.mp4 [--fps 24]

默认自动继承第一条视频的分辨率与原生帧率（如 H3 保持 24fps），避免多余帧率转换产生画面微抖。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8")

FONTS = [
    "C:/Windows/Fonts/msyhbd.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
]


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        sys.exit("ffmpeg 出错：\n" + r.stderr[-1500:])
    return r


def probe_video(path: str) -> tuple[int, int, float]:
    r = run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate",
        "-of", "json", path,
    ])
    s = json.loads(r.stdout)["streams"][0]
    fps_raw = s.get("r_frame_rate", "24/1")
    try:
        num, den = fps_raw.split("/")
        fps = round(float(num) / float(den), 3) if float(den) else 24.0
    except Exception:
        fps = 24.0
    if fps <= 0 or fps > 120:
        fps = 24.0
    return int(s["width"]), int(s["height"]), fps


def has_audio(path: str) -> bool:
    r = run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", path])
    return bool(r.stdout.strip())


def normalize(src: str, dst: str, w: int, h: int, fps: float, start=None, dur=None) -> None:
    cmd = ["ffmpeg", "-v", "error", "-y"]
    if start is not None:
        cmd += ["-ss", str(start)]
    cmd += ["-i", src]
    if not has_audio(src):
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-shortest"]
    if dur is not None:
        cmd += ["-t", str(dur)]
    cmd += [
        "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps:g},setsar=1,format=yuv420p",
        "-c:v", "libx264", "-crf", "18", "-preset", "medium",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", dst,
    ]
    run(cmd)


def title_card(text: str, dst: str, w: int, h: int, fps: float) -> None:
    from PIL import Image, ImageDraw, ImageFont
    font = next((ImageFont.truetype(p, h // 12) for p in FONTS if os.path.exists(p)), ImageFont.load_default())
    im = Image.new("RGB", (w, h), "black")
    d = ImageDraw.Draw(im)
    tw = d.textlength(text, font=font)
    d.text(((w - tw) / 2, h / 2 - h // 20), text, fill="white", font=font)
    png = dst + ".png"
    im.save(png)
    run([
        "ffmpeg", "-v", "error", "-y", "-loop", "1", "-t", "1.5", "-i", png,
        "-f", "lavfi", "-t", "1.5", "-i", "anullsrc=r=44100:cl=stereo",
        "-vf", f"fps={fps:g},format=yuv420p", "-c:v", "libx264",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", dst,
    ])
    os.remove(png)


def concat_files(parts: list[str], out: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
        for p in parts:
            f.write("file '%s'\n" % os.path.abspath(p).replace("\\", "/").replace("'", r"'\''"))
        lst = f.name
    try:
        run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", out])
    finally:
        if os.path.exists(lst):
            os.remove(lst)


def extract_fps_flag(args: list[str]) -> tuple[list[str], float | None]:
    clean = []
    fps_val = None
    i = 0
    while i < len(args):
        if args[i] == "--fps" and i + 1 < len(args):
            fps_val = float(args[i + 1])
            i += 2
        else:
            clean.append(args[i])
            i += 1
    return clean, fps_val


def cmd_concat(raw_args: list[str]) -> None:
    args, fps_override = extract_fps_flag(raw_args)
    titles: list[str] = []
    if "--titles" in args:
        i = args.index("--titles")
        titles = args[i + 1:]
        args = args[:i]
    if len(args) < 2:
        sys.exit("用法：compile.py concat 输出.mp4 A.mp4 [B.mp4 ...] [--fps 24] [--titles ...]")
    out, files = args[0], args[1:]
    w, h, native_fps = probe_video(files[0])
    fps = fps_override or native_fps
    tmp = tempfile.mkdtemp(prefix="anime_concat_")
    try:
        parts = []
        for k, f in enumerate(files):
            if k < len(titles):
                t = os.path.join(tmp, f"t{k}.mp4")
                title_card(titles[k], t, w, h, fps)
                parts.append(t)
            n = os.path.join(tmp, f"{k}.mp4")
            normalize(f, n, w, h, fps)
            parts.append(n)
        concat_files(parts, out)
        print(f"拼好了：{out}（{len(files)} 条，{w}×{h} @ {fps:g}fps）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cmd_replace(raw_args: list[str]) -> None:
    args, fps_override = extract_fps_flag(raw_args)
    if len(args) != 5:
        sys.exit("用法：compile.py replace 成片.mp4 开始秒 结束秒 补拍.mp4 输出.mp4 [--fps 24]")
    base, a, b, patch, out = args[0], float(args[1]), float(args[2]), args[3], args[4]
    w, h, native_fps = probe_video(base)
    fps = fps_override or native_fps
    tmp = tempfile.mkdtemp(prefix="anime_replace_")
    try:
        p1, p2, p3 = (os.path.join(tmp, f"{i}.mp4") for i in range(3))
        normalize(base, p1, w, h, fps, 0, a)
        normalize(patch, p2, w, h, fps, 0, b - a)
        normalize(base, p3, w, h, fps, b, None)
        concat_files([p1, p2, p3], out)
        print(f"换好了：{out}（{a:g}–{b:g} 秒换成补拍，{w}×{h} @ {fps:g}fps）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "concat":
        cmd_concat(args)
    elif cmd == "replace":
        cmd_replace(args)
    else:
        sys.exit(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
