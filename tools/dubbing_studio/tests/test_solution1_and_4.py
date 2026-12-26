"""解法 1（同镜连句合并 + 2–3s 前缀续写 + 同场 F0/LUFS 连贯门禁）与解法 4（>0.75s 反打藏口型与标记输出）离线单测。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from tools.dubbing_studio.cast.timbre_lock import audit_same_scene_timbre_continuity
from tools.dubbing_studio.core.constants import (
    CUTAWAY_TRIGGER_SILENCE_SEC,
    MAX_NATURAL_INTER_CLAUSE_SILENCE_SEC,
    TARGET_SAMPLE_RATE,
)
from tools.dubbing_studio.core.project_profile import DialogueLineSpec, ProjectProfile, RoleVoiceLock
from tools.dubbing_studio.delivery.srt_and_drt import (
    build_cutaway_markers,
    write_cutaway_delivery_manifest,
    write_davinci_edl_markers,
)
from tools.dubbing_studio.lipsync.valley_aligner import (
    align_line_to_visual_targets,
    detect_bilabial_anchor,
    select_non_repeating_cutaway_clip,
)
from tools.dubbing_studio.qc.natural_auditor import (
    audit_scene_continuity,
    estimate_median_f0_hz,
    f0_delta_semitones,
    measure_audio_continuity_features,
)
from tools.dubbing_studio.synth.engine_router import (
    build_shot_group_synth_plan,
    extract_prefix_continuation_tail,
)


def _tone(sr: int, sec: float, freq_hz: float, amp: float = 0.20) -> np.ndarray:
    n = int(round(sr * sec))
    t = np.linspace(0.0, sec, n, endpoint=False)
    y = amp * np.sin(2.0 * np.pi * freq_hz * t)
    # 加入轻微二次谐波更贴近真实基频周期结构
    y += (amp * 0.35) * np.sin(2.0 * np.pi * (2.0 * freq_hz) * t)
    return y


class TestSolution1And4(unittest.TestCase):
    def test_shot_group_merge_and_prefix_continuation(self) -> None:
        prof = ProjectProfile(
            project_id="babai",
            episode_id="ep03",
            compute_backend="colab",
            roles={"谢晋元": RoleVoiceLock(role="谢晋元", engine="voxcpm2", master_wav="xie.wav")},
            lines=[
                # 同一连续镜头超过 12s，应前两句合并，第三句自动走 Prefix Continuation
                DialogueLineSpec(line_id="L01", role="谢晋元", text="第一句报告", start_sec=0.0, end_sec=5.0, clip_path="seg_01.mp4"),
                DialogueLineSpec(line_id="L02", role="谢晋元", text="第二句紧接", start_sec=5.4, end_sec=11.0, clip_path="seg_01.mp4"),
                DialogueLineSpec(line_id="L03", role="谢晋元", text="第三句超十二秒续写", start_sec=11.5, end_sec=15.0, clip_path="seg_01.mp4"),
            ],
        )
        plans = build_shot_group_synth_plan(prof, candidates_per_line=2, max_single_pass_sec=12.0)
        self.assertEqual(len(plans), 2)
        self.assertTrue(plans[0].is_shot_group_merged)
        self.assertEqual(plans[0].member_line_ids, ["L01", "L02"])
        self.assertEqual(plans[0].text, "第一句报告，第二句紧接")
        self.assertEqual(plans[0].stretch_ratio, 1.0)
        self.assertEqual(plans[1].member_line_ids, ["L03"])
        self.assertEqual(plans[1].prefix_continuation_from_job, plans[0].line_id)
        self.assertEqual(plans[1].compute.backend, "colab")

        # 验证前缀续写截取 2.0–3.0s 真实尾部音频且首尾零阶跃
        sr = TARGET_SAMPLE_RATE
        prev_wav = np.concatenate([_tone(sr, 5.0, 140.0), np.zeros(int(sr * 0.5))])
        tail = extract_prefix_continuation_tail(prev_wav, sr=sr, min_sec=2.0, max_sec=3.0)
        self.assertGreaterEqual(len(tail) / sr, 2.0)
        self.assertLessEqual(len(tail) / sr, 3.05)
        self.assertAlmostEqual(float(abs(tail[0])), 0.0, places=5)

    def test_f0_and_lufs_continuity_gate(self) -> None:
        sr = TARGET_SAMPLE_RATE
        a1 = _tone(sr, 0.8, 132.0, amp=0.20)
        a2_ok = _tone(sr, 0.8, 136.0, amp=0.20)
        a3_jump = _tone(sr, 0.8, 167.0, amp=0.14)  # +4.07 st 且响度骤降

        f1 = measure_audio_continuity_features(a1, sr=sr)
        f2 = measure_audio_continuity_features(a2_ok, sr=sr)
        f3 = measure_audio_continuity_features(a3_jump, sr=sr)
        self.assertIsNotNone(f1["median_f0_hz"])
        self.assertAlmostEqual(float(f1["median_f0_hz"]), 132.0, delta=2.0)
        self.assertGreater(abs(f0_delta_semitones(float(f1["median_f0_hz"]), float(f3["median_f0_hz"]))), 3.5)

        ok_rep = audit_scene_continuity(
            [
                {"line_id": "L01", "role": "张柏亭", "scene_id": "seg_12", "start_sec": 0.0, "end_sec": 0.8, **f1},
                {"line_id": "L02", "role": "张柏亭", "scene_id": "seg_12", "start_sec": 1.25, "end_sec": 2.05, **f2},
            ]
        )
        self.assertTrue(ok_rep.passed, ok_rep.violations)

        prof = ProjectProfile(
            project_id="babai",
            episode_id="ep02",
            lines=[
                DialogueLineSpec(line_id="L08", role="张柏亭", text="前句", start_sec=0.0, end_sec=0.8, clip_path="seg_12.mp4"),
                DialogueLineSpec(line_id="L09", role="张柏亭", text="后句跳音长静音", start_sec=2.1, end_sec=2.9, clip_path="seg_12.mp4"),
            ],
        )
        bad_rep = audit_same_scene_timbre_continuity(
            prof,
            [
                {"line_id": "L08", **f1},
                {"line_id": "L09", **f3},
            ],
        )
        self.assertFalse(bad_rep.passed)
        self.assertTrue(any("F0_JUMP_EXCEEDED" in v for v in bad_rep.violations))
        self.assertTrue(any("LUFS_JUMP_EXCEEDED" in v for v in bad_rep.violations))
        self.assertTrue(any("INTER_CLAUSE_SILENCE_EXCEEDED" in v for v in bad_rep.violations))

    def test_solution4_forbids_long_dead_silence_and_emits_cutaway_markers(self) -> None:
        sr = TARGET_SAMPLE_RATE
        # 两子句音频（中间 0.25s 谷底）
        y = np.zeros(int(sr * 1.6), dtype=np.float64)
        y[int(sr * 0.05) : int(sr * 0.55)] = _tone(sr, 0.5, 220.0)
        y[int(sr * 0.80) : int(sr * 1.40)] = _tone(sr, 0.6, 220.0)

        # 视觉窗口强制拉宽至 1.30s 停顿（>0.75s），应自动拦截死静音并输出 L-Cut 反打 + 闭唇音回切建议
        res = align_line_to_visual_targets(
            y,
            [(10.0, 10.55), (11.85, 12.45)],
            sr=sr,
            clause_texts=["已经到达真如车站", "本师在八字桥附近"],
            fps=24,
        )
        self.assertEqual(res.stretch_ratio, 1.0)
        self.assertLessEqual(res.max_inter_clause_gap_sec, MAX_NATURAL_INTER_CLAUSE_SILENCE_SEC)
        self.assertEqual(len(res.cutaway_windows), 1)
        cw = res.cutaway_windows[0]
        self.assertGreater(cw.visual_gap_sec, CUTAWAY_TRIGGER_SILENCE_SEC)
        self.assertLessEqual(cw.audio_gap_sec, MAX_NATURAL_INTER_CLAUSE_SILENCE_SEC)
        self.assertEqual(cw.bilabial_anchor_char, "本")

        ch, idx = detect_bilabial_anchor("预计下午四点钟，本师到达")
        self.assertEqual(ch, "本")
        self.assertGreater(idx, 0)

        # 原则 A：防前后 10s 复读筛选反打镜头
        picked = select_non_repeating_cutaway_clip(
            target_time_sec=90.0,
            scene_id="meeting",
            candidate_clips=[
                {"clip_id": "seg_13", "scene_id": "meeting", "timeline_sec": 95.0, "unused_tail_frames": 80, "is_reaction_shot": True},
                {"clip_id": "seg_10", "scene_id": "meeting", "timeline_sec": 72.0, "unused_tail_frames": 62, "is_reaction_shot": True},
            ],
        )
        self.assertIsNotNone(picked)
        self.assertEqual(picked["clip_id"], "seg_10")

        # 导出 DaVinci Marker EDL 与交付清单 JSON
        markers = build_cutaway_markers([{**cw.to_dict(), "line_id": "L08_L09", "role": "张柏亭", "suggested_cutaway_clip": "seg_10"}], fps=24)
        self.assertEqual(len(markers), 1)
        self.assertIn("bilabial=本", markers[0]["note"])
        with tempfile.TemporaryDirectory() as td:
            edl_info = write_davinci_edl_markers(markers, Path(td) / "lcut.edl", fps=24)
            edl_text = Path(edl_info["edl_path"]).read_text(encoding="utf-8")
            self.assertIn("ResolveColorCyan", edl_text)
            self.assertIn("CUTAWAY / L-CUT", edl_text)
            man_info = write_cutaway_delivery_manifest(markers, Path(td) / "cutaways.json")
            data = json.loads(Path(man_info["manifest_path"]).read_text(encoding="utf-8"))
            self.assertEqual(data["marker_count"], 1)


if __name__ == "__main__":
    unittest.main()
