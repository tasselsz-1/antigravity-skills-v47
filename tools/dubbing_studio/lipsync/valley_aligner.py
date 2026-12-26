"""绝对 1.0x 谷底切分（valley-cut）多子句静音重锚器。

核心思想：绝不对语音本身做任何变速/时间拉伸；对于包含多个自然停顿子句的长台词，
在候选配音的能量谷底（停顿处）零爆音切分，再分别按严格 1.0x 原速重锚至对应的视觉口型岛起点，
子句之间自动填补平滑 -56 dBFS 底噪床与 15ms 余弦淡入淡出。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ..core.constants import (
    BILABIAL_CUTBACK_LEAD_FRAMES,
    CUTAWAY_AVOID_REPEAT_WINDOW_SEC,
    CUTAWAY_TRIGGER_SILENCE_SEC,
    DEFAULT_FADE_MS,
    DEFAULT_FPS,
    DEFAULT_NATURAL_BREATH_PAUSE_SEC,
    DEFAULT_ROOM_TONE_FLOOR_DBFS,
    LOCKED_TIME_STRETCH_RATIO,
    MAX_NATURAL_INTER_CLAUSE_SILENCE_SEC,
    MIN_POST_TAIL_GUARD_MS,
    MIN_PRE_ONSET_GUARD_MS,
    TARGET_SAMPLE_RATE,
)
from ..core.dsp_clean import apply_cosine_fades, synthesize_room_tone
from ..core.zero_stretch_fitter import assert_zero_stretch


# 高频中文双唇音（声母 b/p/m）常用字集合，用于解法 4 L-Cut 闭唇音锚点回切提示
_CHINESE_BILABIAL_CHARS: frozenset[str] = frozenset(
    "把爸八吧百白败拜班般半办帮邦包保宝报抱爆卑杯北备背倍被本奔笨逼鼻比笔必闭毕避壁边编便变遍辨标表别宾兵冰并病拨波播博伯脖补捕布步部"
    "怕拍排牌派攀盘判叛旁胖抛跑炮赔陪配佩喷盆朋彭捧碰批皮疲脾匹屁偏片骗飘票拼贫品平评凭瓶破迫魄扑铺葡普谱"
    "妈麻马骂吗嘛埋买迈麦卖满慢忙盲猫毛矛茅茂冒帽么没眉梅煤每美妹门闷们萌猛梦迷弥米密秘眠绵棉免面苗描妙灭民敏明鸣命摸模磨魔抹末莫墨默谋某母木目幕墓牧"
)


@dataclass
class CutawaySuggestion:
    """解法 4：>0.75s 长停顿触发的 L-Cut / 反打听众镜头与 b/p/m 闭唇音回切建议。"""

    gap_index: int
    gap_start_sec: float
    gap_end_sec: float
    visual_gap_sec: float
    audio_gap_sec: float
    cutback_sec: float
    cutback_frame: int
    bilabial_anchor_char: str = ""
    avoid_repeat_window_sec: float = CUTAWAY_AVOID_REPEAT_WINDOW_SEC
    reason: str = "LONG_PAUSE_LCUT_CUTAWAY"

    def to_dict(self) -> dict[str, Any]:
        return {
            "gap_index": self.gap_index,
            "gap_start_sec": self.gap_start_sec,
            "gap_end_sec": self.gap_end_sec,
            "visual_gap_sec": self.visual_gap_sec,
            "audio_gap_sec": self.audio_gap_sec,
            "cutback_sec": self.cutback_sec,
            "cutback_frame": self.cutback_frame,
            "bilabial_anchor_char": self.bilabial_anchor_char,
            "avoid_repeat_window_sec": self.avoid_repeat_window_sec,
            "reason": self.reason,
        }


@dataclass
class ValleyAlignResult:
    audio: np.ndarray
    onset_sec: float
    offset_sec: float
    clause_count: int
    d_on_ms: float
    d_off_ms: float
    stretch_ratio: float = LOCKED_TIME_STRETCH_RATIO
    cutaway_windows: list[CutawaySuggestion] = field(default_factory=list)
    max_inter_clause_gap_sec: float = 0.0


def trim_speech_bounds(
    audio: np.ndarray,
    sr: int = TARGET_SAMPLE_RATE,
    thresh_dbfs: float = -42.0,
    pre_guard_ms: float = MIN_PRE_ONSET_GUARD_MS,
    post_guard_ms: float = MIN_POST_TAIL_GUARD_MS,
) -> tuple[int, int]:
    """定位人声有效起止采样点并保留字头气口与字尾余韵保护。"""
    y = np.asarray(audio, dtype=np.float64)
    n = len(y)
    if n == 0:
        return 0, 0
    win = max(1, int(round(sr * 0.010)))
    thresh = 10.0 ** (thresh_dbfs / 20.0)
    active_starts: list[int] = []
    for pos in range(0, n, win):
        end = min(n, pos + win)
        rms = float(np.sqrt(np.mean(y[pos:end] ** 2) + 1e-18))
        if rms >= thresh:
            active_starts.append(pos)
    if not active_starts:
        return 0, n
    pre_s = int(round(sr * pre_guard_ms / 1000.0))
    post_s = int(round(sr * post_guard_ms / 1000.0))
    a = max(0, active_starts[0] - pre_s)
    b = min(n, active_starts[-1] + win + post_s)
    return a, b


def split_audio_at_valleys(
    audio: np.ndarray,
    num_clauses: int,
    sr: int = TARGET_SAMPLE_RATE,
    min_pause_ms: float = 90.0,
    valley_dbfs: float = -38.0,
) -> list[np.ndarray]:
    """按能量谷底将一条音频无损切分为 num_clauses 个自然子句（绝不变速）。"""
    y = np.asarray(audio, dtype=np.float64)
    if num_clauses <= 1 or len(y) < int(sr * 0.25):
        return [y]

    win = max(1, int(round(sr * 0.015)))
    hop = max(1, int(round(sr * 0.005)))
    rms_list: list[float] = []
    centers: list[int] = []
    for pos in range(0, max(1, len(y) - win + 1), hop):
        seg = y[pos : pos + win]
        rms_list.append(float(np.sqrt(np.mean(seg ** 2) + 1e-18)))
        centers.append(pos + win // 2)

    rms = np.asarray(rms_list, dtype=np.float64)
    thresh = 10.0 ** (valley_dbfs / 20.0)
    silent = rms < thresh

    # 收集连续静音段作为候选谷底（记录中点采样位置与持续时长）
    valleys: list[tuple[int, int]] = []
    in_s = False
    s_i = 0
    for i, flag in enumerate(silent):
        if flag and not in_s:
            in_s = True
            s_i = i
        elif not flag and in_s:
            in_s = False
            if s_i > 2 and i < len(silent) - 2:
                dur_ms = (i - s_i) * 5.0
                if dur_ms >= min_pause_ms:
                    mid_i = (s_i + i) // 2
                    valleys.append((centers[mid_i], int(dur_ms)))

    if len(valleys) < num_clauses - 1:
        # 静音谷底少于预期子句数：不强行硬切字中间，直接整句保持自然完整
        return [y]

    # 选取最深的/最长的 num_clauses - 1 个停顿谷底并按时间排序
    chosen = sorted(valleys, key=lambda x: -x[1])[: num_clauses - 1]
    cut_points = sorted(c[0] for c in chosen)

    chunks: list[np.ndarray] = []
    prev = 0
    for cp in cut_points:
        chunks.append(y[prev:cp])
        prev = cp
    chunks.append(y[prev:])
    return [c for c in chunks if len(c) > 0]


def detect_bilabial_anchor(text: str) -> tuple[str, int]:
    """检测子句中首个双唇音（b/p/m 或常见中文双唇声母字）作为解法 4 回切正脸的口型锚点。"""
    cleaned = [ch for ch in str(text or "").strip() if not ch.isspace() and ch not in "，。！？；：、,.!?;:—…\"'“”‘’()（）"]
    for idx, ch in enumerate(cleaned):
        if ch in _CHINESE_BILABIAL_CHARS or ch.lower() in {"b", "p", "m"}:
            return ch, idx
    return "", -1


def select_non_repeating_cutaway_clip(
    target_time_sec: float,
    scene_id: str,
    candidate_clips: list[dict[str, Any]],
    avoid_repeat_window_sec: float = CUTAWAY_AVOID_REPEAT_WINDOW_SEC,
) -> dict[str, Any] | None:
    """解法 4 原则 A：优先选取同场景、且未在紧邻前后 10 秒内出现过的听众/反应反打镜头。"""
    same_scene = [
        c for c in candidate_clips
        if str(c.get("scene_id") or "") == str(scene_id)
        and abs(float(c.get("timeline_sec", -1e9)) - float(target_time_sec)) > avoid_repeat_window_sec
    ]
    if not same_scene:
        return None
    # 优先选有未用尾帧(unused_tail_frames > 0)且距离适中的反应镜头
    same_scene.sort(
        key=lambda c: (
            0 if int(c.get("unused_tail_frames", 0)) > 0 else 1,
            0 if bool(c.get("is_reaction_shot", False)) else 1,
            abs(float(c.get("timeline_sec", 0.0)) - float(target_time_sec)),
        )
    )
    return same_scene[0]


def align_line_to_visual_targets(
    candidate_audio: np.ndarray,
    visual_clause_windows: list[tuple[float, float]],
    sr: int = TARGET_SAMPLE_RATE,
    fade_ms: float = DEFAULT_FADE_MS,
    room_tone_dbfs: float = DEFAULT_ROOM_TONE_FLOOR_DBFS,
    seed: int = 101,
    max_silence_gap_sec: float = CUTAWAY_TRIGGER_SILENCE_SEC,
    natural_pause_sec: float = DEFAULT_NATURAL_BREATH_PAUSE_SEC,
    clause_texts: list[str] | None = None,
    fps: int = DEFAULT_FPS,
    allow_long_dead_silence: bool = False,
) -> ValleyAlignResult:
    """将单句候选配音以绝对 1.0x 原速对齐到视觉口型窗口列表 [(v_start, v_end), ...]。

    解法 4 硬约束：默认禁止插入 > 0.75s 的句间死静音断层；遇超长原画气口时保持自然呼吸停顿
    （0.45–0.65s），并输出 cutaway_windows（L-Cut 反打听众窗口 + b/p/m 闭唇音回切参考帧）。
    """
    assert_zero_stretch(1.0)
    if not visual_clause_windows:
        raise ValueError("visual_clause_windows 不能为空")

    a, b = trim_speech_bounds(candidate_audio, sr=sr)
    trimmed = candidate_audio[a:b]
    target_onset = float(visual_clause_windows[0][0])
    target_offset = float(visual_clause_windows[-1][1])

    chunks = split_audio_at_valleys(trimmed, num_clauses=len(visual_clause_windows), sr=sr)
    if len(chunks) != len(visual_clause_windows):
        # 退化为整句精确起点对齐（同样严格 1.0x）
        clean_single = apply_cosine_fades(trimmed, sr=sr, fade_in_ms=fade_ms, fade_out_ms=fade_ms)
        actual_offset = target_onset + len(clean_single) / float(sr)
        return ValleyAlignResult(
            audio=clean_single,
            onset_sec=round(target_onset, 4),
            offset_sec=round(actual_offset, 4),
            clause_count=1,
            d_on_ms=0.0,
            d_off_ms=round((actual_offset - target_offset) * 1000.0, 2),
        )

    # 逐子句计算相对 target_onset 的精准起始采样点（严防后一句覆盖前一句与 >0.75s 拔麦死静音）
    placements: list[tuple[int, np.ndarray]] = []
    cutaways: list[CutawaySuggestion] = []
    cursor_end = 0
    max_gap_sec = 0.0
    capped_breath_sec = min(MAX_NATURAL_INTER_CLAUSE_SILENCE_SEC, max(0.45, float(natural_pause_sec)))

    for idx, ((v_start, _), chunk) in enumerate(zip(visual_clause_windows, chunks)):
        ca, cb = trim_speech_bounds(chunk, sr=sr, pre_guard_ms=25.0, post_guard_ms=45.0)
        seg = apply_cosine_fades(chunk[ca:cb], sr=sr, fade_in_ms=fade_ms, fade_out_ms=fade_ms)
        desired_rel = max(0, int(round((v_start - target_onset) * sr)))
        if idx == 0:
            rel_start = max(cursor_end, desired_rel)
        else:
            raw_gap_sec = max(0.0, (desired_rel - cursor_end) / float(sr))
            if (not allow_long_dead_silence) and raw_gap_sec > max_silence_gap_sec:
                # 触发解法 4：拒绝填死静音，保持自然连贯呼吸气口，并生成 L-Cut 反打 + b/p/m 闭唇音回切建议
                rel_start = cursor_end + int(round(capped_breath_sec * sr))
                actual_gap_sec = (rel_start - cursor_end) / float(sr)
                gap_start_abs = target_onset + cursor_end / float(sr)
                next_audio_start_abs = target_onset + rel_start / float(sr)
                next_dur_sec = len(seg) / float(sr)
                c_text = clause_texts[idx] if (clause_texts and idx < len(clause_texts)) else ""
                b_char, b_idx = detect_bilabial_anchor(c_text)
                clean_chars = [ch for ch in c_text if not ch.isspace() and ch not in "，。！？；：、,.!?;:—…"]
                if b_char and clean_chars:
                    anchor_offset = (b_idx / float(len(clean_chars))) * next_dur_sec
                else:
                    anchor_offset = 0.0
                lead_sec = BILABIAL_CUTBACK_LEAD_FRAMES / float(max(1, fps))
                cutback_abs = max(gap_start_abs + 0.25, next_audio_start_abs + anchor_offset - lead_sec)
                cutaways.append(
                    CutawaySuggestion(
                        gap_index=idx - 1,
                        gap_start_sec=round(gap_start_abs, 4),
                        gap_end_sec=round(float(v_start), 4),
                        visual_gap_sec=round(raw_gap_sec, 4),
                        audio_gap_sec=round(actual_gap_sec, 4),
                        cutback_sec=round(cutback_abs, 4),
                        cutback_frame=int(round(cutback_abs * fps)),
                        bilabial_anchor_char=b_char,
                    )
                )
            else:
                rel_start = max(cursor_end, desired_rel)
                actual_gap_sec = max(0.0, (rel_start - cursor_end) / float(sr))
            max_gap_sec = max(max_gap_sec, actual_gap_sec)

        placements.append((rel_start, seg))
        cursor_end = rel_start + len(seg)

    total_len = max(1, cursor_end)
    out = synthesize_room_tone(total_len, sr=sr, floor_dbfs=room_tone_dbfs, seed=seed)
    for rel_start, seg in placements:
        out[rel_start : rel_start + len(seg)] += seg

    actual_offset = target_onset + total_len / float(sr)
    return ValleyAlignResult(
        audio=out,
        onset_sec=round(target_onset, 4),
        offset_sec=round(actual_offset, 4),
        clause_count=len(placements),
        d_on_ms=0.0,
        d_off_ms=round((actual_offset - target_offset) * 1000.0, 2),
        cutaway_windows=cutaways,
        max_inter_clause_gap_sec=round(max_gap_sec, 4),
    )
