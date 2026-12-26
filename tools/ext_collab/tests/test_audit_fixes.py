from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from PIL import Image

TOOLS = Path(__file__).resolve().parents[2]
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from ext_collab.adapters.base import AdapterErrorCode, AdapterStopError, extract_json_blocks
from ext_collab.adapters.openai_api_adapter import OpenAIApiAdapter
from ext_collab.autopilot_state import Checkpoint
from ext_collab.board_render import render_p1_audit_boards, render_p2_qc_board, save_png_atomic
from ext_collab.common import read_json, resolve_episode_paths, scan_episode_state, write_json_atomic
from ext_collab.tests._episode_fixture import W2_FILES, PROMPT, SPEC, UID, fixture
from ext_collab.ext_desk import Desk, DeskOptions, create_desk_server
from ext_collab.p1_lint import build_scene_master_index, lint_episode_p1, resolve_frame_named_chars
from ext_collab.p1_pack import pack_w2
from ext_collab.p1_sources import clean_frame_sources, cut_ranges
from ext_collab.p1_w4 import (
    _assemble_manifest,
    _build_dialogue_rows,
    _build_scene_lookup,
    _render_director_script_md,
    _render_video_prompts_md,
    build_p1_w4,
)
from ext_collab.p2_ops import apply_p2_qc, run_p2_qc
from ext_collab.p2_pack import _build_ref_items, detect_flow_work_dir, pack_p2_qc
from ext_collab.p2_validate import validate_remedy_fields


class AuditFixRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    # --- 1. p1_lint & p1_candidate & p1_repair ---

    def test_p1_lint_full_coverage_visual_spec_slots_and_scene_binding(self):
        paths, docs, shard = fixture(self.tmp / "p1_lint_ep")
        bible, cast, stage = (docs[n] for n in W2_FILES)
        scene_a = "场景参考/场景01_书房_母图.png"
        scene_b = "场景参考/场景02_茶楼_母图.png"
        bible["scenes"] = [
            {"scene_id": "场景01", "scene_name": "书房", "master_ref": scene_a},
            {"scene_id": "场景02", "scene_name": "茶楼", "master_ref": scene_b},
        ]
        cast["scenes"] = {
            "场景01_书房": {"scene_id": "场景01", "scene_name": "书房", "master_path": scene_a},
            "场景02_茶楼": {"scene_id": "场景02", "scene_name": "茶楼", "master_path": scene_b},
        }
        bible["micro_scenes"] = [
            {"micro_scene_id": "ms_01", "segments": ["segment_01"]},
            {"micro_scene_id": "ms_02", "segments": ["segment_02"]},
        ]
        bible["segments"] = [
            {"segment": "segment_01", "shot_ids": ["shot_01"], "start_sec": 0, "end_sec": 2, "need_tail_frame": False, "scene": "场景01_书房"},
            {"segment": "segment_02", "shot_ids": ["shot_02"], "start_sec": 2, "end_sec": 4, "need_tail_frame": False, "scene": "茶楼"},
        ]
        for name, doc in zip(W2_FILES, (bible, cast, stage)):
            write_json_atomic(paths.work_dir / name, doc)
        shard["segments"][0]["scene"] = "书房"
        write_json_atomic(paths.work_dir / "scene_prompts_s01.json", shard)

        # Partial lint succeeds when existing ms_01 is valid
        partial = lint_episode_p1(paths, allow_partial=True)
        self.assertTrue(partial["passed"], partial)
        self.assertFalse(partial["complete"])
        self.assertEqual(partial["missing_micro_scenes"], ["ms_02"])
        self.assertEqual(partial["missing_segments"], ["segment_02"])

        # Full lint catches missing ms_02 / segment_02
        full = lint_episode_p1(paths, allow_partial=False)
        self.assertFalse(full["passed"])
        codes = {item["code"] for item in full["issues"]}
        self.assertIn("MISSING_MICRO_SCENES_COVERAGE", codes)
        self.assertIn("MISSING_SEGMENTS_COVERAGE", codes)

        # Cross-scene Image 2 swap, visual_spec mismatch, unordered 5 slots, bad dialogue item
        bad_shard = copy.deepcopy(shard)
        seg = bad_shard["segments"][0]
        seg["image_refs"][1] = scene_b
        seg["visual_spec"]["exact_person_count"] = 2
        seg["image_prompt"] = (
            "1) Reference Mapping: wide. 3) Subjects: empty room. "
            "2) Camera: locked eye level. 4) Spatial Layers: stone wall. 5) Lighting: cool natural light, zero watermarks."
        )
        seg["dialogue_lines"] = ["not-a-dict", {"speaker": "甲", "tts_routing": 123}]
        write_json_atomic(paths.work_dir / "scene_prompts_s01.json", bad_shard)

        res = lint_episode_p1(paths, allow_partial=True)
        err_codes = {item["code"] for item in res["issues"] if item["level"] == "ERROR"}
        self.assertIn("IMAGE2_SCENE_MISMATCH", err_codes)
        self.assertIn("VISUAL_SPEC_PERSON_COUNT_MISMATCH", err_codes)
        self.assertIn("UNORDERED_5_SLOTS", err_codes)
        self.assertIn("INVALID_DIALOGUE_ITEM", err_codes)
        self.assertIn("INVALID_TTS_ROUTING", err_codes)

        # Ambiguous scene alias detection
        amb_cast = {"scenes": {
            "场景01_大厅": {"scene_id": "场景01", "scene_name": "大厅", "master_path": scene_a},
            "场景02_大厅": {"scene_id": "场景02", "scene_name": "大厅", "master_path": scene_b},
        }}
        idx, amb = build_scene_master_index(amb_cast, {})
        self.assertIn("大厅", amb)
        self.assertNotIn("大厅", idx)
        self.assertEqual(idx["场景01_大厅"], scene_a)
        self.assertEqual(idx["场景02_大厅"], scene_b)




    # --- 2. ext_autopilot ---



    # --- 3. p1_pack, p1_sources, p1_w4 ---

    def test_pack_w2_requires_all_three_files_to_skip(self):
        paths, docs, _ = fixture(self.tmp / "pack_w2_ep")
        write_json_atomic(paths.work_dir / W2_FILES[0], docs[W2_FILES[0]])
        write_json_atomic(paths.work_dir / W2_FILES[1], docs[W2_FILES[1]])
        # Missing stage_a_prompts.json -> must NOT skip
        res = pack_w2(paths, force=False)
        self.assertFalse(res.get("skipped", False))
        # Once stage_a_prompts.json exists -> skips
        write_json_atomic(paths.work_dir / W2_FILES[2], docs[W2_FILES[2]])
        res2 = pack_w2(paths, force=False)
        self.assertTrue(res2.get("skipped"))

    def test_p1_sources_rejects_oob_shot_and_invalid_cuts(self):
        ref_dir = self.tmp / "refs"
        ref_dir.mkdir()
        (ref_dir / "seg_01_shot_01_first_净参考.jpg").write_bytes(b"ok1")
        (ref_dir / "seg_01_shot_99_first_净参考.jpg").write_bytes(b"oob")
        preferred, aliases = clean_frame_sources(
            ref_dir, segments=[{"segment": "segment_01", "shot_ids": ["shot_01"]}],
        )
        self.assertEqual([p.name for p in preferred], ["seg_01_shot_01_first_净参考.jpg"])
        self.assertEqual([p.name for p in aliases], ["seg_01_shot_01_first_净参考.jpg"])

        # Non-contiguous duplicate segment
        with self.assertRaisesRegex(ValueError, "非连续重复段号"):
            cut_ranges([
                {"segment": "segment_01", "start_sec": "0", "end_sec": "2"},
                {"segment": "segment_02", "start_sec": "2", "end_sec": "4"},
                {"segment": "segment_01", "start_sec": "4", "end_sec": "6"},
            ])
        # Internal overlap
        with self.assertRaisesRegex(ValueError, "重叠"):
            cut_ranges([
                {"segment": "segment_01", "start_sec": "0", "end_sec": "3"},
                {"segment": "segment_01", "start_sec": "2", "end_sec": "5"},
            ])
        # Internal gap
        with self.assertRaisesRegex(ValueError, "断档"):
            cut_ranges([
                {"segment": "segment_01", "start_sec": "0", "end_sec": "2"},
                {"segment": "segment_01", "start_sec": "4", "end_sec": "6"},
            ])

    def test_p1_w4_nonzero_start_scene_aliases_rename_voice_and_guards(self):
        paths, docs, shard = fixture(self.tmp / "w4_fixes")
        (paths.work_dir / "待生图帧清单.json").unlink()
        bible, cast, stage = copy.deepcopy(docs[W2_FILES[0]]), copy.deepcopy(docs[W2_FILES[1]]), copy.deepcopy(docs[W2_FILES[2]])

        # Non-zero start (Ep02 style 360-365s) + scene prefix variation + original_name dialogue
        scene_path = "场景参考/场景06_茶楼_母图.png"
        bible["scenes"] = [{"scene_id": "场景06", "scene_name": "茶楼", "master_ref": scene_path}]
        cast["scenes"] = {"场景06_茶楼": {"scene_id": "场景06", "scene_name": "茶楼", "master_path": scene_path}}
        bible["characters"] = [{
            "role_id": "角色01", "original_name": "老李", "new_name": "沈默",
            "voice_ref_speech": "分集/第01集/声线/角色01_沈默_说话.wav",
        }]
        bible["segments"][0].update(start_sec=360.0, end_sec=365.0, scene="场景06_茶楼")
        shard = copy.deepcopy(shard)
        shard["segments"][0].update(
            start_sec=360.0, end_sec=365.0, scene="SC06_茶楼",
            dialogue_lines=[{"speaker": "老李", "role_id": "", "text": "快走", "start_sec": 360.5, "end_sec": 362.0}],
        )
        ordered = [(bible["segments"][0], shard["segments"][0], "ms_01")]
        scene_lookup = _build_scene_lookup(bible, cast)
        self.assertEqual(scene_lookup["茶楼"], scene_path)
        self.assertEqual(scene_lookup["场景06_茶楼"], scene_path)

        vp_md = _render_video_prompts_md(paths, bible, cast, ordered)
        ds_md = _render_director_script_md(paths, bible, cast, ordered, {})
        self.assertIn("正片 360.000–365.000 秒", vp_md)
        self.assertNotIn("正片 0.000–", vp_md)
        self.assertIn("正片 360.000–365.000 秒", ds_md)
        self.assertNotIn("正片 0.000–", ds_md)

        char_lookup = {"角色01": {"full_key": "角色01_沈默", "voice_ref_speech": "分集/第01集/声线/角色01_沈默_说话.wav"},
                       "沈默": {"full_key": "角色01_沈默", "voice_ref_speech": "分集/第01集/声线/角色01_沈默_说话.wav"}}
        d_rows = _build_dialogue_rows(ordered, char_lookup, rename_map={"老李": "沈默"})
        self.assertEqual(d_rows[0][1], "角色01_沈默")
        self.assertEqual(d_rows[0][2], "角色01_沈默_说话.wav")

        # Negative / inverted dialogue timestamp rejected
        bad_ordered = copy.deepcopy(ordered)
        bad_ordered[0][1]["dialogue_lines"][0]["end_sec"] = 359.0
        with self.assertRaisesRegex(ValueError, "时间区间非法"):
            _build_dialogue_rows(bad_ordered, char_lookup)

        # Ambiguous scene alias must NOT be resurrected by prefix stripping in _build_scene_lookup
        amb_style = {"scenes": {
            "SC01_大厅": {"scene_name": "大厅", "master_path": "场景参考/A_母图.png"},
            "宴会厅": {"scene_name": "大厅", "master_path": "场景参考/B_母图.png"},
        }}
        amb_lookup = _build_scene_lookup({}, amb_style)
        self.assertNotIn("大厅", amb_lookup)
        self.assertEqual(amb_lookup["SC01_大厅"], "场景参考/A_母图.png")
        self.assertEqual(amb_lookup["宴会厅"], "场景参考/B_母图.png")

        # Duplicate unit_id rejected in manifest
        dup_stage = {"units": [stage["units"][0], stage["units"][0]]}
        with self.assertRaisesRegex(ValueError, "重复 unit_id"):
            _assemble_manifest(paths, bible, cast, dup_stage, ordered, char_lookup, scene_lookup)

        # build_p1_w4 without --force protects non-manifest deliverables & fails when shots_json missing
        (paths.work_dir / "cuts.csv").write_text("segment,start_sec,end_sec\nsegment_01,360,365\n", encoding="utf-8")
        for name, doc in zip(W2_FILES, (bible, cast, stage)):
            write_json_atomic(paths.work_dir / name, doc)
        write_json_atomic(paths.work_dir / "scene_prompts_s01.json", shard)
        pre_vp = paths.delivery_dir / "第01集_视频提示词.md"
        pre_vp.parent.mkdir(parents=True, exist_ok=True)
        pre_vp.write_text("KEEP ME", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "W4 交付物已存在"):
            build_p1_w4(paths, force=False, run_verify_cuts=False)
        self.assertEqual(pre_vp.read_text(encoding="utf-8"), "KEEP ME")

        (paths.analysis_dir / "物理切点清单.json").unlink()
        with self.assertRaisesRegex(ValueError, "缺少 verify-cuts 必需输入"):
            build_p1_w4(paths, force=True, run_verify_cuts=True)

    # --- 4. common.py & board_render.py ---

    def test_common_episode_traversal_and_corrupt_json_scan(self):
        with self.assertRaises(ValueError):
            resolve_episode_paths(project_dir=self.tmp, episode="../other")
        with self.assertRaises(ValueError):
            resolve_episode_paths(project_dir=self.tmp, episode=str(self.tmp / "abs"))
        with self.assertRaises(ValueError):
            resolve_episode_paths(project_dir=self.tmp, episode="a/b")

        paths = resolve_episode_paths(project_dir=self.tmp / "scan_proj", episode="第02集")
        paths.work_dir.mkdir(parents=True)
        bad = paths.work_dir / "episode_director_bible.json"
        bad.write_text("{broken", encoding="utf-8")
        self.assertEqual(read_json(bad, {"fallback": True}, tolerate_decode_error=True), {"fallback": True})
        state = scan_episode_state(paths)
        self.assertIn("next_stage", state)
        self.assertTrue(any("episode_director_bible.json" in p for p in state["invalid_json_files"]))

    def test_board_render_strict_errors_windows_retry_and_candidate_cap(self):
        out_dir = self.tmp / "boards"
        with self.assertRaisesRegex(ValueError, "missing path"):
            render_p1_audit_boards([{"label": "u1", "path": None}], out_dir, "t", strict=True)
        bad_img = self.tmp / "corrupt.png"
        bad_img.write_bytes(b"not-a-png")
        with self.assertRaisesRegex(ValueError, "unreadable"):
            render_p1_audit_boards([{"label": "u1", "path": str(bad_img)}], out_dir, "t", strict=True)

        # Windows sharing violation retry on save_png_atomic
        real_replace = os.replace
        calls = {"n": 0}

        def flaky_replace(src, dst):
            calls["n"] += 1
            if calls["n"] < 3:
                exc = PermissionError("locked")
                exc.winerror = 32
                raise exc
            return real_replace(src, dst)

        with patch("ext_collab.board_render.os.replace", side_effect=flaky_replace), patch("ext_collab.board_render.time.sleep"):
            save_png_atomic(Image.new("RGB", (8, 8), "blue"), out_dir / "ok.png")
        self.assertEqual(calls["n"], 3)
        self.assertTrue((out_dir / "ok.png").is_file())

        # >4 valid candidates rejected in render_p2_qc_board
        cands = []
        for idx in range(1, 6):
            p = self.tmp / f"c{idx}.png"
            Image.new("RGB", (16, 9), "navy").save(p)
            cands.append({"index": idx, "path": str(p)})
        with self.assertRaisesRegex(ValueError, "at most 4"):
            render_p2_qc_board(
                unit_id="u1", batch_id="批次01", round_num=1, page_index=1, total_pages=1,
                ref_items=[], candidate_items=cands, out_path=out_dir / "p2.png",
            )

    # --- 5. p2_ops, p2_pack, p2_validate ---

    def test_p2_round2_guards_remedy_refs_and_5slot_validation(self):
        paths = resolve_episode_paths(project_dir=self.tmp / "p2_proj", episode="第01集")
        batch_dir = paths.batches_dir / "批次01"
        r1_flow = batch_dir / "_flow_work"
        r1_flow.mkdir(parents=True)
        write_json_atomic(r1_flow / "flow_image_state.json", {"jobs": {}})
        # Round 2 detect_flow_work_dir must NEVER fall back to _flow_work
        self.assertEqual(detect_flow_work_dir(batch_dir, round_num=2), batch_dir / "_flow_work_remedy")

        # Round 2 REMEDY PASS with 0 candidates must fail with ROUND2_NO_VALID_CANDIDATES
        uid = "segment_01_镜头01_首帧"
        write_json_atomic(batch_dir / "jobs.json", {"jobs": [{
            "unit_id": uid, "image_prompt": PROMPT,
            "image_refs": ["ref1.png", "scene.png", "分集/第01集/人物/角色01_甲_主体.png"],
        }]})
        write_json_atomic(batch_dir / "remedy_jobs.json", [{"unit_id": uid}])
        write_json_atomic(batch_dir / "remedy_flow_jobs.json", {"jobs": [{
            "unit_id": uid, "image_prompt": PROMPT + " REMEDY_UPDATED", "remedy_reason": "重绘手部",
        }]})
        qc_dir = paths.handoff_dir / "p2_qc" / "批次01"
        write_json_atomic(qc_dir / "round2" / "page_01_review.json", {
            "batch_id": "批次01", "round": 2,
            "units": [{
                "unit_id": uid, "verdict": "PASS", "chosen_source": "REMEDY", "pick_index": 1,
                "reason": "木桌左侧自然冷光准确落在角色灰袍肩头，手部五指清晰自然。",
            }],
        })
        res = apply_p2_qc(paths, batch="批次01", round_num=2)
        self.assertFalse(res["passed"])
        self.assertTrue(any("ROUND2_NO_VALID_CANDIDATES" in e for e in res["errors"]), res["errors"])

        # Round 2 ref items keep 4 slots including character card (raw_refs[2]) + Round 1 initial
        refs = _build_ref_items(paths, batch_dir, {
            "unit_id": uid, "image_refs": ["ref1.png", "scene.png", "分集/第01集/人物/角色01_甲_主体.png"],
        }, uid, round_num=2)
        self.assertEqual(len(refs), 4)
        self.assertTrue(any("角色母图" in item["label"] for item in refs))
        self.assertTrue(any("INITIAL" in item["label"] for item in refs))

        # pack_p2_qc round 2 merges updated remedy prompt from remedy_flow_jobs.json
        packed = pack_p2_qc(paths, batch="批次01", round_num=2, force=True)
        inp = read_json(Path(packed["pages"][0]["input_json"]))
        self.assertIn("REMEDY_UPDATED", inp["units"][0]["current_image_prompt"])

        # Round 1 rerun clears stale round2_applied_at & historical terminal_fallback_units
        cand_img = r1_flow / "c1.png"
        Image.new("RGB", (16, 9), "gray").save(cand_img)
        write_json_atomic(r1_flow / "flow_image_state.json", {"jobs": {
            uid: {"status": "DONE", "candidates": [{"index": 1, "local_path": str(cand_img)}]},
        }})
        write_json_atomic(qc_dir / "p2_qc_state.json", {
            "round2_applied_at": "2026-01-01T00:00:00Z",
            "terminal_fallback_units": ["stale_old_unit"],
        })
        write_json_atomic(qc_dir / "round1" / "page_01_review.json", {
            "batch_id": "批次01", "round": 1,
            "units": [{
                "unit_id": uid, "verdict": "PASS", "pick_index": 1,
                "reason": "木桌左侧自然冷光准确落在角色灰袍肩头，构图贴合净参考帧。",
            }],
        })
        r1_res = apply_p2_qc(paths, batch="批次01", round_num=1)
        self.assertTrue(r1_res["passed"], r1_res)
        st = read_json(qc_dir / "p2_qc_state.json")
        self.assertIsNone(st["round2_applied_at"])
        self.assertEqual(st["terminal_fallback_units"], [])

        # p2_validate 5-slot order & non-empty slot body check
        unordered = validate_remedy_fields(
            uid, "prompt_fix",
            "1) Ref map wide. 3) Subjects solo. 2) Camera eye level. 4) Spatial stone. 5) Lighting cool, zero watermarks.",
        )
        self.assertTrue(any("REMEDY_PROMPT_UNORDERED_5_SLOTS" in e for e in unordered), unordered)
        empty_slot = validate_remedy_fields(
            uid, "prompt_fix",
            "1) Ref map wide. 2)   3) Subjects solo figure standing in room. 4) Spatial stone wall. 5) Lighting cool, zero watermarks.",
        )
        self.assertTrue(any("REMEDY_PROMPT_EMPTY_5_SLOTS" in e for e in empty_slot), empty_slot)

    def test_p2_continuity_fail_rejects_noop_reason_only_override(self):
        paths = resolve_episode_paths(project_dir=self.tmp / "p2_cont_fail", episode="第01集")
        batch_dir = paths.batches_dir / "批次01"
        flow_dir = batch_dir / "_flow_work"
        flow_dir.mkdir(parents=True)
        c1 = flow_dir / "u1_c1.png"
        c2 = flow_dir / "u1_c2.png"
        Image.new("RGB", (16, 9), "navy").save(c1)
        Image.new("RGB", (16, 9), "maroon").save(c2)
        uid = "segment_01_镜头01_首帧"
        write_json_atomic(batch_dir / "jobs.json", {"jobs": [{
            "unit_id": uid, "segment_key": "segment_01", "continuity_group": "scene_a",
            "image_prompt": PROMPT, "image_refs": [],
        }]})
        write_json_atomic(flow_dir / "flow_image_state.json", {"jobs": {
            uid: {"status": "DONE", "candidates": [
                {"index": 1, "local_path": str(c1)},
                {"index": 2, "local_path": str(c2)},
            ]},
        }})

        replies = [
            {"units": [{
                "unit_id": uid, "verdict": "PASS", "pick_index": 1,
                "reason": "木桌左侧冷光映在石墙边，单段构图清晰准确。",
            }]},
            {
                "schema_version": "4.9", "batch_id": "批次01", "round": 1, "scene": "scene_a",
                "mode": "scene_continuity_review", "continuity_status": "FAIL",
                "continuity_summary": "跨段色调漂移",
                "overrides": {uid: {"reason": "仅修改了理由文案，但没有降级也没有换选 pick_index"}},
            },
        ]

        class StubOpenAIAdapter:
            def __init__(self, model=None):
                self.model = model

            def run(self, req, session=None):
                from ext_collab.adapters.base import AdapterResponse, SessionHandle, new_run_id
                return AdapterResponse("", [replies.pop(0)], "openai_api", new_run_id(),
                                       session=SessionHandle("openai_api", "s", 1, 1, "gpt-6.3-astra"))

            def close(self):
                pass

        with patch("ext_collab.adapters.openai_api_adapter.OpenAIApiAdapter", StubOpenAIAdapter):
            with self.assertRaisesRegex(ValueError, "未对任何单元做出降级"):
                run_p2_qc(paths, batch="批次01", round_num=1, qc_backend="openai_api", audit_granularity="segment_then_scene")

    def test_p2_round2_continuity_strip_uses_initial_image_when_chosen_source_initial(self):
        paths = resolve_episode_paths(project_dir=self.tmp / "p2_r2_cont", episode="第01集")
        batch_dir = paths.batches_dir / "批次01"
        rem_flow = batch_dir / "_flow_work_remedy"
        rem_flow.mkdir(parents=True)
        uid = "segment_01_镜头01_首帧"
        rem_c1 = rem_flow / "rem_c1.png"
        init_img = batch_dir / uid / "初始.png"
        init_img.parent.mkdir(parents=True)
        Image.new("RGB", (16, 9), "red").save(rem_c1)
        Image.new("RGB", (16, 9), "blue").save(init_img)
        write_json_atomic(batch_dir / "jobs.json", {"jobs": [{
            "unit_id": uid, "segment_key": "segment_01", "continuity_group": "scene_a",
            "image_prompt": PROMPT, "image_refs": [],
        }]})
        write_json_atomic(batch_dir / "remedy_jobs.json", [{"unit_id": uid}])
        write_json_atomic(rem_flow / "flow_image_state.json", {"jobs": {
            f"{uid}_remedy1": {"status": "DONE", "candidates": [{"index": 1, "local_path": str(rem_c1)}]},
        }})

        captured_strip_items = []

        def spy_strip(items, out_dir, **kwargs):
            captured_strip_items.extend(items)
            p = Path(out_dir) / "strip_01.png"
            p.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (32, 18), "blue").save(p)
            return [{"file": str(p)}]

        replies = [
            {"units": [{
                "unit_id": uid, "verdict": "PASS", "chosen_source": "INITIAL", "pick_index": 1,
                "reason": "初选图蓝色长袍与书房左窗自然光更贴合原片构图。",
            }]},
            {
                "schema_version": "4.9", "batch_id": "批次01", "round": 2, "scene": "scene_a",
                "mode": "scene_continuity_review", "continuity_status": "PASS",
                "continuity_summary": "初选图与全场景光影和服饰一致。",
                "overrides": {},
            },
        ]

        class StubOpenAIAdapter:
            def __init__(self, model=None):
                self.model = model

            def run(self, req, session=None):
                from ext_collab.adapters.base import AdapterResponse, SessionHandle, new_run_id
                return AdapterResponse("", [replies.pop(0)], "openai_api", new_run_id(),
                                       session=SessionHandle("openai_api", "s", 1, 1, "gpt-6.3-astra"))

            def close(self):
                pass

        with patch("ext_collab.adapters.openai_api_adapter.OpenAIApiAdapter", StubOpenAIAdapter), \
             patch("ext_collab.board_render.render_scene_continuity_strip", side_effect=spy_strip):
            res = run_p2_qc(paths, batch="批次01", round_num=2, qc_backend="openai_api", audit_granularity="segment_then_scene")
        self.assertTrue(res["passed"], res)
        self.assertEqual(len(captured_strip_items), 1)
        self.assertEqual(Path(captured_strip_items[0]["path"]).resolve(), init_img.resolve())

    # --- 6. ext_desk & adapters ---

    def test_desk_w3_progress_counts_scopes_and_session_cors(self):
        paths, docs, _ = fixture(self.tmp / "desk_prog")
        bible = copy.deepcopy(docs[W2_FILES[0]])
        bible["micro_scenes"] = [{"micro_scene_id": f"ms_{i:02d}", "segments": [f"segment_{i:02d}"]} for i in range(1, 21)]
        write_json_atomic(paths.work_dir / W2_FILES[0], bible)
        cp = Checkpoint(paths.handoff_dir / "autopilot" / "checkpoint.json", str(paths.work_dir))
        cp.update("w2", status="COMPLETE")
        cp.update("w2_cuts", status="COMPLETE")
        for i in range(1, 7):
            cp.update(f"w3.ms_{i:02d}", status="COMPLETE")
        cp.update("w3.ms_06.c01of02", status="COMPLETE")
        cp.update("w3.ms_06.c02of02", status="COMPLETE")

        token = "A" * 40
        desk = Desk(paths, token, options=DeskOptions())
        st = desk.state()
        w3_tile = next(item for item in st["pipeline"] if item["id"] == "w3")
        self.assertEqual(w3_tile["detail"], "6/20 块")

        # HTTP /api/session & CORS for chrome-extension origin
        server = create_desk_server(desk, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        ext_origin = "chrome-extension://" + ("a" * 32)
        try:
            # Valid token -> 200 + ACAO
            req_ok = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/api/session",
                headers={"Origin": ext_origin, "X-Desk-Token": token},
            )
            with urllib.request.urlopen(req_ok, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), ext_origin)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])

            # Invalid token -> 403 + ACAO preserved so sidepanel can inspect 403
            req_bad = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/api/session",
                headers={"Origin": ext_origin, "X-Desk-Token": "B" * 40},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_bad, timeout=5)
            self.assertEqual(ctx.exception.code, 403)
            self.assertEqual(ctx.exception.headers.get("Access-Control-Allow-Origin"), ext_origin)
        finally:
            server.shutdown()
            server.server_close()

    def test_openai_sse_multiline_and_extract_json_blocks_inner_backticks(self):
        # Standard multi-line SSE data event
        multiline_lines = [
            'data: {"choices": [{"delta":',
            'data: {"content": "hello "}}]}',
            "",
            'data: {"choices": [{"delta": {"content": "world"}}]}',
            "",
            "data: [DONE]",
            "",
        ]
        parsed = OpenAIApiAdapter._parse_sse_lines(multiline_lines)
        self.assertEqual(parsed["choices"][0]["message"]["content"], "hello world")

        # Compact SSE without blank lines between events
        compact_lines = [
            'data: {"choices": [{"delta": {"content": "foo"}}]}',
            'data: {"choices": [{"delta": {"content": "bar"}}]}',
            "data: [DONE]",
        ]
        parsed2 = OpenAIApiAdapter._parse_sse_lines(compact_lines)
        self.assertEqual(parsed2["choices"][0]["message"]["content"], "foobar")

        # Truncated SSE without [DONE] or finish_reason must raise SUBMISSION_UNCERTAIN
        with self.assertRaises(AdapterStopError) as sse_ctx:
            OpenAIApiAdapter._parse_sse_lines([
                'data: {"choices": [{"delta": {"content": "{\\"units\\":[]}"}}]}',
                "",
            ])
        self.assertEqual(sse_ctx.exception.code, AdapterErrorCode.SUBMISSION_UNCERTAIN)

        # SSE with explicit finish_reason (even if proxy strips [DONE]) succeeds
        parsed_fr = OpenAIApiAdapter._parse_sse_lines([
            'data: {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}',
            "",
        ])
        self.assertEqual(parsed_fr["choices"][0]["message"]["content"], "ok")

        # extract_json_blocks handles triple backticks inside JSON strings cleanly
        fenced = '```json\n{\n  "notes": "code sample: ```python print(1)``` end",\n  "ok": true\n}\n```'
        blocks = extract_json_blocks(fenced, expected=1)
        self.assertEqual(blocks[0]["ok"], True)
        self.assertIn("```python", blocks[0]["notes"])

        # Outer stray text still rejected
        with self.assertRaises(AdapterStopError) as ctx:
            extract_json_blocks('stray text\n```json\n{"ok": true}\n```', expected=1)
        self.assertEqual(ctx.exception.code, AdapterErrorCode.JSON_EXTRACT_FAILED)


if __name__ == "__main__":
    unittest.main()
