"""Phase 5c offline regression tests for dual historical remake profiles (16:9→9:16 & 16:9→16:9).

100% offline: zero network calls, zero live API keys, zero credit spend.
Covers:
1. historical_profiles.py canonical resolution, alias normalization, conflict detection, and 24fps default;
2. historical_16x9_prompts.md 11-section contract parity with historical_9x16_prompts.md;
3. historical_9x16.py load_prompt_sections / build_shots_manifest / CLI parsers (--profile historical_16x9);
4. historical_9x16_v2.py render_l1_deliverables / _assemble_strategy_a_frame_prompts / generate_static_frame_prompts;
5. ab_split_qc.py STATIC_KEYFRAME_QC_SCHEMA (narrative_meaning_fidelity), hstack/vstack filter_complex,
   24fps default preview reel, and CLI flags (--profile / --layout);
6. p2_pack_ingest.py + p2_autopilot.py + adapters/codex_sol_adapter.py + p2_desk.py dual-profile & aspect_ratio
   passthrough without colliding with Flow account flow_profile.
"""
from __future__ import annotations

import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from ext_collab import ab_split_qc, ext_bridge, historical_9x16, historical_9x16_v2
from ext_collab.adapters.codex_sol_adapter import CodexSolQcAdapter, build_review_prompt
from ext_collab.common import EpisodePaths, resolve_episode_paths
from ext_collab.ext_desk import Desk
from ext_collab.historical_profiles import (
    DEFAULT_VIDEO_FPS,
    PROFILE_HISTORICAL_16X9,
    PROFILE_HISTORICAL_9X16,
    infer_aspect_for_profile,
    normalize_historical_profile,
    resolve_historical_profile,
)
from ext_collab.p2_autopilot import P2Autopilot
from ext_collab.p2_pack_ingest import inspect_and_ingest_package


