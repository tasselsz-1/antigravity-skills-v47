"""视频复刻主链 P1–P4 解耦适配器（消费 cuts.csv / 台词生成表.csv / 原始生成视频）。"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

from ..core.constants import DEFAULT_COMPUTE_BACKEND, DEFAULT_FPS, FLOW_NATIVE_AV_LAG_SEC
from ..core.project_profile import DialogueLineSpec, ProjectProfile, RoleVoiceLock


def _f(val: Any, default: float = 0.0) -> float:
    try:
        return float(str(val).strip())
    except Exception:
        return default


def load_remake_v4_profile(
    project_root: Path | str,
    episode: str,
    output_dir: Path | str = "",
    compute_backend: str = DEFAULT_COMPUTE_BACKEND,
    explicit_local_gpu_approved: bool = False,
) -> ProjectProfile:
    """从视频复刻项目目录只读构建标准 ProjectProfile（彻底解耦 P2/P3 主链）。"""
    root = Path(project_root).resolve()
    cuts_csv = root / "中间文件" / "原片分析" / episode / "cuts.csv"
    dlg_csv = root / "分集" / episode / f"{episode}_台词生成表.csv"
    raw_clips = root / "中间文件" / "在制工作区" / episode / "原始生成视频"
    voice_dir = root / "分集" / episode / "声线"

    seg_timing: dict[str, tuple[float, float]] = {}
    if cuts_csv.is_file():
        with cuts_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                sid = str(row.get("segment_id") or row.get("segment") or "").strip()
                if sid:
                    seg_timing[sid] = (
                        _f(row.get("start_s") or row.get("start_sec")),
                        _f(row.get("end_s") or row.get("end_sec")),
                    )

    lines: list[DialogueLineSpec] = []
    roles: dict[str, RoleVoiceLock] = {}
    if dlg_csv.is_file():
        with dlg_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for idx, row in enumerate(csv.DictReader(f), 1):
                seg = str(row.get("segment") or row.get("segment_id") or row.get("片段") or "").strip()
                shot = str(row.get("shot") or row.get("镜头") or f"S{idx:02d}").strip()
                lid = str(row.get("line_id") or f"{seg}_{shot}" if seg else f"L{idx:02d}").strip()
                role = str(row.get("speaker") or row.get("role") or row.get("角色") or "旁白").strip()
                text = str(row.get("text") or row.get("台词") or row.get("台词内容") or "").strip()
                if not text:
                    continue
                t0, t1 = seg_timing.get(seg, (0.0, 0.0))
                s_sec = _f(row.get("start_sec") or row.get("start_s"), t0)
                e_sec = _f(row.get("end_sec") or row.get("end_s"), max(t1, s_sec + 1.0))
                voice_type = str(row.get("voice_type") or row.get("音色类型") or row.get("type") or "").strip()
                is_os = any(k in voice_type for k in ("心声", "OS", "旁白", "画外"))
                clip_p = str(raw_clips / f"{seg}.mp4") if seg and (raw_clips / f"{seg}.mp4").is_file() else ""
                lines.append(
                    DialogueLineSpec(
                        line_id=lid,
                        role=role,
                        text=text,
                        start_sec=s_sec,
                        end_sec=max(s_sec, e_sec),
                        clip_path=clip_p,
                        mouth_visible=not is_os,
                        meta={"voice_type": voice_type or "对话", "segment": seg},
                    )
                )
                if role not in roles:
                    default_eng = "indextts25" if is_os else "voxcpm2"
                    roles[role] = RoleVoiceLock(role=role, engine=default_eng, master_wav="")

    out_p = Path(output_dir) if output_dir else (root / "分集" / episode / "dubbing_studio_delivery")
    return ProjectProfile(
        project_id=root.name,
        episode_id=episode,
        source_mode="remake_v4",
        fps=DEFAULT_FPS,
        av_lag_sec=FLOW_NATIVE_AV_LAG_SEC,
        compute_backend=compute_backend,
        explicit_local_gpu_approved=explicit_local_gpu_approved,
        read_only_sources=[str(root / "中间文件" / "原片分析" / episode)],
        voice_cast_dir=str(voice_dir) if voice_dir.is_dir() else "",
        clean_clips_dir=str(raw_clips) if raw_clips.is_dir() else "",
        output_dir=str(out_p),
        roles=roles,
        lines=lines,
        meta={"remake_project_root": str(root)},
    )
