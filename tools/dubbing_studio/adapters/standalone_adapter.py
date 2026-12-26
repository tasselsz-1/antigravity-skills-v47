"""独立模式 / 单集返修适配器（如《示例历史剧》EP01 返修、EP02 复现、外部视频重配音）。"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from ..core.constants import DEFAULT_COMPUTE_BACKEND, DEFAULT_FPS, FLOW_NATIVE_AV_LAG_SEC
from ..core.project_profile import DialogueLineSpec, ProjectProfile, RoleVoiceLock


def _pick(row: dict[str, Any], *keys: str, default: Any = "") -> Any:
    for k in keys:
        if k in row and row[k] not in (None, ""):
            return row[k]
    return default


def _parse_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(str(val).strip())
    except Exception:
        return default


def load_standalone_profile(
    project_id: str,
    episode_id: str,
    lines_source: Path | str,
    output_dir: Path | str,
    voice_cast_dir: Path | str = "",
    clean_clips_dir: Path | str = "",
    base_fx_wav: Path | str = "",
    base_mx_wav: Path | str = "",
    base_dx_wav: Path | str = "",
    read_only_sources: list[str] | None = None,
    fps: int = DEFAULT_FPS,
    av_lag_sec: float = FLOW_NATIVE_AV_LAG_SEC,
    compute_backend: str = DEFAULT_COMPUTE_BACKEND,
    explicit_local_gpu_approved: bool = False,
) -> ProjectProfile:
    """从独立 CSV/JSON 台词表或既有交付清单只读构建标准 ProjectProfile。"""
    src = Path(lines_source)
    if not src.is_file():
        raise FileNotFoundError(f"独立模式台词源文件不存在: {src}")

    lines: list[DialogueLineSpec] = []
    roles: dict[str, RoleVoiceLock] = {}

    if src.suffix.lower() == ".csv":
        with src.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for idx, row in enumerate(reader, 1):
                lid = str(_pick(row, "line_id", "句ID", "id", "编号", default=f"L{idx:02d}")).strip()
                role = str(_pick(row, "role", "speaker", "角色", "说话人", default="UNKNOWN")).strip()
                text = str(_pick(row, "text", "台词", "台词文本", "dialogue", default="")).strip()
                start_s = _parse_float(_pick(row, "start_sec", "start_s", "开始秒", "onset_sec", default=0.0))
                end_s = _parse_float(_pick(row, "end_sec", "end_s", "结束秒", "offset_sec", default=start_s + 1.0))
                if end_s < start_s:
                    end_s = start_s
                lines.append(
                    DialogueLineSpec(
                        line_id=lid,
                        role=role,
                        text=text,
                        start_sec=start_s,
                        end_sec=end_s,
                        clip_path=str(_pick(row, "clip_path", "segment", "视频段落", default="")).strip(),
                        emotion=str(_pick(row, "emotion", "情绪", "演法", default="normal")).strip() or "normal",
                    )
                )
                if role and role not in roles:
                    roles[role] = RoleVoiceLock(role=role, engine="voxcpm2", master_wav="")
    else:
        raw = json.loads(src.read_text(encoding="utf-8"))
        # 兼容列表、通用 {"lines": [...]} 与 EP02 lipsync_alignment_report / delivery_manifest 格式
        if isinstance(raw, list):
            items = raw
        else:
            items = raw.get("lines") or raw.get("records") or raw.get("items") or []
            if isinstance(items, dict):
                items = [{"line_id": k, **(v if isinstance(v, dict) else {})} for k, v in items.items()]

        for idx, it in enumerate(items, 1):
            if not isinstance(it, dict):
                continue
            lid = str(_pick(it, "line_id", "id", "uid", default=f"L{idx:02d}")).strip()
            role = str(_pick(it, "role", "speaker", "character", default="UNKNOWN")).strip()
            text = str(_pick(it, "text", "dialogue", default="")).strip()
            s_val = _parse_float(
                _pick(it, "lipsync_onset_sec", "visual_start_sec", "start_sec", "slot_start_sec", "onset_sec", default=0.0)
            )
            e_val = _parse_float(
                _pick(it, "lipsync_offset_sec", "visual_end_sec", "end_sec", "slot_end_sec", "offset_sec", default=s_val + 1.0)
            )
            if e_val < s_val:
                e_val = s_val
            eng = str(_pick(it, "engine", "winner_engine", "arm", default="voxcpm2")).strip() or "voxcpm2"
            master = str(_pick(it, "master_wav", "voice_master", "ref_wav", default="")).strip()
            lines.append(
                DialogueLineSpec(
                    line_id=lid,
                    role=role,
                    text=text,
                    start_sec=s_val,
                    end_sec=e_val,
                    clip_path=str(_pick(it, "clip_path", "segment", default="")).strip(),
                    mouth_visible=bool(it.get("mouth_visible", True)),
                    keep_original=bool(it.get("keep_original", False)),
                )
            )
            if role and role not in roles:
                roles[role] = RoleVoiceLock(role=role, engine=eng, master_wav=master)

    ro_list = list(read_only_sources or [])
    ro_list.append(str(src.parent.resolve()))
    if voice_cast_dir:
        ro_list.append(str(Path(voice_cast_dir).resolve()))

    return ProjectProfile(
        project_id=project_id,
        episode_id=episode_id,
        source_mode="standalone",
        fps=fps,
        av_lag_sec=av_lag_sec,
        compute_backend=compute_backend,
        explicit_local_gpu_approved=explicit_local_gpu_approved,
        read_only_sources=sorted(set(ro_list)),
        voice_cast_dir=str(voice_cast_dir),
        clean_clips_dir=str(clean_clips_dir),
        base_fx_wav=str(base_fx_wav),
        base_mx_wav=str(base_mx_wav),
        base_dx_wav=str(base_dx_wav),
        output_dir=str(output_dir),
        roles=roles,
        lines=lines,
    )
