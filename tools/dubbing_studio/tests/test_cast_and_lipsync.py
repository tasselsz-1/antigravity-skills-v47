"""Cast 单角色零切换、音色蒸馏与 Lipsync 视觉口型对齐离线单测。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np

from tools.dubbing_studio.cast.cast_forge import audit_cast_library
from tools.dubbing_studio.cast.timbre_distill import purify_distilled_master
from tools.dubbing_studio.cast.timbre_lock import audit_single_voice_lock
from tools.dubbing_studio.core.constants import FLOW_NATIVE_AV_LAG_SEC, TARGET_SAMPLE_RATE
from tools.dubbing_studio.core.dsp_clean import write_wav_48k_24bit
from tools.dubbing_studio.core.project_profile import ProjectProfile, RoleVoiceLock
from tools.dubbing_studio.lipsync.native_truth import extract_visual_lip_islands, summarize_lipsync_accuracy
from tools.dubbing_studio.lipsync.valley_aligner import align_line_to_visual_targets, split_audio_at_valleys
from tools.dubbing_studio.lipsync.visual_calibrator import CalibrationSample, estimate_av_lag_sec


def _make_tone_burst(sr: int, total_sec: float, bursts: list[tuple[float, float]]) -> np.ndarray:
    y = np.zeros(int(round(sr * total_sec)), dtype=np.float64)
    for a, b in bursts:
        ia = int(round(a * sr))
        ib = min(len(y), int(round(b * sr)))
        t = np.linspace(0.0, (ib - ia) / float(sr), ib - ia, endpoint=False)
        y[ia:ib] = 0.25 * np.sin(2.0 * np.pi * 600.0 * t)
    return y


class TestCastAndLipsync(unittest.TestCase):
    def test_single_voice_lock_zero_switches_and_alias_normalization(self) -> None:
        prof = ProjectProfile(
            project_id="demo",
            episode_id="ep01",
            roles={
                "角色A": RoleVoiceLock(role="角色A", engine="v19_locked", master_wav="a_master.wav"),
                "角色B": RoleVoiceLock(role="角色B", engine="voxcpm2", master_wav="b_master.wav"),
            },
            forbidden_merge_pairs=[("角色A", "角色B")],
        )
        ok_records = [
            {"line_id": "L01", "role": "角色A", "engine": "arm0_baseline_v19", "master_wav": "x/a_master.wav"},
            {"line_id": "L02", "role": "角色A", "engine": "v19_locked", "master_wav": "y/a_master.wav"},
            {"line_id": "L03", "role": "角色B", "engine": "VoxCPM 2", "master_wav": "b_master.wav"},
        ]
        rep = audit_single_voice_lock(prof, ok_records)
        self.assertTrue(rep.passed, rep.violations)
        self.assertEqual(rep.total_voice_switches, 0)

        # 同角色切换 master 必须拦截
        bad_records = ok_records + [
            {"line_id": "L04", "role": "角色B", "engine": "voxcpm2", "master_wav": "other_master.wav"},
        ]
        rep_bad = audit_single_voice_lock(prof, bad_records)
        self.assertFalse(rep_bad.passed)
        self.assertEqual(rep_bad.total_voice_switches, 1)

        # 禁用合并对共享 master 必须拦截
        shared_bad = [
            {"line_id": "L01", "role": "角色A", "engine": "v19_locked", "master_wav": "same.wav"},
            {"line_id": "L02", "role": "角色B", "engine": "voxcpm2", "master_wav": "same.wav"},
        ]
        rep_shared = audit_single_voice_lock(prof, shared_bad)
        self.assertFalse(rep_shared.passed)
        self.assertTrue(any("FORBIDDEN_MERGE_PAIR" in v for v in rep_shared.violations))

    def test_timbre_distill_and_cast_audit(self) -> None:
        sr = TARGET_SAMPLE_RATE
        y = _make_tone_burst(sr, 9.0, [(0.2, 8.8)])
        with tempfile.TemporaryDirectory() as td:
            raw_p = write_wav_48k_24bit(Path(td) / "raw.wav", y, sr=sr)
            cast_dir = Path(td) / "voice_cast"
            guide_dir = Path(td) / "acting_guides"
            guide_dir.mkdir()
            info = purify_distilled_master(raw_p, cast_dir / "role_normal_0.wav")
            self.assertTrue(info["within_master_window"])
            audit = audit_cast_library(cast_dir, acting_guides_dir=guide_dir)
            self.assertTrue(audit["passed"], audit["errors"])
            # 若 acting_guides 与 voice_cast 重叠必须报错
            bad_audit = audit_cast_library(cast_dir, acting_guides_dir=cast_dir)
            self.assertFalse(bad_audit["passed"])

    def test_visual_calibrator_and_native_truth_islands(self) -> None:
        samples = [
            CalibrationSample("L01", "seg_08.mp4", 1.00, 1.17),
            CalibrationSample("L38", "seg_29.mp4", 2.00, 2.19),
            CalibrationSample("L44", "seg_33.mp4", 3.00, 3.20),
            CalibrationSample("L61", "seg_42.mp4", 4.00, 4.18),
        ]
        cal = estimate_av_lag_sec(samples)
        self.assertEqual(cal["sample_count"], 4)
        self.assertAlmostEqual(cal["av_lag_sec"], 0.185, places=3)

        sr = TARGET_SAMPLE_RATE
        native = _make_tone_burst(sr, 3.0, [(0.59, 1.19), (1.79, 2.39)])
        islands = extract_visual_lip_islands(native, sr=sr, av_lag_sec=FLOW_NATIVE_AV_LAG_SEC)
        self.assertEqual(len(islands), 2)
        self.assertAlmostEqual(islands[0].visual_start_sec, 0.40, delta=0.04)
        self.assertAlmostEqual(islands[1].visual_start_sec, 1.60, delta=0.04)

        stats = summarize_lipsync_accuracy([{"d_on_ms": 0.0, "d_off_ms": 80.0}, {"d_on_ms": 20.0, "d_off_ms": 100.0}])
        self.assertEqual(stats["count"], 2)
        self.assertEqual(stats["don_max_ms"], 20.0)

    def test_valley_aligner_multi_clause_zero_stretch(self) -> None:
        sr = TARGET_SAMPLE_RATE
        # 候选音频包含 2 个子句，中间有 0.25s 停顿谷底
        cand = _make_tone_burst(sr, 1.6, [(0.05, 0.55), (0.80, 1.40)])
        chunks = split_audio_at_valleys(cand, num_clauses=2, sr=sr)
        self.assertEqual(len(chunks), 2)

        # 视觉口型要求第 1 子句在 10.0s，第 2 子句拉宽停顿到 11.2s
        res = align_line_to_visual_targets(cand, [(10.0, 10.55), (11.2, 11.85)], sr=sr)
        self.assertEqual(res.stretch_ratio, 1.0)
        self.assertEqual(res.clause_count, 2)
        self.assertEqual(res.d_on_ms, 0.0)
        self.assertGreaterEqual(res.offset_sec, 11.75)


if __name__ == "__main__":
    unittest.main()
