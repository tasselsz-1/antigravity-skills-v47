"""多引擎路由与自然语速多轮抽卡规划器（绝不依赖时间拉伸）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ..core.constants import (
    BANNED_PRODUCTION_ENGINES,
    LOCKED_TIME_STRETCH_RATIO,
    PREFIX_CONTINUATION_TAIL_MAX_SEC,
    PREFIX_CONTINUATION_TAIL_MIN_SEC,
    SHOT_GROUP_MAX_SINGLE_PASS_SEC,
    TARGET_SAMPLE_RATE,
)
from ..core.project_profile import DialogueLineSpec, ProjectProfile, normalize_engine_name
from .compute_guard import ComputeDecision, resolve_compute_backend

ENGINE_CATALOG: dict[str, dict[str, Any]] = {
    "voxcpm2": {
        "label": "VoxCPM 2 (openbmb/VoxCPM2)",
        "native_sr": 48000,
        "license": "Apache-2.0",
        "strengths": ["原创捏声线母本", "两跳音色蒸馏", "自然中文对话与9种方言", "原生48kHz无电音"],
        "supports_explicit_local_gpu": True,
        "default_colab_gpu": "L4",
    },
    "indextts25": {
        "label": "IndexTTS-2.5 (IndexTeam/IndexTTS-2.5)",
        "native_sr": 48000,
        "license": "Open-Source",
        "strengths": ["音色与情绪解耦", "强戏剧张力/心声OS", "精准时长分布控制"],
        "supports_explicit_local_gpu": False,
        "default_colab_gpu": "L4",
    },
    "fish_s2_pro": {
        "label": "Fish Audio S2 Pro (fishaudio/s2-pro)",
        "native_sr": 44100,
        "license": "Gated (HF_TOKEN)",
        "strengths": ["长旁白与口语呼吸感", "80+语种跨语种译制"],
        "supports_explicit_local_gpu": False,
        "default_colab_gpu": "H200",
    },
    "seed_vc": {
        "label": "Seed-VC",
        "native_sr": 44100,
        "license": "Open-Source",
        "strengths": ["1:1帧同步纯音频换音色（零改画面、保留原表演节奏）"],
        "supports_explicit_local_gpu": False,
        "default_colab_gpu": "L4",
    },
    "gpt_sovits": {
        "label": "GPT-SoVITS",
        "native_sr": 32000,
        "license": "MIT",
        "strengths": ["1-5分钟固定角色极高还原度少样本微调"],
        "supports_explicit_local_gpu": False,
        "default_colab_gpu": "H200",
    },
    "qwen3_tts": {
        "label": "Qwen3-TTS-1.7B",
        "native_sr": 24000,
        "license": "Apache-2.0",
        "strengths": ["中英混读/高吞吐多语种译制"],
        "supports_explicit_local_gpu": False,
        "default_colab_gpu": "L4",
    },
}


@dataclass
class SynthJobPlan:
    line_id: str
    role: str
    text: str
    engine: str
    master_wav: str
    target_duration_sec: float
    compute: ComputeDecision
    candidate_seeds: list[int]
    stretch_ratio: float = LOCKED_TIME_STRETCH_RATIO
    shot_group_id: str = ""
    member_line_ids: list[str] = field(default_factory=list)
    prefix_continuation_wav: str = ""
    prefix_continuation_from_job: str = ""
    prefix_tail_window_sec: tuple[float, float] = (
        PREFIX_CONTINUATION_TAIL_MIN_SEC,
        PREFIX_CONTINUATION_TAIL_MAX_SEC,
    )
    is_shot_group_merged: bool = False


def extract_prefix_continuation_tail(
    prev_audio: np.ndarray,
    sr: int = TARGET_SAMPLE_RATE,
    min_sec: float = PREFIX_CONTINUATION_TAIL_MIN_SEC,
    max_sec: float = PREFIX_CONTINUATION_TAIL_MAX_SEC,
    silence_thresh_dbfs: float = -48.0,
) -> np.ndarray:
    """截取上一段真实生成音频的末尾 2.0–3.0s 作为上下文续写前缀（Prefix Continuation）。"""
    y = np.asarray(prev_audio, dtype=np.float64).squeeze()
    if y.ndim > 1:
        y = np.mean(y, axis=1)
    n = len(y)
    if n == 0:
        return np.zeros(0, dtype=np.float64)

    # 剥离尾端极静段，确保截取到真实语尾共鸣与气息
    win = max(1, int(round(sr * 0.010)))
    thresh = 10.0 ** (silence_thresh_dbfs / 20.0)
    active_end = n
    for pos in range(n, 0, -win):
        start = max(0, pos - win)
        rms = float(np.sqrt(np.mean(y[start:pos] ** 2) + 1e-18))
        if rms >= thresh:
            active_end = min(n, pos + int(round(sr * 0.040)))
            break

    max_samples = int(round(max(min_sec, max_sec) * sr))
    min_samples = int(round(max(0.1, min_sec) * sr))
    target_len = min(active_end, max_samples)
    if target_len < min_samples:
        target_len = min(active_end, n)
    tail = y[max(0, active_end - target_len) : active_end].copy()

    # 10ms 余弦平滑首尾避免参考前缀存在直流跳变
    fade = min(int(round(sr * 0.010)), len(tail) // 2)
    if fade > 0:
        ramp = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fade, endpoint=False)))
        tail[:fade] *= ramp
        tail[-fade:] *= ramp[::-1]
    return tail


def _join_chinese_group_text(lines: list[DialogueLineSpec]) -> str:
    terminal = set("，。！？；：、,.!?;:—…")
    parts: list[str] = []
    for ln in lines:
        txt = str(ln.text or "").strip()
        if not txt:
            continue
        if parts and parts[-1][-1] not in terminal:
            parts.append("，" + txt)
        else:
            parts.append(txt)
    return "".join(parts)


def build_shot_group_synth_plan(
    profile: ProjectProfile,
    candidates_per_line: int = 4,
    base_seed: int = 202601,
    max_single_pass_sec: float = SHOT_GROUP_MAX_SINGLE_PASS_SEC,
    max_merge_gap_sec: float = 2.0,
) -> list[SynthJobPlan]:
    """解法 1：同镜同角色连句合并一次生成 + 超长段（>12s）上段末 2–3s Prefix Continuation 续写。"""
    synthable: list[DialogueLineSpec] = []
    for ln in profile.lines:
        if ln.keep_original:
            continue
        role_lock = profile.roles.get(ln.role)
        engine_raw = role_lock.engine if role_lock else "voxcpm2"
        norm_eng = normalize_engine_name(engine_raw)
        if norm_eng in BANNED_PRODUCTION_ENGINES:
            raise ValueError(f"台词 {ln.line_id} 使用了禁用引擎 {engine_raw}")
        if norm_eng in {"v19_locked", "chorus_bit_exact", "keep_original"}:
            continue
        synthable.append(ln)

    # 按时间排序并聚合同一连续镜头（shot_group_id 或 clip_path）内的相邻同角色连句
    ordered = sorted(synthable, key=lambda x: (x.start_sec, x.end_sec, x.line_id))
    raw_groups: list[tuple[str, list[DialogueLineSpec]]] = []
    for ln in ordered:
        explicit_gid = str(ln.shot_group_id or "").strip()
        clip_key = Path(ln.clip_path).stem if str(ln.clip_path or "").strip() else ""
        gkey = explicit_gid or (f"{clip_key}::{ln.role}" if clip_key else "")
        if raw_groups and gkey and raw_groups[-1][0] == gkey:
            prev_ln = raw_groups[-1][1][-1]
            gap = ln.start_sec - prev_ln.end_sec
            if explicit_gid or gap <= max_merge_gap_sec:
                raw_groups[-1][1].append(ln)
                continue
        raw_groups.append((gkey or f"single::{ln.line_id}", [ln]))

    plans: list[SynthJobPlan] = []
    job_idx = 0
    for gkey, members in raw_groups:
        role = members[0].role
        role_lock = profile.roles.get(role)
        engine_raw = role_lock.engine if role_lock else "voxcpm2"
        norm_eng = normalize_engine_name(engine_raw)
        gpu_tier = ENGINE_CATALOG.get(norm_eng, {}).get("default_colab_gpu", "L4")
        decision = resolve_compute_backend(
            engine=norm_eng,
            compute_backend=profile.compute_backend,
            explicit_local_gpu_approved=profile.explicit_local_gpu_approved,
            colab_gpu_tier=gpu_tier,
        )

        # 超长段（> max_single_pass_sec）拆为顺序续写子块，后块强制继承前块末尾 2–3s 真实音频前缀
        chunks: list[list[DialogueLineSpec]] = []
        cur: list[DialogueLineSpec] = []
        for ln in members:
            if not cur:
                cur = [ln]
                continue
            span = max(ln.end_sec, cur[-1].end_sec) - cur[0].start_sec
            if span <= max_single_pass_sec:
                cur.append(ln)
            else:
                chunks.append(cur)
                cur = [ln]
        if cur:
            chunks.append(cur)

        prev_job_id = ""
        for c_idx, chunk in enumerate(chunks):
            first_id = chunk[0].line_id
            last_id = chunk[-1].line_id
            job_id = first_id if len(chunk) == 1 else f"{first_id}__{last_id}"
            target_dur = max(0.1, chunk[-1].end_sec - chunk[0].start_sec)
            seeds = [base_seed + job_idx * 100 + k for k in range(max(1, candidates_per_line))]
            explicit_prefix = str(chunk[0].prefix_continuation_from or "").strip()
            prefix_wav = explicit_prefix if explicit_prefix.lower().endswith(".wav") else ""
            prefix_from_job = prev_job_id if c_idx > 0 else (
                "" if prefix_wav else explicit_prefix
            )
            plans.append(
                SynthJobPlan(
                    line_id=job_id,
                    role=role,
                    text=_join_chinese_group_text(chunk),
                    engine=norm_eng,
                    master_wav=role_lock.master_wav if role_lock else "",
                    target_duration_sec=round(target_dur, 3),
                    compute=decision,
                    candidate_seeds=seeds,
                    stretch_ratio=LOCKED_TIME_STRETCH_RATIO,
                    shot_group_id=gkey,
                    member_line_ids=[m.line_id for m in chunk],
                    prefix_continuation_wav=prefix_wav,
                    prefix_continuation_from_job=prefix_from_job,
                    is_shot_group_merged=(len(chunk) > 1),
                )
            )
            prev_job_id = job_id
            job_idx += 1
    return plans


def build_synth_plan(
    profile: ProjectProfile,
    candidates_per_line: int = 4,
    base_seed: int = 202601,
) -> list[SynthJobPlan]:
    """根据 ProjectProfile 生成严格遵循单角色音色锁与 ADR-0011 算力红线的合成抽卡计划。"""
    plans: list[SynthJobPlan] = []
    for idx, ln in enumerate(profile.lines):
        if ln.keep_original:
            continue
        role_lock = profile.roles.get(ln.role)
        engine_raw = role_lock.engine if role_lock else "voxcpm2"
        norm_eng = normalize_engine_name(engine_raw)
        if norm_eng in BANNED_PRODUCTION_ENGINES:
            raise ValueError(f"台词 {ln.line_id} 使用了禁用引擎 {engine_raw}")
        if norm_eng in {"v19_locked", "chorus_bit_exact", "keep_original"}:
            continue
        gpu_tier = ENGINE_CATALOG.get(norm_eng, {}).get("default_colab_gpu", "L4")
        decision = resolve_compute_backend(
            engine=norm_eng,
            compute_backend=profile.compute_backend,
            explicit_local_gpu_approved=profile.explicit_local_gpu_approved,
            colab_gpu_tier=gpu_tier,
        )
        seeds = [base_seed + idx * 100 + k for k in range(max(1, candidates_per_line))]
        plans.append(
            SynthJobPlan(
                line_id=ln.line_id,
                role=ln.role,
                text=ln.text,
                engine=norm_eng,
                master_wav=role_lock.master_wav if role_lock else "",
                target_duration_sec=round(ln.duration_sec, 3),
                compute=decision,
                candidate_seeds=seeds,
            )
        )
    return plans


def select_natural_pace_candidate(
    target_duration_sec: float,
    candidates: list[dict[str, Any]],
    min_ratio: float = 0.85,
    max_ratio: float = 1.15,
) -> dict[str, Any] | None:
    """从自然原速多候选抽卡中挑选最贴合视觉口型时长且零拉伸的胜出 take。"""
    if not candidates or target_duration_sec <= 0:
        return None
    scored: list[tuple[int, float, float, dict[str, Any]]] = []
    for c in candidates:
        dur = float(c.get("duration_sec") or 0.0)
        if dur <= 0:
            continue
        ratio = dur / target_duration_sec
        in_band = 0 if (min_ratio <= ratio <= max_ratio) else 1
        err = abs(dur - target_duration_sec)
        score = float(c.get("quality_score") or 0.0)
        scored.append((in_band, err, -score, c))
    if not scored:
        return None
    scored.sort(key=lambda x: (x[0], x[1], x[2]))
    return scored[0][3]
