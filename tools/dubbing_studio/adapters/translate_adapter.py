"""外语视频译制适配器（对接 colab-video-translate 的 *.dub_segments.json 与 Demucs 伴奏轨）。

当 colab-video-translate 完成第一段（分离 + 转写 + 翻译校对）后，本适配器将其译文时间轴与
accompaniment.wav 转换为 voice-dubbing-studio 标准 ProjectProfile，以绝对 1.0x 零拉伸影视级工艺
替代粗糙变速（<=1.35x）译制。
"""

from __future__ import annotations

import json
from pathlib import Path

from ..core.constants import DEFAULT_COMPUTE_BACKEND, DEFAULT_FPS
from ..core.project_profile import DialogueLineSpec, ProjectProfile, RoleVoiceLock


def load_translate_profile(
    dub_segments_json: Path | str,
    project_id: str = "",
    episode_id: str = "ep01",
    accompaniment_wav: Path | str = "",
    source_video_mp4: Path | str = "",
    output_dir: Path | str = "",
    default_engine: str = "fish_s2_pro",
    av_lag_sec: float = 0.0,
    compute_backend: str = DEFAULT_COMPUTE_BACKEND,
    explicit_local_gpu_approved: bool = False,
) -> ProjectProfile:
    """从 colab-video-translate 产出的 *.dub_segments.json 构建零拉伸译制 ProjectProfile。"""
    seg_p = Path(dub_segments_json).resolve()
    if not seg_p.is_file():
        raise FileNotFoundError(f"译制分段文件不存在: {seg_p}")

    raw = json.loads(seg_p.read_text(encoding="utf-8"))
    segs = raw if isinstance(raw, list) else (raw.get("segments") or raw.get("items") or [])

    lines: list[DialogueLineSpec] = []
    roles: dict[str, RoleVoiceLock] = {}
    for idx, seg in enumerate(segs, 1):
        if not isinstance(seg, dict):
            continue
        lid = str(seg.get("id") or f"T{idx:03d}")
        role = str(seg.get("speaker") or seg.get("role") or "SPEAKER_01").strip()
        text = str(seg.get("text") or seg.get("translated_text") or "").strip()
        if not text:
            continue
        start_s = float(seg.get("start") or seg.get("start_sec") or 0.0)
        end_s = float(seg.get("end") or seg.get("end_sec") or (start_s + 1.0))
        lines.append(
            DialogueLineSpec(
                line_id=lid,
                role=role,
                text=text,
                source_text=str(seg.get("source_text") or seg.get("orig_text") or ""),
                start_sec=start_s,
                end_sec=max(start_s, end_s),
                clip_path=str(source_video_mp4),
            )
        )
        if role not in roles:
            roles[role] = RoleVoiceLock(role=role, engine=default_engine, master_wav="")

    stem = seg_p.stem.replace(".dub_segments", "")
    if not accompaniment_wav:
        cand = seg_p.parent / f"{stem}.accompaniment.wav"
        if cand.is_file():
            accompaniment_wav = str(cand)

    out_p = Path(output_dir) if output_dir else (seg_p.parent / f"{stem}_studio_dub")
    return ProjectProfile(
        project_id=project_id or stem,
        episode_id=episode_id,
        source_mode="translate",
        fps=DEFAULT_FPS,
        av_lag_sec=av_lag_sec,
        compute_backend=compute_backend,
        explicit_local_gpu_approved=explicit_local_gpu_approved,
        read_only_sources=[str(seg_p.parent)],
        base_fx_wav=str(accompaniment_wav),
        output_dir=str(out_p),
        roles=roles,
        lines=lines,
        meta={
            "source_dub_segments": str(seg_p),
            "source_video_mp4": str(source_video_mp4),
            "target_lang": str(raw.get("tgt_lang") or "") if isinstance(raw, dict) else "",
        },
    )