def _write_tiny_png(path: Path) -> None:
    """Write a minimal valid 1x1 PNG file offline without external deps."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # 1x1 RGBA transparent PNG
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
        b"\x00\x00\x00\rIDATx\x9cc`\x00\x02\x00\x00\x05\x00\x01\r\n-\xb4"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    path.write_bytes(png_bytes)


class TestHistoricalProfilesAndTemplates(unittest.TestCase):
    def test_profile_resolution_aliases_and_conflicts(self) -> None:
        self.assertEqual(DEFAULT_VIDEO_FPS, 24.0)
        self.assertEqual(normalize_historical_profile("historical_16x9"), PROFILE_HISTORICAL_16X9)
        self.assertEqual(normalize_historical_profile("16:9→16:9"), PROFILE_HISTORICAL_16X9)
        self.assertEqual(normalize_historical_profile("16:9"), PROFILE_HISTORICAL_16X9)
        self.assertEqual(normalize_historical_profile("historical_9x16"), PROFILE_HISTORICAL_9X16)
        self.assertEqual(normalize_historical_profile("16:9->9:16"), PROFILE_HISTORICAL_9X16)

        spec16 = resolve_historical_profile("historical_16x9")
        self.assertEqual(spec16.target_aspect_ratio, "16:9")
        self.assertTrue(spec16.is_same_aspect)
        self.assertEqual(spec16.default_recomposition_strategy, "S_same_aspect_1to1")
        self.assertEqual(spec16.schema_version, "historical_16x9_v2")

        spec9 = resolve_historical_profile("historical_9x16")
        self.assertEqual(spec9.target_aspect_ratio, "9:16")
        self.assertFalse(spec9.is_same_aspect)

        # Manifest inference fallback
        from_manifest = resolve_historical_profile(manifest={"schema_version": "historical_16x9_v2"})
        self.assertEqual(from_manifest.profile_id, PROFILE_HISTORICAL_16X9)

        # Conflict must raise ValueError
        with self.assertRaises(ValueError):
            resolve_historical_profile("historical_16x9", target_aspect_ratio="9:16")
        with self.assertRaises(ValueError):
            resolve_historical_profile("historical_9x16", target_aspect_ratio="16:9")

        self.assertEqual(infer_aspect_for_profile("historical_16x9"), "16:9")
        self.assertEqual(infer_aspect_for_profile("historical_9x16"), "9:16")
        self.assertEqual(infer_aspect_for_profile(None, "16:9"), "16:9")

    def test_prompt_templates_11_section_parity(self) -> None:
        sec_9x16 = historical_9x16.load_prompt_sections(profile=PROFILE_HISTORICAL_9X16)
        sec_16x9 = historical_9x16.load_prompt_sections(profile=PROFILE_HISTORICAL_16X9)
        self.assertEqual(set(sec_16x9.keys()), set(sec_9x16.keys()))
        self.assertEqual(len(sec_16x9), 11)
        self.assertIn("S_same_aspect_1to1", sec_16x9["L3_PROMPT"])
        self.assertIn("semantic_mismatch", sec_16x9["STATIC_KEYFRAME_QC_PROMPT"].lower())
        self.assertIn("narrative_meaning_fidelity", sec_16x9["STATIC_KEYFRAME_QC_PROMPT"])
        self.assertIn("16:9", sec_16x9["STATIC_FRAME_PROMPT_CODEX"])
        self.assertNotIn("60fps", sec_16x9["SYSTEM_INSTRUCTION"].lower())


class TestHistoricalV2AndAbSplitDualProfile(unittest.TestCase):
    def test_manifest_and_v2_deliverables_for_16x9(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "ep01.mp4"
            video.write_bytes(b"fake")
            cuts = root / "cuts.csv"
            cuts.write_text("shot_id,start_sec,end_sec\nS01,0.0,4.0\n", encoding="utf-8")
            out_dir = root / "work"

            def _fake_extract_shot_frames(vpath, shots, frames_dir, **kwargs):
                fdir = Path(frames_dir)
                fdir.mkdir(parents=True, exist_ok=True)
                for shot in shots:
                    sp = fdir / f"{shot['shot_id']}_start_16x9.png"
                    ep_png = fdir / f"{shot['shot_id']}_end_16x9.png"
                    _write_tiny_png(sp)
                    _write_tiny_png(ep_png)
                    shot["start_frame_png"] = str(sp)
                    shot["end_frame_png"] = str(ep_png)
                    shot["start_frame_sec"] = shot["start_sec"]
                    shot["end_frame_sec"] = shot["end_sec"]

            with mock.patch.object(
                historical_9x16,
                "probe_video",
                return_value={"duration_sec": 4.0, "fps": 24.0, "width": 1920, "height": 1080, "is_vfr": False, "has_audio": True},
            ), mock.patch.object(
                historical_9x16, "extract_lossless_16x9_frames", side_effect=_fake_extract_shot_frames
            ), mock.patch.object(
                historical_9x16,
                "analyze_shot_motion_and_flicker",
                return_value={"motion_tier": "standard", "recommended_l3_fps": 2.5, "avg_flow": 1.0, "flicker_score": 0.1},
            ), mock.patch.object(
                historical_9x16,
                "detect_suspect_internal_cuts",
                return_value=[],
            ):
                manifest = historical_9x16.build_shots_manifest(
                    episode_id="ep01",
                    video_path=video,
                    out_dir=out_dir,
                    cuts_path=cuts,
                    profile=PROFILE_HISTORICAL_16X9,
                )

            self.assertEqual(manifest["schema_version"], "historical_16x9_v2")
            self.assertEqual(manifest["profile"], PROFILE_HISTORICAL_16X9)
            self.assertEqual(manifest["remake_profile"], PROFILE_HISTORICAL_16X9)
            self.assertEqual(manifest["orig_aspect_ratio"], "16:9")
            self.assertEqual(manifest["target_aspect_ratio"], "16:9")
            self.assertEqual(manifest["aspect_ratio"], "16:9")
            self.assertEqual(manifest["default_fps"], 24.0)

            bible = {
                "episode_title": "测试历史片",
                "style_anchor_en": "35mm Eastmancolor film grain, natural overcast lighting",
                "negative_anchor_en": "no watermark, no subtitle, no pillarbox",
                "characters": [
                    {
                        "role_id": "CHAR_A",
                        "historical_name": "张三",
                        "visual_token_en": "weathered soldier in muddy uniform",
                        "costume_anchor_en": "torn cotton tunic",
                    }
                ],
                "scenes": [
                    {
                        "scene_id": "scene_01",
                        "location_zh": "仓库北窗",
                        "time_of_day": "黎明",
                        "shot_ids": ["S01"],
                    }
                ],
            }
            delivered = historical_9x16_v2.render_l1_deliverables(bible, manifest, out_dir)
            overview_md = out_dir / "l1_deliverables" / "01_剧情与连贯性总纲.md"
            self.assertIn(str(overview_md.resolve()), [str(Path(v).resolve()) for v in delivered.values()])
            bible_md = overview_md.read_text(encoding="utf-8")
            self.assertIn("16:9→16:9", bible_md)
            self.assertIn("24fps", bible_md)

            shot_meta = manifest["shots"][0]
            scene_lighting = {
                "scene_id": "scene_01",
                "scene_lighting_anchor_en": "cool dawn backlight through broken brick window",
            }
            prod = {
                "shot_id": "S01",
                "scene_id": "scene_01",
                "recomposition_strategy": "S_same_aspect_1to1",
                "framing_anchor_en": "Wide 16:9 horizontal framing matching original camera geometry",
                "must_keep_elements": ["soldier at left window", "sandbags at right"],
                "narrative_meaning_zh": "士兵守在窗边警戒",
                "characters": ["CHAR_A"],
                "first_frame_prompt_delta_en": "soldier crouches behind sandbags looking out",
                "last_frame_prompt_delta_en": "soldier raises binoculars slightly",
                "tail_anchor_mode": "derive_from_first",
                "video_prompt_en": "Slow push-in as dust motes drift across the dawn window.",
            }
            assembled = historical_9x16_v2._assemble_strategy_a_frame_prompts(
                shot_meta, prod, bible, scene_lighting, {}, profile=PROFILE_HISTORICAL_16X9
            )
            self.assertEqual(assembled["aspect_ratio"], "16:9")
            self.assertEqual(assembled["remake_profile"], PROFILE_HISTORICAL_16X9)
            self.assertEqual(assembled["_frame_prompt_source"], "deterministic_python_same_aspect_16x9")
            self.assertIn("16:9", assembled["first_frame_prompt_en"])
            self.assertIn("16:9", assembled["last_frame_prompt_en"])

            # Hybrid mode must execute 100% deterministically offline for S_same_aspect_1to1 without calling runner
            runner_called = False

            def _should_not_call(_payload):
                nonlocal runner_called
                runner_called = True
                raise AssertionError("S_same_aspect_1to1 hybrid mode should not call external runner")

            updated = historical_9x16_v2.generate_static_frame_prompts(
                manifest,
                bible,
                {"scene_01": scene_lighting},
                [prod],
                out_dir=out_dir,
                profile=PROFILE_HISTORICAL_16X9,
                mode="hybrid",
                runner=_should_not_call,
            )
            self.assertFalse(runner_called)
            self.assertEqual(updated[0]["aspect_ratio"], "16:9")
            self.assertEqual(updated[0]["remake_profile"], PROFILE_HISTORICAL_16X9)
            self.assertEqual(updated[0]["recomposition_strategy"], "S_same_aspect_1to1")

    def test_ab_split_schema_layouts_and_24fps_cli(self) -> None:
        scores_schema = ab_split_qc.STATIC_KEYFRAME_QC_SCHEMA["properties"]["scores"]
        self.assertIn("narrative_meaning_fidelity", scores_schema["properties"])
        self.assertIn("narrative_meaning_fidelity", scores_schema["required"])

        # Default target_fps on build_ab_preview_reel must be 24.0
        sig = inspect.signature(ab_split_qc.build_ab_preview_reel)
        self.assertEqual(sig.parameters["target_fps"].default, 24.0)

        fc_h = ab_split_qc.build_ab_split_filter_complex(
            shot_id="S01",
            target_height=720,
            target_fps=24.0,
            orig_start=0.0,
            orig_end=4.0,
            gen_start=0.0,
            gen_end=4.0,
            aligned_duration=4.0,
            orig_aspect_label="16:9",
            gen_aspect_label="16:9",
            layout="hstack",
            include_audio=False,
        )
        self.assertIn("hstack=inputs=2", fc_h)
        self.assertIn("pad=iw+4:ih:0:0", fc_h)
        self.assertIn("fps=24.000", fc_h)
        self.assertIn("scale=-2:720", fc_h)

        fc_v = ab_split_qc.build_ab_split_filter_complex(
            shot_id="S01",
            target_height=720,
            target_fps=24.0,
            orig_start=0.0,
            orig_end=4.0,
            gen_start=0.0,
            gen_end=4.0,
            aligned_duration=4.0,
            orig_aspect_label="16:9",
            gen_aspect_label="16:9",
            layout="vstack",
            include_audio=False,
        )
        self.assertIn("vstack=inputs=2", fc_v)
        self.assertIn("pad=iw:ih+4:0:0", fc_v)
        self.assertIn("scale=1280:-2", fc_v)

        with self.assertRaises(ValueError):
            ab_split_qc.build_ab_split_filter_complex(
                shot_id="S01",
                target_height=720,
                target_fps=24.0,
                orig_start=0.0,
                orig_end=4.0,
                gen_start=0.0,
                gen_end=4.0,
                aligned_duration=4.0,
                layout="diagonal",
                include_audio=False,
            )

        # CLI parsers accept --profile historical_16x9 and --layout vstack and default 24fps
        parser = ext_bridge.build_parser()
        ns_cut = parser.parse_args(
            ["hist-cut", "--profile", "historical_16x9", "--episode-id", "ep1", "--video", "v.mp4", "--out-dir", "w"]
        )
        self.assertEqual(ns_cut.profile, "historical_16x9")
        ns_prev = parser.parse_args(
            ["hist-ab-preview", "--profile", "historical_16x9", "--layout", "vstack", "--batch-json", "b.json", "--out-video", "o.mp4"]
        )
        self.assertEqual(ns_prev.profile, "historical_16x9")
        self.assertEqual(ns_prev.layout, "vstack")
        self.assertEqual(ns_prev.fps, 24.0)
        ns_patch = parser.parse_args(
            ["hist-patch", "--profile", "historical_16x9", "--out-dir", "w", "--shot-id", "S01", "--reason", "fix", "--first-frame", "f.png"]
        )
        self.assertEqual(ns_patch.profile, "historical_16x9")
        self.assertEqual(ns_patch.first_frame, "f.png")


class TestP2AutopilotAndAdapterDualProfile(unittest.TestCase):
    def _make_episode(self, root: Path) -> EpisodePaths:
        ep = resolve_episode_paths(project_dir=root, episode="第01集")
        ep.work_dir.mkdir(parents=True, exist_ok=True)
        ep.batches_dir.mkdir(parents=True, exist_ok=True)
        ep.handoff_dir.mkdir(parents=True, exist_ok=True)
        ep.delivery_dir.mkdir(parents=True, exist_ok=True)
        return ep

    def test_ingest_autopilot_desk_and_adapter_16x9_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ep = self._make_episode(root)
            pkg = ep.work_dir / "incoming_pack"
            batch_src = pkg / "生成批次" / "批次1"
            ref_img = batch_src / "ref_clean_frames" / "S01_净参考.png"
            _write_tiny_png(ref_img)
            prompt_file = batch_src / "U01" / "完整提示词.txt"
            prompt_file.parent.mkdir(parents=True, exist_ok=True)
            prompt_file.write_text("16:9 historical widescreen frame of soldier at dawn.", encoding="utf-8")

            # Pack declares remake_profile=historical_16x9 at manifest level, omitting explicit aspect_ratio
            jobs_doc = {
                "batch_id": "批次1",
                "wave": 1,
                "remake_profile": "historical_16x9",
                "jobs": [
                    {
                        "unit": "U01",
                        "source_frame": "ref_clean_frames/S01_净参考.png",
                        "prompt_file": "U01/完整提示词.txt",
                        "visible_characters": ["张三"],
                        "exact_people_count": 1,
                    }
                ],
            }
            (batch_src / "jobs.json").write_text(json.dumps(jobs_doc, ensure_ascii=False), encoding="utf-8")

            admitted = inspect_and_ingest_package(ep, source_path=str(pkg))
            self.assertTrue(admitted["ok"], admitted.get("errors"))
            self.assertEqual(len(admitted["units"]), 1)
            unit = admitted["units"][0]
            self.assertEqual(unit["remake_profile"], PROFILE_HISTORICAL_16X9)
            self.assertEqual(unit["aspect_ratio"], "16:9")

            # Staged jobs.json must persist aspect_ratio + remake_profile
            staged_manifest = json.loads((ep.batches_dir / "批次1" / "jobs.json").read_text(encoding="utf-8"))
            self.assertEqual(staged_manifest["aspect_ratio"], "16:9")
            self.assertEqual(staged_manifest["remake_profile"], PROFILE_HISTORICAL_16X9)
            self.assertEqual(staged_manifest["jobs"][0]["aspect_ratio"], "16:9")
            self.assertEqual(staged_manifest["jobs"][0]["remake_profile"], PROFILE_HISTORICAL_16X9)

            # P2Desk exposes remake_profile alongside aspect_ratio
            desk = Desk(ep, token="test_token_1234567890_ABCDEFGHIJ")
            detail = desk.p2.batch_detail("批次1")
            self.assertEqual(detail["units"][0]["aspect_ratio"], "16:9")
            self.assertEqual(detail["units"][0]["remake_profile"], PROFILE_HISTORICAL_16X9)

            # P2Autopilot must keep remake_profile strictly separate from Flow account flow_profile
            pilot = P2Autopilot(
                ep,
                notifier=mock.Mock(),
                qc_adapter=mock.Mock(),
                account_reader=lambda: {"acct_main": {"enabled": True, "status": "healthy"}},
            )
            try:
                ingest_res = pilot.ingest(
                    source_path=str(ep.batches_dir),
                    account_assignments={"acct_main": [{"units": ["U01"]}]},
                    auto_generate=False,
                )
                self.assertTrue(ingest_res["ok"], ingest_res.get("errors"))
                state = pilot._read()
                row = state["units"]["U01"]
                self.assertEqual(row["flow_profile"], "acct_main")
                self.assertEqual(row["remake_profile"], PROFILE_HISTORICAL_16X9)
                self.assertEqual(row["aspect_ratio"], "16:9")

                # _prepare_flow_commands writes unit_jobs.json with aspect_ratio=16:9 and --profile acct_main
                work_dir, plan_cmd, run_cmd = pilot._prepare_flow_commands(row, state["config"])
                unit_jobs = json.loads((work_dir / "unit_jobs.json").read_text(encoding="utf-8"))
                self.assertEqual(unit_jobs["aspect_ratio"], "16:9")
                self.assertEqual(unit_jobs["remake_profile"], PROFILE_HISTORICAL_16X9)
                self.assertEqual(unit_jobs["jobs"][0]["aspect_ratio"], "16:9")
                self.assertIn("acct_main", plan_cmd)
                self.assertIn("acct_main", run_cmd)
            finally:
                pilot.close()

    def test_ingest_rejects_conflicting_remake_profile_and_aspect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ep = self._make_episode(root)
            pkg = ep.work_dir / "bad_pack"
            batch_src = pkg / "生成批次" / "批次1"
            _write_tiny_png(batch_src / "ref.png")
            (batch_src / "U01").mkdir(parents=True, exist_ok=True)
            (batch_src / "U01" / "完整提示词.txt").write_text("prompt", encoding="utf-8")
            (batch_src / "jobs.json").write_text(
                json.dumps(
                    {
                        "batch_id": "批次1",
                        "wave": 1,
                        "remake_profile": "historical_16x9",
                        "aspect_ratio": "9:16",
                        "jobs": [{"unit": "U01", "source_frame": "ref.png"}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            res = inspect_and_ingest_package(ep, source_path=str(pkg))
            self.assertFalse(res["ok"])
            self.assertEqual(res["errors"][0]["code"], "CONFLICTING_ASPECT_RATIO")

    def test_codex_sol_adapter_prompt_compat_and_profile_injection(self) -> None:
        base_prompt = build_review_prompt("U01", "test prompt", 2, characters=["张三"], expected_count=1)
        self.assertNotIn("historical_16x9", base_prompt)
        self.assertNotIn("historical_9x16", base_prompt)

        p16 = build_review_prompt(
            "U01", "test prompt", 2, characters=["张三"], expected_count=1,
            aspect_ratio="16:9", remake_profile="historical_16x9",
        )
        self.assertIn("historical_16x9", p16)
        self.assertIn("16:9", p16)
        self.assertIn("letterbox/pillarbox", p16)
        self.assertIn("SEMANTIC_MISMATCH", p16)

        p9 = build_review_prompt(
            "U01", "test prompt", 2, characters=["张三"], expected_count=1,
            remake_profile="historical_9x16",
        )
        self.assertIn("historical_9x16", p9)
        self.assertIn("9:16", p9)

        # End-to-end review() call with fake runner confirms kwargs passthrough
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref = root / "ref.png"
            _write_tiny_png(ref)
            cands = [root / f"c{i}.png" for i in range(1, 5)]
            for c in cands:
                _write_tiny_png(c)
            pfile = root / "prompt.txt"
            pfile.write_text("16:9 scene", encoding="utf-8")
            captured = {}

            def _fake_runner(payload):
                captured.update(payload)
                return {
                    "unit_id": "U01",
                    "verdict": "PASS",
                    "recommended_index": 1,
                    "overall_score": 28,
                    "summary_reason": "候选 1 完整复刻 16:9 原片构图与打光。",
                    "remedy_plan": None,
                    "candidates": [
                        {
                            "index": i,
                            "score": 28,
                            "pros": ["16:9构图准确"],
                            "cons": ["无明显瑕疵"],
                            "reason": "人物数量、站位、光影与原片一致且无黑边。",
                        }
                        for i in range(1, 5)
                    ],
                }

            adapter = CodexSolQcAdapter(runner=_fake_runner)
            review = adapter.review(
                "U01",
                project_dir=root,
                prompt_path=pfile,
                ref_paths=[ref],
                candidate_paths=cands,
                characters=["张三"],
                expected_count=1,
                aspect_ratio="16:9",
                remake_profile="historical_16x9",
            )
            self.assertEqual(review["verdict"], "PASS")
            self.assertIn("historical_16x9", captured["prompt"])


if __name__ == "__main__":
    unittest.main()
