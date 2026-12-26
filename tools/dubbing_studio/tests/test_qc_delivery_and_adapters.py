"""QC、线性混音守恒、SRT/DRT、云盘校验、三大适配器与 CLI 离线单测。"""

from __future__ import annotations

import csv
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import numpy as np

from tools.dubbing_studio.adapters.remake_v4_adapter import load_remake_v4_profile
from tools.dubbing_studio.adapters.standalone_adapter import load_standalone_profile
from tools.dubbing_studio.adapters.translate_adapter import load_translate_profile
from tools.dubbing_studio.core.constants import TARGET_SAMPLE_RATE
from tools.dubbing_studio.core.dsp_clean import write_wav_48k_24bit
from tools.dubbing_studio.delivery.gdrive_sync import sync_and_verify_parity
from tools.dubbing_studio.delivery.review_video import build_clean_review_mp4_command, write_concat_file_list
from tools.dubbing_studio.delivery.srt_and_drt import inspect_drt_archive, write_synced_srt
from tools.dubbing_studio.delivery.stem_mixer import build_conserved_stems
from tools.dubbing_studio.qc.blind_review_html import build_standalone_review_html
from tools.dubbing_studio.qc.gpt_audio_qc import build_gpt_audio_qc_spec
from tools.dubbing_studio.qc.natural_auditor import audit_candidate_audio, rank_top_k_candidates

WORKSPACE_ROOT = Path(__file__).resolve().parents[3]


