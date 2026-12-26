from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

_WORKSPACE = Path(__file__).resolve().parents[3]
_TOOLS = _WORKSPACE / "tools"
for _p in (str(_WORKSPACE), str(_TOOLS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ext_collab.adapters.base import AdapterResponse, SessionHandle, new_run_id
from ext_collab.board_render import render_native_qc_image
from ext_collab.common import resolve_episode_paths, write_json_atomic
from ext_collab.ext_bridge import build_parser
from ext_collab.p2_ops import run_p2_qc


class P2NativeQcTests(unittest.TestCase):
    def test_render_native_qc_image_preserves_full_resolution_and_outer_border(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "cand_1376x768.png"
            im = Image.new("RGB", (1376, 768), (40, 60, 90))
            draw = ImageDraw.Draw(im)
            # Draw 4px white left & bottom border defect that inset badge must never overwrite
            draw.rectangle([0, 0, 3, 767], fill=(255, 255, 255))
            draw.rectangle([0, 764, 1375, 767], fill=(255, 255, 255))
            im.save(src, format="PNG")

            out = root / "cand_2.jpg"
            meta = render_native_qc_image(src, out, badge="#2")
            self.assertEqual((meta["width"], meta["height"]), (1376, 768))
            self.assertEqual(meta["badge"], "#2")
            self.assertEqual(meta["quality"], 95)

            with Image.open(out) as rendered:
                self.assertEqual(rendered.format, "JPEG")
                self.assertEqual(rendered.size, (1376, 768))
                # Outer left border pixel (1, 10) must stay white (badge starts inset >= 14px)
                r, g, b = rendered.getpixel((1, 10))
                self.assertGreater(min(r, g, b), 240)
                # Inset badge interior around (26, 26) should contain bright yellow fill
                br, bg, bb = rendered.getpixel((26, 26))
                self.assertGreater(br, 200)
                self.assertGreater(bg, 160)
                self.assertLess(bb, 90)

            # Tiny synthetic fixture must not crash or overflow
            tiny_src = root / "tiny.png"
            Image.new("RGB", (40, 24), (20, 40, 60)).save(tiny_src)
            tiny_out = root / "tiny.jpg"
            tiny_meta = render_native_qc_image(tiny_src, tiny_out, badge="#1")
            self.assertEqual((tiny_meta["width"], tiny_meta["height"]), (40, 24))
            self.assertIsNone(tiny_meta["badge"])

    def _build_two_segment_fixture(self, root: Path):
        paths = resolve_episode_paths(project_dir=root, episode="第01集")
        batch_dir = paths.batches_dir / "批次01"
        flow_dir = batch_dir / "_flow_work"

        # Shared Stage A master assets
        scene_ref = paths.project_dir / "场景参考" / "场景01_书房_母图.png"
        char_ref = paths.delivery_dir / "人物" / "角色01_肖像.png"
        clean_s1_f = paths.analysis_dir / "ref_clean_frames" / "seg01_first_净参考.png"
        clean_s1_l = paths.analysis_dir / "ref_clean_frames" / "seg01_last_净参考.png"
        clean_s2_f = paths.analysis_dir / "ref_clean_frames" / "seg02_first_净参考.png"
        for p, col in (
            (scene_ref, (30, 50, 70)),
            (char_ref, (70, 50, 30)),
            (clean_s1_f, (40, 80, 40)),
            (clean_s1_l, (50, 90, 50)),
            (clean_s2_f, (60, 100, 60)),
        ):
            p.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (240, 136), col).save(p, format="PNG")

        units = [
            ("segment_01_镜头01_首帧", "segment_01", clean_s1_f),
            ("segment_01_镜头01_尾帧", "segment_01", clean_s1_l),
            ("segment_02_镜头01_首帧", "segment_02", clean_s2_f),
        ]
        jobs = []
        flow_jobs = {}
        for uid, seg_key, clean_p in units:
            cands = []
            for idx in (1, 2):
                cp = flow_dir / "outputs" / uid / f"cand_{idx}.png"
                cp.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (320, 180), (20 * idx, 80, 120)).save(cp, format="PNG")
                cands.append({"index": idx, "local_path": str(cp)})
            jobs.append({
                "unit_id": uid,
                "segment_key": seg_key,
                "scene": "场景01",
                "continuity_group": "ms_01",
                "image_prompt": "1) Subject ... 2) Scene ... 3) Framing ... 4) Lighting ... 5) Texture ...",
                "image_refs": [str(clean_p), str(scene_ref), str(char_ref)],
            })
            flow_jobs[uid] = {"status": "DONE", "candidates": cands}

        write_json_atomic(batch_dir / "jobs.json", {"batch_id": "批次01", "episode": "第01集", "jobs": jobs})
        write_json_atomic(flow_dir / "flow_image_state.json", {"jobs": flow_jobs})
        return paths

    def _make_stub_adapter(self, max_history_image_bytes: int = 8 * 1024 * 1024):
        captured = []
        replies = [
            {
                "units": [
                    {
                        "unit_id": "segment_01_镜头01_首帧",
                        "pick_index": 1,
                        "verdict": "PASS",
                        "reason": "首帧中景红袍角色站姿稳健，书房暖光层次清晰且无多余水印。",
                    },
                    {
                        "unit_id": "segment_01_镜头01_尾帧",
                        "pick_index": 2,
                        "verdict": "PASS",
                        "reason": "尾帧近景眼神朝向衔接自然，服饰领口纹理与首帧完全一致。",
                    },
                ]
            },
            {
                "units": [
                    {
                        "unit_id": "segment_02_镜头01_首帧",
                        "pick_index": 1,
                        "verdict": "PASS",
                        "reason": "第二段侧身中景人物骨相与书架背景透视准确，边缘干净无白边。",
                    }
                ]
            },
            {
                "schema_version": "4.9",
                "batch_id": "批次01",
                "round": 1,
                "scene": "ms_01",
                "mode": "scene_continuity_review",
                "continuity_status": "PASS",
                "continuity_summary": "跨两段人物面部骨相、服饰颜色与书房光影方向一致。",
                "overrides": {},
            },
        ]

        class _StubOpenAI:
            backend_id = "openai_api"

            def __init__(self, qc_model=None):
                self.qc_model = qc_model
                self.max_history_image_bytes = max_history_image_bytes

            def run(self, req, session=None):
                captured.append((req, session))
                idx = len(captured)
                return AdapterResponse(
                    "",
                    [replies.pop(0)],
                    "openai_api",
                    new_run_id(),
                    {},
                    SessionHandle("openai_api", "openai_session:s1", idx, idx, "gpt-6.3-astra"),
                    "gpt-6.3-astra",
                )

            def close(self):
                pass

        return _StubOpenAI, captured

    def test_native_mode_sends_full_res_jpegs_and_deduplicates_shared_refs_in_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._build_two_segment_fixture(Path(tmp))
            stub_cls, captured = self._make_stub_adapter(max_history_image_bytes=8 * 1024 * 1024)
            with patch("ext_collab.adapters.openai_api_adapter.OpenAIApiAdapter", stub_cls):
                res = run_p2_qc(
                    paths,
                    batch="批次01",
                    round_num=1,
                    qc_backend="openai_api",
                    board_mode="native",
                    handoff_only=True,
                )
            self.assertTrue(res["passed"], res)
            self.assertEqual(res["board_mode"], "native")
            self.assertEqual(len(captured), 3)

            # Turn 1 (segment_01, 2 units): 2 shared refs (deduped once) + 2 clean refs + 4 candidates = 8 native JPEGs
            req1, sess1 = captured[0]
            self.assertIsNone(sess1)
            self.assertEqual(len(req1.attachments), 8)
            self.assertTrue(all(Path(p).suffix.lower() == ".jpg" for p in req1.attachments))
            for cand_path in req1.attachments[4:]:
                with Image.open(cand_path) as im:
                    self.assertEqual(im.size, (320, 180))
            self.assertIn('"board_mode": "native"', req1.prompt_text)
            self.assertNotIn('"reused_session_refs"', req1.prompt_text)

            # Turn 2 (segment_02, 1 unit): 2 shared refs reused from Turn 1 -> only 1 clean ref + 2 candidates = 3 JPEGs!
            req2, sess2 = captured[1]
            self.assertIsNotNone(sess2)
            self.assertEqual(len(req2.attachments), 3)
            self.assertTrue(all(Path(p).suffix.lower() == ".jpg" for p in req2.attachments))
            self.assertIn('"reused_session_refs"', req2.prompt_text)
            self.assertIn('"reused_from_turn": 1', req2.prompt_text)

    def test_native_mode_reuploads_refs_when_history_budget_exhausted(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._build_two_segment_fixture(Path(tmp))
            # Tiny 100-byte history budget forces Turn 2 to re-attach shared refs safely
            stub_cls, captured = self._make_stub_adapter(max_history_image_bytes=100)
            with patch("ext_collab.adapters.openai_api_adapter.OpenAIApiAdapter", stub_cls):
                res = run_p2_qc(
                    paths,
                    batch="批次01",
                    round_num=1,
                    qc_backend="openai_api",
                    board_mode="native",
                    handoff_only=True,
                )
            self.assertTrue(res["passed"], res)
            req2, _ = captured[1]
            # 3 refs (clean + scene + char) + 2 candidates = 5 JPEGs (no unsafe reuse)
            self.assertEqual(len(req2.attachments), 5)
            self.assertNotIn('"reused_session_refs"', req2.prompt_text)

    def test_board_mode_preserves_legacy_comparison_board_pngs(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._build_two_segment_fixture(Path(tmp))
            stub_cls, captured = self._make_stub_adapter()
            with patch("ext_collab.adapters.openai_api_adapter.OpenAIApiAdapter", stub_cls):
                res = run_p2_qc(
                    paths,
                    batch="批次01",
                    round_num=1,
                    qc_backend="openai_api",
                    board_mode="board",
                    handoff_only=True,
                )
            self.assertTrue(res["passed"], res)
            self.assertEqual(res["board_mode"], "board")
            req1, _ = captured[0]
            self.assertEqual(len(req1.attachments), 2)
            self.assertTrue(all(Path(p).suffix.lower() == ".png" for p in req1.attachments))
            for bp in req1.attachments:
                with Image.open(bp) as im:
                    self.assertEqual(im.size, (1920, 1040))

    def test_native_mode_falls_back_to_board_for_terminal_flow_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = resolve_episode_paths(project_dir=root, episode="第01集")
            batch_dir = paths.batches_dir / "批次01"
            flow_dir = batch_dir / "_flow_work"
            uid = "segment_01_镜头01_首帧"
            write_json_atomic(batch_dir / "jobs.json", {
                "batch_id": "批次01",
                "episode": "第01集",
                "jobs": [{"unit_id": uid, "segment_key": "segment_01", "scene": "场景01", "image_refs": []}],
            })
            write_json_atomic(flow_dir / "flow_image_state.json", {
                "jobs": {uid: {"status": "CONTENT_POLICY", "exit_code": 47, "candidates": []}},
            })

            captured = []

            class _StubOpenAI:
                backend_id = "openai_api"

                def __init__(self, qc_model=None):
                    self.max_history_image_bytes = 8 * 1024 * 1024

                def run(self, req, session=None):
                    captured.append(req)
                    payload = {
                        "units": [{
                            "unit_id": uid,
                            "pick_index": None,
                            "verdict": "FALLBACK_REQUIRED",
                            "reason": "Flow 触发内容审核终态阻断（exit 47）且无有效成图，需移交救急通道。",
                        }]
                    }
                    return AdapterResponse(
                        "", [payload], "openai_api", new_run_id(), {},
                        SessionHandle("openai_api", "openai_session:s1", 1, 1, "gpt-6.3-astra"),
                        "gpt-6.3-astra",
                    )

                def close(self):
                    pass

            with patch("ext_collab.adapters.openai_api_adapter.OpenAIApiAdapter", _StubOpenAI):
                res = run_p2_qc(paths, batch="批次01", round_num=1, qc_backend="openai_api", board_mode="native", handoff_only=True)
            self.assertTrue(res["passed"], res)
            self.assertEqual(len(captured), 1)
            self.assertEqual(len(captured[0].attachments), 1)
            self.assertEqual(Path(captured[0].attachments[0]).suffix.lower(), ".png")
            self.assertIn('"role": "fallback_board"', captured[0].prompt_text)

    def test_cli_run_p2_qc_board_mode_default_and_override(self):
        parser = build_parser()
        args_default = parser.parse_args(["run-p2-qc", "--episode-dir", "ep", "--batch", "批次01"])
        self.assertEqual(args_default.board_mode, "native")
        args_board = parser.parse_args(["run-p2-qc", "--episode-dir", "ep", "--batch", "批次01", "--board-mode", "board"])
        self.assertEqual(args_board.board_mode, "board")
        with tempfile.TemporaryDirectory() as tmp:
            paths = resolve_episode_paths(project_dir=Path(tmp), episode="第01集")
            with self.assertRaises(ValueError):
                run_p2_qc(paths, batch="批次01", board_mode="invalid")
            with self.assertRaises(ValueError):
                run_p2_qc(paths, batch="批次01", qc_backend="gemini_relay")


if __name__ == "__main__":
    unittest.main()
