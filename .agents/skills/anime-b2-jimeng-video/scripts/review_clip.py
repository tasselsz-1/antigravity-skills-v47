# -*- coding: utf-8 -*-
"""成片抽帧质检预处理：每 0.5 秒抽一帧拼成接触表并检测镜头切换点，供独立 flash 视觉子代理审片。

用法：
  python review_clip.py SERIES ep01            检查 ep01/clips/ 里所有 mp4
  python review_clip.py SERIES ep01 某条.mp4    只检查一条
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8")


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def probe(path: str):
    r = run([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,width,height,r_frame_rate",
        "-of", "json", path,
    ])
    info = json.loads(r.stdout or "{}")
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
    a = any(s.get("codec_type") == "audio" for s in info.get("streams", []))
    fps_raw = v.get("r_frame_rate", "0/1")
    try:
        num, den = fps_raw.split("/")
        fps = round(float(num) / float(den), 2) if float(den) else 0.0
    except Exception:
        fps = 0.0
    return float(info.get("format", {}).get("duration", 0)), v.get("width"), v.get("height"), fps, a


def cuts(path: str) -> list[float]:
    r = run([
        "ffmpeg", "-hide_banner", "-i", path,
        "-vf", "select='gt(scene,0.3)',metadata=print",
        "-an", "-f", "null", "-",
    ])
    return [float(x) for x in re.findall(r"pts_time:([\d.]+)", r.stderr)]


def main() -> int:
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    series, ep = sys.argv[1], sys.argv[2]
    ep_dir = os.path.join(series, ep)
    files = [sys.argv[3]] if len(sys.argv) > 3 else sorted(glob.glob(os.path.join(ep_dir, "clips", "*.mp4")))
    if not files:
        sys.exit(f"{ep_dir}/clips/ 里没有 mp4，请先将生成视频放入该目录")
    shots = None
    epj = os.path.join(ep_dir, "episode.json")
    if os.path.exists(epj):
        with open(epj, encoding="utf-8") as f:
            e = json.load(f)
        shots = [len(p["shots"]) for p in e.get("parts", [])]
    out = os.path.join(ep_dir, "review")
    os.makedirs(out, exist_ok=True)
    for f in files:
        d, w, h, fps, a = probe(f)
        name = os.path.splitext(os.path.basename(f))[0]
        rows = max(1, int(d * 2) // 8 + 1)
        img = os.path.join(out, f"{name}_帧.jpg")
        run([
            "ffmpeg", "-v", "error", "-y", "-i", f,
            "-vf", f"fps=2,scale=240:-1,tile=8x{rows}",
            "-frames:v", "1", img,
        ])
        c = cuts(f)
        print(f"{os.path.basename(f)}：{d:.1f} 秒，{w}×{h} @ {fps}fps，{'有声音' if a else '没有声音'}")
        print(f"  镜头切换点：{', '.join('%.1f' % x for x in c) or '没有'}（约 {len(c) + 1} 个镜头）")
        if shots:
            print(f"  故事板每段格数：{shots}；切换点数明显少于格数时需警惕漏拍或并镜")
        print(f"  抽帧图：{img}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