class TestQcDeliveryAndAdapters(unittest.TestCase):
    def test_natural_auditor_and_gpt_qc_spec(self) -> None:
        sr = TARGET_SAMPLE_RATE
        t = np.linspace(0, 1.0, sr, endpoint=False)
        clean = 0.2 * np.sin(2.0 * np.pi * 300.0 * t)
        clean[0] = 0.0
        clean[-1] = 0.0
        r1 = audit_candidate_audio("t1", clean, target_duration_sec=1.0, campp_sim=0.88)
        self.assertTrue(r1.passed, r1.reject_reasons)

        bad_edge = clean.copy()
        bad_edge[0] = 0.2
        r2 = audit_candidate_audio("t2", bad_edge, target_duration_sec=1.0, campp_sim=0.88)
        self.assertFalse(r2.passed)
        top = rank_top_k_candidates([r2, r1], top_k=1)
        self.assertEqual(top[0].candidate_id, "t1")

        spec_api = build_gpt_audio_qc_spec("audit.mp4", [], deep_review=False)
        self.assertEqual(spec_api.model, "gpt-6.3-astra")
        self.assertEqual(spec_api.reasoning_effort, "high")
        spec_max = build_gpt_audio_qc_spec("audit.mp4", [], deep_review=True)
        self.assertEqual(spec_max.reasoning_effort, "max")
        spec_codex = build_gpt_audio_qc_spec("audit.mp4", [], use_codex_bridge=True)
        self.assertEqual(spec_codex.channel, "codex_sol_bridge")
        self.assertEqual(spec_codex.model, "gpt-6.2-sol")

    def test_standalone_blind_review_html_offline_invariants(self) -> None:
        sr = TARGET_SAMPLE_RATE
        with tempfile.TemporaryDirectory() as td:
            wav = write_wav_48k_24bit(Path(td) / "opt_a.wav", np.zeros(sr // 4), sr=sr)
            html_out = build_standalone_review_html(
                title="Gate3 离线测试",
                store_key="test_store_v1",
                cards=[
                    {
                        "line_id": "L01",
                        "role": "测试角色",
                        "text": "台词测试",
                        "timing": "0.00s -> 0.25s",
                        "options": [{"id": "Option_A", "label": "版本 A", "audio_path": str(wav)}],
                    }
                ],
                output_html=Path(td) / "review.html",
            )
            txt = html_out.read_text(encoding="utf-8")
            self.assertIn("data:audio/wav;base64,", txt)
            self.assertIn("@media (max-width: 640px)", txt)
            self.assertNotIn("http://", txt)
            self.assertNotIn("https://", txt)
            self.assertNotIn(str(wav), txt)

    def test_linear_mix_conservation_zero_residual(self) -> None:
        sr = TARGET_SAMPLE_RATE
        n = sr * 2
        rng = np.random.default_rng(7)
        base_dx = rng.uniform(-0.1, 0.1, n)
        new_dx = base_dx.copy()
        new_dx[sr // 2 : sr] = 0.15 * np.sin(2.0 * np.pi * 350.0 * np.linspace(0, 0.5, sr // 2, endpoint=False))
        # 故意在编辑窗外也注入扰动，验证 build_conserved_stems 自动恢复零残差
        new_dx[0:100] = 0.5
        fx = rng.uniform(-0.02, 0.02, n)
        mx = rng.uniform(-0.02, 0.02, n)

        with tempfile.TemporaryDirectory() as td:
            rep = build_conserved_stems(
                base_dx=base_dx,
                new_dx=new_dx,
                fx=fx,
                mx=mx,
                edit_windows_samples=[(sr // 2, sr)],
                output_dir=Path(td) / "stems",
                prefix="TEST_V20",
                sr=sr,
            )
            self.assertTrue(rep.passed, rep.violations)
            self.assertEqual(rep.outside_dx_max_residual, 0.0)
            self.assertEqual(rep.outside_mix_max_residual, 0.0)
            for p in (rep.dx_path, rep.fx_path, rep.mx_path, rep.mix_path):
                self.assertTrue(Path(p).is_file())

    def test_srt_drt_review_mp4_and_gdrive_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            srt_info = write_synced_srt(
                [
                    {"start_sec": 1.0, "end_sec": 2.5, "text": "第一句"},
                    {"start_sec": 2.2, "end_sec": 3.5, "text": "第二句重叠自动修正"},
                ],
                root / "out.srt",
            )
            self.assertEqual(srt_info["cue_count"], 2)
            self.assertEqual(srt_info["overlaps_fixed"], 1)

            drt = root / "ep.drt"
            with zipfile.ZipFile(drt, "w") as zf:
                zf.writestr("project.xml", "<resolve/>")
            self.assertTrue(inspect_drt_archive(drt)["valid"])

            clist = write_concat_file_list([root / "seg_01.mp4"], root / "concat.txt")
            cmd = build_clean_review_mp4_command(clist["concat_list"], root / "mix.wav", root / "out.mp4", ass_subtitle=root / "sub.ass")
            self.assertIn("libx264", cmd)
            self.assertIn("48000", cmd)

            local_d = root / "local"
            remote_d = root / "remote"
            local_d.mkdir()
            remote_d.mkdir()
            (local_d / "a.txt").write_text("hello", encoding="utf-8")
            (remote_d / "stale.wav").write_text("old", encoding="utf-8")
            sync_rep = sync_and_verify_parity(local_d, remote_d, prune_stale=True)
            self.assertTrue(sync_rep["passed"])
            self.assertEqual(sync_rep["pruned_stale_count"], 1)
            self.assertFalse((remote_d / "stale.wav").exists())

    def test_three_adapters_and_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) standalone adapter
            csv_p = root / "lines.csv"
            with csv_p.open("w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["line_id", "role", "text", "start_sec", "end_sec"])
                w.writeheader()
                w.writerow({"line_id": "L01", "role": "主角", "text": "开始行动", "start_sec": "1.0", "end_sec": "2.4"})
            p_st = load_standalone_profile("proj1", "ep01", csv_p, root / "out_st")
            self.assertEqual(p_st.validate(), [])
            self.assertEqual(len(p_st.lines), 1)

            # 2) remake_v4 adapter
            proj = root / "remake_proj"
            (proj / "中间文件" / "原片分析" / "第01集").mkdir(parents=True)
            (proj / "分集" / "第01集").mkdir(parents=True)
            with (proj / "中间文件" / "原片分析" / "第01集" / "cuts.csv").open("w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["segment_id", "start_s", "end_s"])
                w.writeheader()
                w.writerow({"segment_id": "segment_01", "start_s": "0.0", "end_s": "4.0"})
            with (proj / "分集" / "第01集" / "第01集_台词生成表.csv").open("w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["segment", "shot", "speaker", "text", "voice_type"])
                w.writeheader()
                w.writerow({"segment": "segment_01", "shot": "镜头01", "speaker": "张三", "text": "测试心声", "voice_type": "心声OS"})
            p_rm = load_remake_v4_profile(proj, "第01集")
            self.assertEqual(p_rm.validate(), [])
            self.assertEqual(p_rm.roles["张三"].engine, "indextts25")

            # 3) translate adapter
            dub_seg = root / "demo.dub_segments.json"
            dub_seg.write_text(
                json.dumps(
                    {"tgt_lang": "zh", "segments": [{"id": "T001", "speaker": "HOST", "start": 0.5, "end": 2.0, "text": "欢迎观看"}]},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            p_tr = load_translate_profile(dub_seg)
            self.assertEqual(p_tr.validate(), [])
            self.assertEqual(p_tr.source_mode, "translate")

            # 4) CLI doctor / init / verify / plan-synth
            prof_json = root / "dubbing_project.json"
            r_doc = subprocess.run(
                [sys.executable, "-B", "-m", "tools.dubbing_studio", "--json", "doctor"],
                cwd=str(WORKSPACE_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r_doc.returncode, 0, r_doc.stderr)
            self.assertTrue(json.loads(r_doc.stdout)["ok"])

            r_init = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "tools.dubbing_studio",
                    "--json",
                    "init",
                    "--mode",
                    "standalone",
                    "--project-id",
                    "cli_demo",
                    "--episode-id",
                    "ep01",
                    "--lines-source",
                    str(csv_p),
                    "--output-dir",
                    str(root / "out_cli"),
                    "--out-profile",
                    str(prof_json),
                ],
                cwd=str(WORKSPACE_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r_init.returncode, 0, r_init.stderr + r_init.stdout)

            r_ver = subprocess.run(
                [sys.executable, "-B", "-m", "tools.dubbing_studio", "--json", "verify", "--profile", str(prof_json)],
                cwd=str(WORKSPACE_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r_ver.returncode, 0, r_ver.stderr + r_ver.stdout)
            self.assertEqual(json.loads(r_ver.stdout)["total_voice_switches"], 0)

            r_plan = subprocess.run(
                [sys.executable, "-B", "-m", "tools.dubbing_studio", "--json", "plan-synth", "--profile", str(prof_json)],
                cwd=str(WORKSPACE_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(r_plan.returncode, 0, r_plan.stderr + r_plan.stdout)
            self.assertTrue(json.loads(r_plan.stdout)["requires_colab_release"])


if __name__ == "__main__":
    unittest.main()
