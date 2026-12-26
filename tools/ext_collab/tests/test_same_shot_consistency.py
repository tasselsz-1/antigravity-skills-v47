"""Tests for same-shot / chained-frame consistency across P1 lint, W4 manifest, P2 autopilot, and P2 QC."""
from __future__ import annotations

import copy
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from PIL import Image

from ext_collab.common import resolve_episode_paths, sha256_file, write_json_atomic
from ext_collab.p1_lint import lint_episode_p1
from ext_collab.p1_w4 import _assemble_manifest
from ext_collab.p2_autopilot import P2Autopilot
from ext_collab.p2_ops import audit_chain_seam_integrity
from ext_collab.tests.test_audit_fixes import fixture as make_p1_fixture


def _png(path: Path, color=(40, 80, 120), size=(64, 112)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


class TestSameShotConsistency(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_p1_lint_allows_chained_anchor_and_catches_drift(self) -> None:
        paths, docs, shard = make_p1_fixture(self.tmp / "ep_lint")
        ep = paths.episode
        clean_rel = shard["segments"][0]["image_refs"][0]
        scene_a = shard["segments"][0]["image_refs"][1]
        char_main = f"分集/{ep}/人物/角色A_主体.png"
        char_portrait = f"分集/{ep}/人物/角色A_肖像.png"
        seg1_tail_rel = f"分集/{ep}/首尾及关键帧/segment_01_镜头01_尾帧.png"

        bible = copy.deepcopy(docs["episode_director_bible.json"])
        bible["micro_scenes"] = [{"micro_scene_id": "ms_01", "segments": ["segment_01", "segment_02"]}]
        bible["segments"][0].update(
            parent_shot_id="shot_06",
            chain_from_prev=False,
            lock_end_frame=True,
            handles_sec=0.445,
            need_tail_frame=True,
            characters=["角色A"],
        )
        if len(bible["segments"]) < 2:
            bible["segments"].append(copy.deepcopy(bible["segments"][0]))
        bible["segments"][1].update(
            segment="segment_02",
            parent_shot_id="shot_06",
            chain_from_prev=True,
            lock_end_frame=True,
            handles_sec=0.445,
            need_tail_frame=True,
            scene=bible["segments"][0].get("scene") or "书房",
            characters=["角色A"],
        )
        style_cast = copy.deepcopy(docs["style_and_cast.json"])
        style_cast["characters"] = [
            {
                "name": "角色A",
                "subject_path": char_main,
                "portrait_path": char_portrait,
            }
        ]
        write_json_atomic(paths.work_dir / "episode_director_bible.json", bible)
        write_json_atomic(paths.work_dir / "style_and_cast.json", style_cast)
        write_json_atomic(paths.work_dir / "stage_a_prompts.json", docs["stage_a_prompts.json"])

        prompt_ok = (
            "1) Reference Mapping: Use Image 1 framing and Image 2 anchor. "
            "2) Camera: locked tripod eye level. "
            "3) Subjects: single soldier standing quietly. "
            "4) Spatial Layers: wooden lattice doorway. "
            "5) Lighting & Style: cool natural light, clean crisp rendering, zero watermarks."
        )
        vspec_ok = {
            "camera_and_horizon": "eye level",
            "spatial_layers": {"foreground": "doorway"},
            "lighting_vector": "from left",
            "exact_person_count": 1,
            "subjects_inventory": ["角色A"],
        }
        scene_name = bible["segments"][0].get("scene") or "书房"
        seg1 = {
            "segment": "segment_01",
            "shot": "镜头01",
            "first_frame_unit_id": "segment_01_镜头01_首帧",
            "scene": scene_name,
            "parent_shot_id": "shot_06",
            "chain_from_prev": False,
            "lock_end_frame": True,
            "handles_sec": 0.445,
            "need_tail_frame": True,
            "exact_person_count": 1,
            "characters_in_shot": ["角色A"],
            "image_refs": [clean_rel, scene_a, char_main],
            "visual_spec": vspec_ok,
            "image_prompt": prompt_ok,
            "video_model": "Omni Flash 1.2",
            "video_assets": {"start_frame": f"分集/{ep}/首尾及关键帧/segment_01_镜头01_首帧.png", "end_frame": seg1_tail_rel},
            "video_prompt": "Static tripod shot, subtle breathing.",
            "tail_frame": {
                "unit_id": "segment_01_镜头01_尾帧",
                "exact_person_count": 1,
                "image_refs": [clean_rel, f"分集/{ep}/首尾及关键帧/segment_01_镜头01_首帧.png", char_main],
                "visual_spec": vspec_ok,
                "image_prompt": prompt_ok,
            },
        }
        seg2 = {
            "segment": "segment_02",
            "shot": "镜头01",
            "first_frame_unit_id": "segment_02_镜头01_首帧",
            "scene": scene_name,
            "parent_shot_id": "shot_06",
            "chain_from_prev": True,
            "reuse_prev_end": True,
            "lock_end_frame": True,
            "camera_anchor_unit_id": "segment_01_镜头01_尾帧",
            "handles_sec": 0.445,
            "need_tail_frame": True,
            "exact_person_count": 1,
            "characters_in_shot": ["角色A"],
            "image_refs": [clean_rel, seg1_tail_rel, char_main],
            "visual_spec": vspec_ok,
            "image_prompt": prompt_ok,
            "video_model": "Omni Flash 1.2",
            "video_assets": {"start_frame": f"分集/{ep}/首尾及关键帧/segment_02_镜头01_首帧.png", "end_frame": f"分集/{ep}/首尾及关键帧/segment_02_镜头01_尾帧.png"},
            "video_prompt": "Static tripod shot continuing seamlessly.",
            "tail_frame": {
                "unit_id": "segment_02_镜头01_尾帧",
                "exact_person_count": 1,
                "image_refs": [clean_rel, seg1_tail_rel, char_main],
                "visual_spec": vspec_ok,
                "image_prompt": prompt_ok,
            },
        }
        write_json_atomic(paths.work_dir / "scene_prompts_s01.json", {"micro_scene_id": "ms_01", "segments": [seg1, seg2]})

        res = lint_episode_p1(paths, allow_partial=False)
        self.assertTrue(res["passed"], res["issues"])
        self.assertEqual(res["error_count"], 0)

        # Now break: swap seg2 back to empty scene_a without reuse_prev_end/anchor AND swap char card to portrait AND remove seg1 tail
        bad_seg1 = copy.deepcopy(seg1)
        bad_seg1["need_tail_frame"] = False
        bad_seg1.pop("tail_frame")
        bad_seg2 = copy.deepcopy(seg2)
        bad_seg2["reuse_prev_end"] = False
        bad_seg2.pop("camera_anchor_unit_id")
        bad_seg2["image_refs"] = [clean_rel, scene_a, char_portrait]
        write_json_atomic(paths.work_dir / "scene_prompts_s01.json", {"micro_scene_id": "ms_01", "segments": [bad_seg1, bad_seg2]})

        bad_res = lint_episode_p1(paths, allow_partial=False)
        codes = {(i["level"], i["code"]) for i in bad_res["issues"]}
        self.assertIn(("ERROR", "CHAIN_PREV_MISSING_TAIL"), codes)
        self.assertIn(("WARN", "CHAIN_FIRST_NOT_LOCKED_TO_PREV_OR_ANCHOR"), codes)
        self.assertIn(("WARN", "SAME_SHOT_CHAR_REF_TIER_DRIFT"), codes)

    def test_p1_w4_assemble_manifest_propagates_reuse_and_star_anchor(self) -> None:
        paths, docs, clean_rel = make_p1_fixture(self.tmp / "ep_w4")
        ep = paths.episode
        scene_a = f"分集/{ep}/场景参考/场景01_大厅_母图.png"
        write_json_atomic(paths.analysis_dir / "shots_manifest.json", {
            "shots": [
                {"shot_id": "shot_06a", "parent_shot_id": "shot_06", "chain_from_prev": False},
                {"shot_id": "shot_06b", "parent_shot_id": "shot_06", "chain_from_prev": True},
            ]
        })
        b1 = {"segment": "segment_11", "shot_ids": ["shot_06a"], "scene": "场景01_大厅", "characters": []}
        b2 = {"segment": "segment_12", "shot_ids": ["shot_06b"], "scene": "场景01_大厅", "characters": []}
        s1 = {
            "segment": "segment_11",
            "shot": "镜头01",
            "first_frame_unit_id": "segment_11_镜头01_首帧",
            "scene": "场景01_大厅",
            "image_refs": [clean_rel, scene_a],
            "image_prompt": "Opening door.",
            "need_tail_frame": True,
            "tail_frame": {
                "unit_id": "segment_11_镜头01_尾帧",
                "is_camera_anchor": True,
                "image_refs": [clean_rel, f"分集/{ep}/首尾及关键帧/segment_11_镜头01_首帧.png"],
                "image_prompt": "Door fully open.",
            },
        }
        s2 = {
            "segment": "segment_12",
            "shot": "镜头01",
            "first_frame_unit_id": "segment_12_镜头01_首帧",
            "scene": "场景01_大厅",
            "image_refs": [clean_rel, scene_a],
            "image_prompt": "REUSE_PREV_FINAL_LAST_FRAME: reuse seg11 tail.",
            "need_tail_frame": True,
            "tail_frame": {
                "unit_id": "segment_12_镜头01_尾帧",
                "image_refs": [clean_rel, f"分集/{ep}/首尾及关键帧/segment_12_镜头01_首帧.png"],
                "image_prompt": "Head lifts.",
            },
        }
        manifest = _assemble_manifest(
            paths,
            docs["episode_director_bible.json"],
            docs["style_and_cast.json"],
            docs["stage_a_prompts.json"],
            [(b1, s1, "ms_01"), (b2, s2, "ms_01")],
            {},
            {"场景01_大厅": scene_a},
        )
        by_id = {u["unit_id"]: u for u in manifest["units"]}
        self.assertEqual(by_id["segment_11_镜头01_首帧"]["parent_shot_id"], "shot_06")
        self.assertEqual(by_id["segment_11_镜头01_首帧"]["camera_anchor_unit_id"], "segment_11_镜头01_尾帧")
        self.assertTrue(by_id["segment_12_镜头01_首帧"]["reuse_prev_end"])
        self.assertEqual(by_id["segment_12_镜头01_首帧"]["reuse_source_unit_id"], "segment_11_镜头01_尾帧")
        self.assertEqual(by_id["segment_12_镜头01_尾帧"]["camera_anchor_unit_id"], "segment_11_镜头01_尾帧")
        self.assertIn(f"分集/{ep}/首尾及关键帧/segment_11_镜头01_尾帧.png", by_id["segment_12_镜头01_首帧"]["depends_on"])
        self.assertIn(f"分集/{ep}/首尾及关键帧/segment_11_镜头01_尾帧.png", by_id["segment_12_镜头01_尾帧"]["depends_on"])

    def test_p2_autopilot_cross_wave_reuse_and_star_anchor_binding(self) -> None:
        project = self.tmp / "proj_ap"
        ep = "第04集"
        paths = resolve_episode_paths(project_dir=project, episode=ep)
        paths.batches_dir.mkdir(parents=True, exist_ok=True)
        paths.delivery_dir.mkdir(parents=True, exist_ok=True)

        clean_ref = _png(paths.analysis_dir / "ref_clean_frames" / "shot_06.png", (10, 20, 30))
        scene_master = _png(paths.delivery_dir / "场景参考" / "场景01_母图.png", (50, 50, 50))
        anchor_final = _png(paths.delivery_dir / "首尾及关键帧" / "segment_11_镜头01_尾帧.png", (123, 45, 67))

        # Batch 07 (Wave 3) has segment_12_首帧 (reuses Wave 4 segment_11_尾帧!)
        b07 = paths.batches_dir / "批次07"
        b07.mkdir(parents=True, exist_ok=True)
        (b07 / "segment_12_镜头01_首帧").mkdir(parents=True, exist_ok=True)
        (b07 / "segment_12_镜头01_首帧" / "完整提示词.txt").write_text("reuse seg11 tail", encoding="utf-8")
        write_json_atomic(b07 / "jobs.json", {
            "batch_id": "批次07",
            "wave": 3,
            "aspect_ratio": "9:16",
            "jobs": [{
                "unit": "segment_12_镜头01_首帧",
                "wave": 3,
                "prompt_file": "segment_12_镜头01_首帧/完整提示词.txt",
                "output_dir": "segment_12_镜头01_首帧",
                "image_refs": [str(clean_ref), str(scene_master)],
                "target_path": f"分集/{ep}/首尾及关键帧/segment_12_镜头01_首帧.png",
                "parent_shot_id": "shot_06",
                "chain_from_prev": True,
                "reuse_prev_end": True,
                "reuse_source_unit_id": "segment_11_镜头01_尾帧",
                "reuse_source_path": f"分集/{ep}/首尾及关键帧/segment_11_镜头01_尾帧.png",
                "camera_anchor_unit_id": "segment_11_镜头01_尾帧",
                "camera_anchor_path": f"分集/{ep}/首尾及关键帧/segment_11_镜头01_尾帧.png",
            }],
        })

        # Batch 16 (Wave 4) has segment_11_尾帧 (anchor) and segment_12_尾帧 (Star-Anchor edit)
        b16 = paths.batches_dir / "批次16"
        b16.mkdir(parents=True, exist_ok=True)
        for uid in ("segment_11_镜头01_尾帧", "segment_12_镜头01_尾帧"):
            (b16 / uid).mkdir(parents=True, exist_ok=True)
            (b16 / uid / "完整提示词.txt").write_text(f"prompt for {uid}", encoding="utf-8")
        write_json_atomic(b16 / "jobs.json", {
            "batch_id": "批次16",
            "wave": 4,
            "aspect_ratio": "9:16",
            "jobs": [
                {
                    "unit": "segment_11_镜头01_尾帧",
                    "wave": 4,
                    "prompt_file": "segment_11_镜头01_尾帧/完整提示词.txt",
                    "output_dir": "segment_11_镜头01_尾帧",
                    "image_refs": [str(clean_ref), str(scene_master)],
                    "target_path": f"分集/{ep}/首尾及关键帧/segment_11_镜头01_尾帧.png",
                    "parent_shot_id": "shot_06",
                    "camera_anchor_unit_id": "segment_11_镜头01_尾帧",
                    "camera_anchor_path": f"分集/{ep}/首尾及关键帧/segment_11_镜头01_尾帧.png",
                },
                {
                    "unit": "segment_12_镜头01_尾帧",
                    "wave": 4,
                    "prompt_file": "segment_12_镜头01_尾帧/完整提示词.txt",
                    "output_dir": "segment_12_镜头01_尾帧",
                    "image_refs": [str(clean_ref), str(scene_master)],
                    "target_path": f"分集/{ep}/首尾及关键帧/segment_12_镜头01_尾帧.png",
                    "parent_shot_id": "shot_06",
                    "camera_anchor_unit_id": "segment_11_镜头01_尾帧",
                    "camera_anchor_path": f"分集/{ep}/首尾及关键帧/segment_11_镜头01_尾帧.png",
                },
            ],
        })

        saved_calls = []

        def fake_batch_runner(*args):
            cmd = args[0]
            saved_calls.append(args)
            if cmd == "save-unit":
                uid = args[args.index("--unit") + 1]
                tool_png = Path(args[args.index("--tool-png") + 1])
                jobs_fp = Path(args[args.index("--jobs-file") + 1])
                out_dir = jobs_fp.parent / uid
                dst = out_dir / "初始.png"
                shutil.copyfile(tool_png, dst)
                write_json_atomic(out_dir / "result.json", {
                    "unit": uid,
                    "attempt": "初始",
                    "status": "OK",
                    "png": str(dst),
                    "png_sha256": sha256_file(dst),
                })
            elif cmd == "contact":
                bdir = Path(args[args.index("--batch-dir") + 1])
                _png(bdir / "审核图集.png", (200, 200, 200))

        ap = P2Autopilot(
            paths,
            batch_runner=fake_batch_runner,
            account_reader=lambda: {"account_1": {"status": "healthy"}},
        )
        self.addCleanup(ap.close)
        res = ap.ingest(source_path=paths.batches_dir, auto_generate=False)
        self.assertTrue(res["ok"], res)

        # Mark segment_11_尾帧 (Wave 4) as SAVED on disk, then tick():
        # 1) Wave 3 segment_12_首帧 MUST auto-reuse segment_11_尾帧 at 0 cost with exact SHA-256!
        # 2) Wave 4 segment_12_尾帧 MUST NOT deadlock on Wave 3 segment_12_首帧!
        with ap._edit() as data:
            data["units"]["segment_11_镜头01_尾帧"].update(status="SAVED", final_png_path=str(anchor_final))

        ap.tick()
        st = ap._read()
        u12s = st["units"]["segment_12_镜头01_首帧"]
        self.assertEqual(u12s["status"], "SAVED")
        self.assertEqual(u12s["reused_from_unit_id"], "segment_11_镜头01_尾帧")
        self.assertEqual(sha256_file(Path(u12s["final_png_path"])), sha256_file(anchor_final))

        # Verify Star-Anchor Image 2 dynamic replacement for segment_12_尾帧
        u12e = st["units"]["segment_12_镜头01_尾帧"]
        work_dir, _, _ = ap._prepare_flow_commands(u12e, st["config"])
        unit_jobs = (work_dir / "unit_jobs.json").read_text(encoding="utf-8")
        self.assertIn(str(anchor_final).replace("\\", "\\\\"), unit_jobs)
        self.assertNotIn(str(scene_master).replace("\\", "\\\\"), unit_jobs)

    def test_audit_chain_seam_integrity_detects_mismatch_and_passes_match(self) -> None:
        project = self.tmp / "proj_seam"
        ep = "第04集"
        paths = resolve_episode_paths(project_dir=project, episode=ep)
        tail_png = _png(paths.delivery_dir / "首尾及关键帧" / "segment_11_镜头01_尾帧.png", (11, 22, 33))
        start_png = _png(paths.delivery_dir / "首尾及关键帧" / "segment_12_镜头01_首帧.png", (99, 88, 77))

        manifest = {
            "schema_version": "4.9",
            "episode": ep,
            "units": [
                {
                    "unit_id": "segment_11_镜头01_尾帧",
                    "target_path": f"分集/{ep}/首尾及关键帧/segment_11_镜头01_尾帧.png",
                    "parent_shot_id": "shot_06",
                    "camera_anchor_unit_id": "segment_11_镜头01_尾帧",
                    "visible_characters": ["角色A"],
                    "image_refs": ["ref_clean_frames/a.png", "场景参考/s.png", "人物/角色A_主体.png"],
                },
                {
                    "unit_id": "segment_12_镜头01_首帧",
                    "target_path": f"分集/{ep}/首尾及关键帧/segment_12_镜头01_首帧.png",
                    "parent_shot_id": "shot_06",
                    "camera_anchor_unit_id": "segment_11_镜头01_尾帧",
                    "reuse_prev_end": True,
                    "reuse_source_unit_id": "segment_11_镜头01_尾帧",
                    "reuse_source_path": f"分集/{ep}/首尾及关键帧/segment_11_镜头01_尾帧.png",
                    "visible_characters": ["角色A"],
                    "image_refs": ["ref_clean_frames/b.png", "场景参考/s.png", "人物/角色A_肖像.png"],
                },
            ],
        }
        write_json_atomic(paths.work_dir / "待生图帧清单.json", manifest)

        bad = audit_chain_seam_integrity(paths)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["mismatches"], 1)
        codes = {i["code"] for i in bad["issues"]}
        self.assertIn("CHAIN_SEAM_HASH_MISMATCH", codes)
        self.assertIn("SAME_SHOT_CHAR_REF_TIER_DRIFT", codes)

        # Copy tail_png -> start_png so seam matches bit-for-bit
        shutil.copyfile(tail_png, start_png)
        good = audit_chain_seam_integrity(paths)
        self.assertTrue(good["ok"], good)
        self.assertEqual(good["mismatches"], 0)


if __name__ == "__main__":
    unittest.main()
