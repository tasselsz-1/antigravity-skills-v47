"""Flow Omni 分段成片物理硬切拼接、抽帧接触表与封板清单工具（0 GPU / 纯本地确定性执行）。"""
from __future__ import annotations

import hashlib
import json
import math
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .constants import FORMAT_CARD_VERSION


def sha256_file(path: Path | str) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def probe_video_meta(video_path: Path | str) -> dict[str, Any]:
    fp = Path(video_path).resolve()
    if not fp.is_file():
        raise FileNotFoundError(f"视频文件不存在: {fp}")
    cmd = [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(fp),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    vstream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    astream = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    return {
        "path": str(fp),
        "size_bytes": fp.stat().st_size,
        "duration_sec": round(float(data.get("format", {}).get("duration", 0.0)), 3),
        "width": int(vstream.get("width") or 0),
        "height": int(vstream.get("height") or 0),
        "fps": vstream.get("r_frame_rate") or "",
        "audio_sample_rate": int(astream.get("sample_rate") or 0),
        "audio_channels": int(astream.get("channels") or 0),
    }


def concat_hard_cut_clips(
    clip_paths: list[Path | str],
    output_path: Path | str,
    *,
    fps: int = 24,
    audio_sample_rate: int = 48000,
) -> dict[str, Any]:
    """将多段 Flow Omni 切片物理硬切拼接为单一标准 MP4（统一 24fps + 48kHz stereo，绝不覆盖原切片）。"""
    clips = [Path(p).resolve() for p in clip_paths]
    if len(clips) < 2:
        raise ValueError("concat_hard_cut_clips 至少需要 2 段输入视频")
    for c in clips:
        if not c.is_file():
            raise FileNotFoundError(f"输入视频缺失: {c}")

    out_fp = Path(output_path).resolve()
    out_fp.parent.mkdir(parents=True, exist_ok=True)

    filter_parts: list[str] = []
    concat_inputs: list[str] = []
    cmd = ["ffmpeg", "-y"]
    for idx, c in enumerate(clips):
        cmd.extend(["-i", str(c)])
        filter_parts.append(
            f"[{idx}:v]fps={fps},setsar=1[v{idx}];"
            f"[{idx}:a]aresample={audio_sample_rate},aformat=channel_layouts=stereo[a{idx}]"
        )
        concat_inputs.append(f"[v{idx}][a{idx}]")

    fc = ";".join(filter_parts) + f";{''.join(concat_inputs)}concat=n={len(clips)}:v=1:a=1[vout][aout]"
    cmd.extend([
        "-filter_complex", fc,
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-crf", "16", "-preset", "medium", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "256k", "-ar", str(audio_sample_rate),
        "-movflags", "+faststart",
        str(out_fp),
    ])
    subprocess.run(cmd, capture_output=True, text=True, check=True)
    meta = probe_video_meta(out_fp)
    meta["sha256"] = sha256_file(out_fp)
    meta["source_clips"] = [str(c) for c in clips]
    return meta


def extract_qc_contact_sheet(
    video_path: Path | str,
    output_jpg: Path | str,
    *,
    timestamps: list[float] | None = None,
    cols: int = 3,
    tile_width: int = 480,
) -> Path:
    """提取抽帧接触表（供独立 flash 子代理做视觉质检，遵守 ADR-0006 主窗不看图原则）。"""
    fp = Path(video_path).resolve()
    out_fp = Path(output_jpg).resolve()
    out_fp.parent.mkdir(parents=True, exist_ok=True)
    meta = probe_video_meta(fp)
    dur = max(0.5, float(meta["duration_sec"]))

    if not timestamps:
        n_frames = 6 if dur >= 8.0 else 4
        step = dur / (n_frames + 0.5)
        timestamps = [round(min(dur - 0.1, (i + 0.35) * step), 2) for i in range(n_frames)]

    rows = max(1, int(math.ceil(len(timestamps) / max(1, cols))))
    with tempfile.TemporaryDirectory(prefix="flow_qc_") as tmp:
        tmp_dir = Path(tmp)
        frame_files: list[Path] = []
        for idx, ts in enumerate(timestamps):
            f_out = tmp_dir / f"f_{idx:02d}.jpg"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", f"{max(0.0, ts):.3f}", "-i", str(fp),
                    "-frames:v", "1", "-vf", f"scale={tile_width}:-2", "-q:v", "3",
                    str(f_out),
                ],
                capture_output=True, text=True, check=True,
            )
            frame_files.append(f_out)

        from PIL import Image, ImageDraw

        imgs = [Image.open(p).convert("RGB") for p in frame_files]
        w, h = imgs[0].size
        sheet = Image.new("RGB", (w * cols, h * rows), (20, 20, 20))
        draw = ImageDraw.Draw(sheet)
        for i, im in enumerate(imgs):
            r, c = divmod(i, cols)
            x, y = c * w, r * h
            sheet.paste(im, (x, y))
            draw.rectangle([x + 6, y + 6, x + 108, y + 28], fill=(0, 0, 0))
            draw.text((x + 12, y + 11), f"t={timestamps[i]:.2f}s", fill=(255, 255, 100))
        sheet.save(out_fp, quality=92)
    return out_fp


def write_sealed_manifest(
    output_path: Path | str,
    *,
    episode: str,
    segment: str,
    deliverable_path: Path | str,
    parts: list[dict[str, Any]],
    flow_profile: str,
    flow_project_id: str,
    seal_mode: str = "720p_baseline",
    notes: str = "",
) -> dict[str, Any]:
    """落盘带 SHA-256 指纹的封板清单 JSON（零覆写原素材）。"""
    deliv_fp = Path(deliverable_path).resolve()
    if not deliv_fp.is_file():
        raise FileNotFoundError(f"封板成片不存在: {deliv_fp}")
    tz = timezone(timedelta(hours=8))
    manifest = {
        "status": "SEALED",
        "seal_mode": seal_mode,
        "sealed_at": datetime.now(tz).isoformat(timespec="seconds"),
        "episode": episode,
        "segment": segment,
        "engine": "google-flow:omni-1.2-flash",
        "flow_profile": flow_profile,
        "flow_project_id": flow_project_id,
        "format_card_version": FORMAT_CARD_VERSION,
        "deliverable": {
            "path": str(deliv_fp),
            "size_bytes": deliv_fp.stat().st_size,
            "sha256": sha256_file(deliv_fp),
        },
        "parts": parts,
        "notes": notes,
    }
    out_fp = Path(output_path).resolve()
    out_fp.parent.mkdir(parents=True, exist_ok=True)
    out_fp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest
