# -*- coding: utf-8 -*-
"""第一步原视频本地轻量拆解器：ffprobe 元数据 + 场景切点 + 带时间戳接触表 + 16kHz 音轨导出。

特点：
  - 100% 本地 ffmpeg/Pillow 运行，零云端成本；
  - 接触表每张默认 6x4 = 24 帧（配合 --fps 0.5 每张覆盖 48 秒，3 分钟视频仅 4 张图，
    可直接单批交由独立 flash 视觉子代理审读，主窗口零看图）。

用法：
  python extract_video_beats.py "<VIDEO_DIR>/ref.mp4" --out-dir "<PROJECT_DIR>/source_analysis/ref"
  python extract_video_beats.py "<VIDEO_DIR>/ref.mp4" --out-dir "<PROJECT_DIR>/source_analysis/ref" --fps 0.5 --cols 6 --rows 4
"""
from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8")


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError(f"命令失败 ({r.returncode}): {' '.join(cmd)}\n{r.stderr[-1200:]}")
    return r


def probe_video(video: Path) -> dict:
    r = run([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration,size,bit_rate:stream=codec_type,codec_name,width,height,r_frame_rate",
        "-of", "json", str(video),
    ])
    data = json.loads(r.stdout or "{}")
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    fps_raw = v.get("r_frame_rate", "0/1")
    try:
        num, den = fps_raw.split("/")
        fps = round(float(num) / float(den), 3) if float(den) else 0.0
    except Exception:
        fps = 0.0
    return {
        "source_path": str(video),
        "duration_sec": round(float(data.get("format", {}).get("duration", 0.0)), 2),
        "width": v.get("width"),
        "height": v.get("height"),
        "fps": fps,
        "video_codec": v.get("codec_name"),
        "has_audio": a is not None,
        "audio_codec": a.get("codec_name") if a else None,
    }


def detect_scene_cuts(video: Path, threshold: float) -> list[float]:
    r = run([
        "ffmpeg", "-hide_banner", "-i", str(video),
        "-vf", f"select='gt(scene,{threshold})',metadata=print",
        "-an", "-f", "null", "-",
    ], check=False)
    pts = [round(float(x), 2) for x in re.findall(r"pts_time:([\d.]+)", r.stderr)]
    return pts


def load_font(size: int = 18):
    for p in ("C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/msyhbd.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        if Path(p).is_file():
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def fmt_ts(sec: float) -> str:
    s = max(0, int(round(sec)))
    return f"{s // 60:02d}:{s % 60:02d}"


def build_contact_sheets(frames: list[Path], fps: float, out_dir: Path, cols: int, rows: int, thumb_w: int) -> list[str]:
    if not frames:
        return []
    per_sheet = cols * rows
    with Image.open(frames[0]) as sample:
        sw, sh = sample.size
    thumb_h = max(64, int(round(thumb_w * sh / max(1, sw))))
    pad = 4
    font = load_font(16)
    outputs: list[str] = []

    num_sheets = math.ceil(len(frames) / per_sheet)
    for si in range(num_sheets):
        batch = frames[si * per_sheet : (si + 1) * per_sheet]
        actual_rows = math.ceil(len(batch) / cols)
        sheet_w = cols * thumb_w + (cols + 1) * pad
        sheet_h = actual_rows * thumb_h + (actual_rows + 1) * pad
        canvas = Image.new("RGB", (sheet_w, sheet_h), (20, 20, 20))
        draw = ImageDraw.Draw(canvas)
        for bi, fp in enumerate(batch):
            global_idx = si * per_sheet + bi
            ts_sec = global_idx / fps
            r_idx, c_idx = divmod(bi, cols)
            x = pad + c_idx * (thumb_w + pad)
            y = pad + r_idx * (thumb_h + pad)
            with Image.open(fp) as im:
                tile = im.convert("RGB").resize((thumb_w, thumb_h), Image.Resampling.LANCZOS)
            canvas.paste(tile, (x, y))
            label = f"#{global_idx + 1:03d} {fmt_ts(ts_sec)}"
            bbox = draw.textbbox((0, 0), label, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            draw.rectangle((x + 4, y + 4, x + 12 + tw, y + 10 + th), fill=(0, 0, 0))
            draw.text((x + 8, y + 6), label, fill=(255, 255, 0), font=font)
        out_path = out_dir / f"contact_{si + 1:02d}.jpg"
        canvas.save(out_path, format="JPEG", quality=88)
        outputs.append(str(out_path))
    return outputs


def main() -> int:
    parser = argparse.ArgumentParser(description="本地拆解原视频：元数据 + 场景切点 + 带时间戳接触表 + 16kHz 音轨")
    parser.add_argument("video", help="原视频本地绝对路径")
    parser.add_argument("--out-dir", required=True, help="拆解产物输出目录")
    parser.add_argument("--fps", type=float, default=0.5, help="抽帧频率（默认 0.5 = 每2秒1帧）")
    parser.add_argument("--cols", type=int, default=6, help="每张接触表列数（默认 6）")
    parser.add_argument("--rows", type=int, default=4, help="每张接触表行数（默认 4）")
    parser.add_argument("--thumb-width", type=int, default=320, help="单格缩略图宽度（默认 320px）")
    parser.add_argument("--scene-threshold", type=float, default=0.32, help="ffmpeg 场景切点阈值（默认 0.32）")
    parser.add_argument("--no-audio", action="store_true", help="跳过导出 16kHz 音轨")
    args = parser.parse_args()

    video = Path(args.video).expanduser().resolve()
    if not video.is_file():
        sys.exit(f"❌ 原视频不存在: {video}")
    if args.fps <= 0:
        sys.exit("❌ --fps 必须为正数")

    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    meta = probe_video(video)
    cuts = detect_scene_cuts(video, args.scene_threshold)
    meta["scene_cuts_sec"] = cuts
    meta["scene_cuts_count"] = len(cuts)

    # 抽帧到临时目录后拼接触表
    with tempfile.TemporaryDirectory(prefix="anime_s1_frames_") as tmp:
        pattern = str(Path(tmp) / "frame_%05d.jpg")
        run([
            "ffmpeg", "-v", "error", "-y", "-i", str(video),
            "-vf", f"fps={args.fps}", "-q:v", "3", pattern,
        ])
        frames = sorted(Path(tmp).glob("frame_*.jpg"))
        sheets = build_contact_sheets(frames, args.fps, out_dir, args.cols, args.rows, args.thumb_width)

    audio_out = None
    if not args.no_audio and meta.get("has_audio"):
        wav_path = out_dir / "audio_16k.wav"
        run([
            "ffmpeg", "-v", "error", "-y", "-i", str(video),
            "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav_path),
        ])
        audio_out = str(wav_path)

    meta["extract_fps"] = args.fps
    meta["contact_sheets"] = sheets
    meta["audio_wav"] = audio_out
    meta_path = out_dir / "source_meta.json"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"✅ 原视频拆解准备完成: {video.name}")
    print(f"   时长: {meta['duration_sec']}s | 分辨率: {meta['width']}x{meta['height']} @ {meta['fps']}fps | 场景切点: {len(cuts)} 处")
    print(f"   接触表 ({len(sheets)} 张，请派独立 flash 子代理分批审读): {sheets}")
    if audio_out:
        print(f"   16kHz 音轨: {audio_out}")
    print(f"   元数据: {meta_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
