"""Core 零拉伸、只读保护、DSP 与 ADR-0011 算力守卫离线单测。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np

from tools.dubbing_studio.core.constants import TARGET_SAMPLE_RATE
from tools.dubbing_studio.core.dsp_clean import (
    apply_clean_voice_dsp,
    measure_true_peak_dbtp_4x,
    read_audio_48k_mono,
    synthesize_room_tone,
    write_wav_48k_24bit,
)
from tools.dubbing_studio.core.project_profile import DialogueLineSpec, ProjectProfile, RoleVoiceLock
from tools.dubbing_studio.core.zero_stretch_fitter import (
    ZeroStretchViolationError,
    assert_not_readonly_target,
    assert_zero_stretch,
    place_audio_zero_stretch,
)
from tools.dubbing_studio.synth.compute_guard import (
    ComputePolicyViolationError,
    build_colab_release_wrapper,
    resolve_compute_backend,
)
from tools.dubbing_studio.synth.engine_router import build_synth_plan, select_natural_pace_candidate


class TestCoreAndComputeGuard(unittest.TestCase):
    def test_zero_stretch_hard_lock(self) -> None:
        assert_zero_stretch(1.0)
        with self.assertRaises(ZeroStretchViolationError):
            assert_zero_stretch(1.05)
        for tool in ("atempo=1.1", "rubberband", "WSOLA", "td_psola"):
            with self.assertRaises(ZeroStretchViolationError):
                assert_zero_stretch(1.0, tool_name=tool)

    def test_readonly_target_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ro = Path(td) / "readonly_legacy"
            ro.mkdir()
            with self.assertRaises(ZeroStretchViolationError):
                assert_not_readonly_target(ro / "sub" / "a.wav", [ro])
            assert_not_readonly_target(Path(td) / "new_output" / "a.wav", [ro])

    def test_dsp_clean_and_wav_roundtrip(self) -> None:
        sr = TARGET_SAMPLE_RATE
        t = np.linspace(0.0, 0.5, int(sr * 0.5), endpoint=False)
        sig = 0.25 * np.sin(2.0 * np.pi * 440.0 * t)
        cleaned = apply_clean_voice_dsp(sig, sr=sr)
        self.assertEqual(len(cleaned), len(sig))
        self.assertLess(measure_true_peak_dbtp_4x(cleaned), -1.0)
        with tempfile.TemporaryDirectory() as td:
            p = write_wav_48k_24bit(Path(td) / "out.wav", cleaned, sr=sr)
            loaded, lsr = read_audio_48k_mono(p)
            self.assertEqual(lsr, TARGET_SAMPLE_RATE)
            self.assertEqual(len(loaded), len(cleaned))

    def test_place_audio_zero_stretch_and_room_tone(self) -> None:
        sr = TARGET_SAMPLE_RATE
        tl = np.zeros(sr * 2, dtype=np.float64)
        clip = 0.2 * np.sin(2.0 * np.pi * 300.0 * np.linspace(0, 0.4, int(sr * 0.4), endpoint=False))
        res = place_audio_zero_stretch(tl, clip, onset_sec=0.5, target_end_sec=0.95, line_id="L01", sr=sr)
        self.assertEqual(res.stretch_ratio, 1.0)
        self.assertAlmostEqual(res.onset_sec, 0.5, places=3)
        self.assertEqual(res.overflow_frames, 0.0)
        bed = synthesize_room_tone(sr // 2, sr=sr)
        self.assertEqual(len(bed), sr // 2)

    def test_adr0011_compute_guard_invariants(self) -> None:
        # 1. 默认走 colab 且必须带强释卡标记
        d_colab = resolve_compute_backend("indextts25")
        self.assertEqual(d_colab.backend, "colab")
        self.assertTrue(d_colab.requires_colab_release)

        # 2. 云端失败严禁静默降级本地 GPU
        with self.assertRaises(ComputePolicyViolationError):
            resolve_compute_backend("voxcpm2", compute_backend="colab", cloud_failed=True)

        # 3. 未显式授权严禁 local-gpu
        with self.assertRaises(ComputePolicyViolationError):
            resolve_compute_backend("voxcpm2", compute_backend="local-gpu", explicit_local_gpu_approved=False)

        # 4. 显式授权但非白名单模型（IndexTTS-2.5）严禁 local-gpu
        with self.assertRaises(ComputePolicyViolationError):
            resolve_compute_backend("indextts25", compute_backend="local-gpu", explicit_local_gpu_approved=True)

        # 5. 显式授权白名单模型 VoxCPM 2 放行 local-gpu
        d_local = resolve_compute_backend("VoxCPM 2", compute_backend="local-gpu", explicit_local_gpu_approved=True)
        self.assertEqual(d_local.backend, "local-gpu")
        self.assertEqual(d_local.engine, "voxcpm2")
        self.assertFalse(d_local.requires_colab_release)

        # 6. 禁用模型拦截
        with self.assertRaises(ComputePolicyViolationError):
            resolve_compute_backend("omnivoice")

        # 7. Colab try/finally 强释卡模板含 rclone.conf 与 colab stop
        wrapper = build_colab_release_wrapper("python job.py")
        self.assertIn("finally", wrapper)
        self.assertIn("rm -f /tmp/rclone.conf", wrapper)
        self.assertIn("colab stop", wrapper)

    def test_profile_validation_and_synth_plan(self) -> None:
        prof = ProjectProfile(
            project_id="demo",
            episode_id="ep01",
            source_mode="standalone",
            compute_backend="colab",
            roles={"角色A": RoleVoiceLock(role="角色A", engine="VoxCPM 2", master_wav="a.wav")},
            lines=[DialogueLineSpec(line_id="L01", role="角色A", text="你好", start_sec=1.0, end_sec=2.2)],
        )
        self.assertEqual(prof.validate(), [])
        plans = build_synth_plan(prof, candidates_per_line=3)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].stretch_ratio, 1.0)
        self.assertEqual(len(plans[0].candidate_seeds), 3)

        best = select_natural_pace_candidate(
            1.2,
            [
                {"id": "c1", "duration_sec": 1.8, "quality_score": 4.9},
                {"id": "c2", "duration_sec": 1.18, "quality_score": 4.5},
            ],
        )
        self.assertEqual(best["id"], "c2")


if __name__ == "__main__":
    unittest.main()
