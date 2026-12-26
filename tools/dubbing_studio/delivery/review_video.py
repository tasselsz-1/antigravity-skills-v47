"""干净无字幕原片拼接 + 对齐 ASS 字幕烧录 + MIX 音轨封装审片 MP4 命令构造器。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tools.core.subtitle_contract import (
    sanitize_ass_content,
    validate_ass_content,
)


def sanitize_ass_file(ass_path: Path | str, output_path: Path | str | None = None) -> dict[str, Any]:
    """原地或另存清洗 ASS 字幕文件（极致零标点，完整保留样式与 `{...}` 特效标签）。"""
    src = Path(ass_path)
    dst = Path(output_path) if output_path else src
    raw = src.read_text(encoding="utf-8-sig")
    cleaned = sanitize_ass_content(raw)
    res = validate_ass_content(cleaned)
    if not res["passed"]:
        raise ValueError(f"ASS 字幕零标点复检失败: {res['violations'][:3]}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(cleaned, encoding="utf-8")
    return {"ass_path": str(dst), "cue_count": res["cue_count"], "changed": cleaned != raw}


def build_clean_review_mp4_command(
    concat_list_txt: Path | str,
    mix_wav: Path | str,
    output_mp4: Path | str,
    ass_subtitle: Path | str | None = None,
    fps: int = 24,
    crf: int = 16,
    audio_bitrate: str = "256k",
) -> list[str]:
    """生成高画质干净原片 + 对齐字幕 + 48kHz AAC 审片 MP4 的 ffmpeg 命令列表。"""
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(Path(concat_list_txt)),
        "-i",
        str(Path(mix_wav)),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
    ]
    if ass_subtitle:
        ass_p = Path(ass_subtitle)
        if ass_p.is_file():
            qc = validate_ass_content(ass_p.read_text(encoding="utf-8-sig", errors="replace"))
            if not qc["passed"]:
                raise ValueError(
                    f"烧录 ASS 字幕违反极致零标点红线 ({ass_p.name}): {qc['violations'][:3]}"
                )
        # Windows 路径在 ffmpeg subtitles/ass filter 内转义冒号与反斜杠
        norm_ass = str(ass_p).replace("\\", "/").replace(":", "\\:")
        cmd += ["-vf", f"ass='{norm_ass}'"]
    cmd += [
        "-r",
        str(int(fps)),
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        str(int(crf)),
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-b:a",
        audio_bitrate,
        "-movflags",
        "+faststart",
        str(Path(output_mp4)),
    ]
    return cmd


def write_concat_file_list(clip_paths: list[Path | str], list_file: Path | str) -> dict[str, Any]:
    lines = []
    for cp in clip_paths:
        norm = str(Path(cp)).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{norm}'")
    out = Path(list_file)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"concat_list": str(out), "clip_count": len(lines)}
