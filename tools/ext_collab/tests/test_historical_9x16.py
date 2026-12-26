"""Unit tests for historical_9x16, video_eye pure Gemini 4 guardrails, and gemini_video STDIO MCP."""

from __future__ import annotations


def setUpModule():
    from tools.ext_collab.tests._official_ledger_isolation import isolate_official_ledger

    isolate_official_ledger()

import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

_TOOLS_DIR = Path(__file__).resolve().parents[2]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from ext_collab.historical_9x16 import (  # noqa: E402
    _build_l3_micro_batches,
    _build_star_l3_batches,
    apply_window_and_split_long_shots,
    load_prompt_sections,
    run_l2_l3_star_cached,
)
from ext_collab.video_eye import (  # noqa: E402
    VideoEyeClient,
    VideoEyeGuardrailError,
    extract_usage_and_cost,
    normalize_model,
    normalize_offset,
    validate_stage_guardrails,
)


class _FakeFilesAPI:
    def __init__(self) -> None:
        self.uploads: list[dict] = []
        self.deletes: list[str] = []
        self._seq = 0

    def upload(self, file, config):
        self._seq += 1
        name = f"files/fake_{self._seq}"
        self.uploads.append({"name": name, "config": config})
        return SimpleNamespace(
            name=name,
            uri=f"https://generativelanguage.googleapis.com/v1beta/{name}",
            mime_type=config.get("mime_type", "video/mp4"),
            state="ACTIVE",
        )

    def get(self, name):
        return SimpleNamespace(
            name=name,
            uri=f"https://generativelanguage.googleapis.com/v1beta/{name}",
            mime_type="video/mp4",
            state="ACTIVE",
        )

    def delete(self, name):
        self.deletes.append(name)


class _FakeInteractionsAPI:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict] = []
        self.fail = fail

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("simulated inference error")
        return SimpleNamespace(
            id="inter_001",
            status="completed",
            output_text='{"overall_pass": true}',
            usage={
                "total_input_tokens": 10000,
                "total_cached_tokens": 2000,
                "total_output_tokens": 1000,
                "total_thought_tokens": 500,
                "total_tokens": 11500,
            },
        )


class TestHistorical9x16AndVideoEye(unittest.TestCase):
    def test_pure_gemini4_model_guard(self) -> None:
        self.assertEqual(normalize_model(None, stage="L1"), "gemini-4-neon")
        self.assertEqual(normalize_model(None, stage="L2"), "gemini-4-neon")
        self.assertEqual(normalize_model("gemini-4-hydrogen", stage="L1"), "gemini-4-hydrogen")
        self.assertEqual(normalize_model("gemini-4-neon", stage="L2"), "gemini-4-neon")
        self.assertEqual(normalize_model(None, stage="L3"), "gemini-4-neon")
        self.assertEqual(normalize_model(None, stage="L4-2"), "gemini-4-hydrogen")
        for blocked in ("gemini-2.5-pro", "gemini-2.5-flash", "gemini-3.8-flash", "models/gemini-3.8-flash", "gemini-3.5-flash"):
            with self.assertRaises(VideoEyeGuardrailError):
                normalize_model(blocked, stage="L3")

    def test_three_guardrails(self) -> None:
        # All production stages keep audio even if the shot has no dialogue.
        with self.assertRaises(VideoEyeGuardrailError):
            validate_stage_guardrails(stage="L1", content_layers=["frames"])
        l1 = validate_stage_guardrails(stage="L1")
        self.assertEqual(l1["content_layers"], ["frames", "audio"])
        self.assertEqual(l1["model"], "gemini-4-neon")
        self.assertEqual(l1["thinking_level"], "high")
        self.assertEqual(l1["resolution"], "high")
        self.assertEqual(l1["fps"], 2.5)
        l2 = validate_stage_guardrails(stage="L2")
        self.assertEqual(l2["content_layers"], ["frames", "audio"])
        self.assertEqual(l2["model"], "gemini-4-neon")
        self.assertEqual(l2["thinking_level"], "high")
        l3_dlg = validate_stage_guardrails(stage="L3", has_dialogue=True)
        self.assertEqual(l3_dlg["content_layers"], ["frames", "audio"])
        self.assertEqual(l3_dlg["model"], "gemini-4-neon")
        self.assertEqual(l3_dlg["thinking_level"], "high")
        l3_nodlg = validate_stage_guardrails(stage="L3", has_dialogue=False)
        self.assertEqual(l3_nodlg["content_layers"], ["frames", "audio"])
        self.assertEqual(l3_nodlg["thinking_level"], "high")
        for blocked_stage in ("L1", "L2", "L3", "PATCH"):
            with self.assertRaises(VideoEyeGuardrailError):
                validate_stage_guardrails(stage=blocked_stage, thinking_level="low")

        # Guardrail 2: L4 / L4-2 enforces high resolution + medium thinking
        l4_default = validate_stage_guardrails(stage="L4-2")
        self.assertEqual(l4_default["resolution"], "high")
        self.assertEqual(l4_default["content_layers"], ["frames"])
        with self.assertRaises(VideoEyeGuardrailError):
            validate_stage_guardrails(stage="L4-2", content_layers=["frames", "audio"])
        self.assertEqual(l4_default["model"], "gemini-4-hydrogen")
        self.assertEqual(l4_default["thinking_level"], "medium")
        for bad_res in ("low", "medium"):
            with self.assertRaises(VideoEyeGuardrailError):
                validate_stage_guardrails(stage="L4-2", resolution=bad_res)

        # Guardrail 3: high FPS allowed up to 12.0 & thinking_level=minimal rejected on Gemini 4
        l3_fast = validate_stage_guardrails(stage="L3", fps=6.0)
        self.assertEqual(l3_fast["fps"], 6.0)
        with self.assertRaises(VideoEyeGuardrailError):
            validate_stage_guardrails(stage="L3", thinking_level="minimal")

    def test_offset_normalization(self) -> None:
        self.assertEqual(normalize_offset(12.4), "12.400s")
        self.assertEqual(normalize_offset("12.4s"), "12.400s")
        self.assertEqual(normalize_offset("01:02.5"), "62.500s")
        self.assertEqual(normalize_offset("00:05:04.76"), "304.760s")
        self.assertIsNone(normalize_offset(None))

    def test_engine_aligned_splitting_and_micro_batching(self) -> None:
        raw = [
            {"shot_id": "shot_88", "start_sec": 309.80, "end_sec": 321.16},  # 11.36s -> 2 x 5.68s
            {"shot_id": "shot_90", "start_sec": 322.84, "end_sec": 328.64},  # 5.80s
            {"shot_id": "shot_95", "start_sec": 345.52, "end_sec": 360.00},  # 14.48s -> 2 x 7.24s
        ]
        out = apply_window_and_split_long_shots(
            raw, window_start=304.76, window_end=360.00, rebase_zero=True, max_shot_sec=10.0
        )
        ids = [s["shot_id"] for s in out]
        self.assertEqual(ids, ["shot_88a", "shot_88b", "shot_90", "shot_95a", "shot_95b"])
        self.assertFalse(out[0]["chain_from_prev"])
        self.assertTrue(out[1]["chain_from_prev"])
        self.assertEqual(out[1]["prev_chained_shot_id"], "shot_88a")
        self.assertAlmostEqual(out[0]["duration_sec"], 5.68, places=2)
        self.assertAlmostEqual(out[3]["duration_sec"], 7.24, places=2)
        self.assertEqual(out[3]["engine_duration_alignment"]["veo_lite_sec"], 8)
        self.assertAlmostEqual(out[3]["engine_duration_alignment"]["veo_lite_trim_handle_sec"], 0.76, places=2)

        # Micro-batching isolates high-motion 5.5-6 FPS shots from standard 2.5 FPS shots
        out[0]["recommended_l3_fps"] = 2.5
        out[0]["has_dialogue"] = False
        out[1]["recommended_l3_fps"] = 2.5
        out[1]["has_dialogue"] = False
        out[2]["recommended_l3_fps"] = 6.0
        out[2]["has_dialogue"] = True
        batches = _build_l3_micro_batches(out[:3])
        self.assertEqual(len(batches), 2)
        self.assertEqual(batches[0]["fps"], 2.5)
        self.assertEqual(batches[0]["content_layers"], ["frames", "audio"])
        self.assertEqual(batches[1]["fps"], 6.0)
        self.assertEqual(batches[1]["content_layers"], ["frames", "audio"])

    def test_ledger_reuse_and_temp_video_finally_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vpath = Path(td) / "clip.mp4"
            vpath.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 1024)
            ledger = Path(td) / "ledger.json"

            files_api = _FakeFilesAPI()
            inter_api = _FakeInteractionsAPI()
            fake_sdk = SimpleNamespace(files=files_api, interactions=inter_api)
            eye = VideoEyeClient(api_key="test-key", client_factory=lambda k, t: fake_sdk, sleep_fn=lambda _: None)

            r1 = eye.upload_episode(vpath, ledger_path=ledger)
            r2 = eye.upload_episode(vpath, ledger_path=ledger)
            self.assertFalse(r1["reused"])
            self.assertTrue(r2["reused"])
            self.assertEqual(r1["file_uri"], r2["file_uri"])
            self.assertEqual(len(files_api.uploads), 1)

            # L4-2 temp video enforces high res and ALWAYS deletes in finally even when inference fails
            failing_sdk = SimpleNamespace(files=files_api, interactions=_FakeInteractionsAPI(fail=True))
            eye_fail = VideoEyeClient(api_key="test-key", client_factory=lambda k, t: failing_sdk, sleep_fn=lambda _: None)
            with self.assertRaises(Exception):
                eye_fail.analyze_temp_video(vpath, "check split")
            self.assertEqual(len(files_api.deletes), 1)

    def test_usage_and_cost_math(self) -> None:
        inter = {
            "usage": {
                "total_input_tokens": 100_000,
                "total_cached_tokens": 20_000,
                "total_output_tokens": 10_000,
                "total_thought_tokens": 5_000,
                "total_tokens": 115_000,
            }
        }
        h = extract_usage_and_cost(inter, "gemini-4-hydrogen")
        n = extract_usage_and_cost(inter, "gemini-4-neon")
        # Hydrogen: 80k * 1.50/1M + 20k * 0.075/1M + 15k * 7.50/1M = 0.12 + 0.0015 + 0.1125 = 0.234
        self.assertAlmostEqual(h["cost_usd_standard"], 0.234, places=5)
        self.assertAlmostEqual(h["cost_usd_flex_batch"], 0.117, places=5)
        self.assertAlmostEqual(n["cost_usd_standard"], 0.468, places=5)

    def test_prompt_templates_present(self) -> None:
        sections = load_prompt_sections()
        for key in (
            "SYSTEM_INSTRUCTION",
            "L1_PROMPT",
            "L2_PROMPT",
            "L3_PROMPT",
            "L4_2_QC_PROMPT",
            "STATIC_KEYFRAME_QC_PROMPT",
            "L4_1_STATIC_QC_PROMPT",
            "L2_L3_COMBINED_PROMPT",
            "L3_CACHED_FOLLOWUP_PROMPT",
        ):
            self.assertIn(key, sections)
            self.assertGreater(len(sections[key]), 100)
        self.assertIn("No on-screen text or subtitles", sections["SYSTEM_INSTRUCTION"])
        self.assertIn("严禁直接写入任何本地 `.png` 文件名", sections["SYSTEM_INSTRUCTION"])

    def test_star_cache_orchestrator_short_and_long_scenes(self) -> None:
        # 1) Never split chain_from_prev across star batches
        long_shots = [
            {"shot_id": f"s{i}", "start_sec": i * 3.0, "end_sec": (i + 1) * 3.0, "duration_sec": 3.0,
             "chain_from_prev": (i == 4), "has_dialogue": (i == 2), "dialogue_lines": [],
             "recommended_l3_fps": 6.0 if i == 5 else 2.5,
             "motion_analysis": {"motion_tier": "high_motion_or_flicker" if i == 5 else "standard", "recommended_l3_fps": 6.0 if i == 5 else 2.5}}
            for i in range(6)
        ]
        batches = _build_star_l3_batches(long_shots, max_batch_shots=4)
        self.assertEqual([[s["shot_id"] for s in b] for b in batches], [["s0", "s1", "s2", "s3", "s4"], ["s5"]])

        # 2) Orchestrator calls: short scene (1 combined call) + long scene (1 L2 base + 2 star L3 calls chained to L2_id)
        responses = [
            {"scene_lighting": {"scene_id": "SC_SHORT"}, "shots": [{"shot_id": "sh1", "video_prompt_en": "ok"}]},
            {"scene_id": "SC_LONG", "lighting_bible": {}},
            {"shots": [{"shot_id": f"s{i}", "video_prompt_en": "ok"} for i in range(5)]},
            {"shots": [{"shot_id": "s5", "video_prompt_en": "ok"}]},
        ]
        recorded_calls: list[dict] = []

        class _SeqInteractions:
            def create(self, **kwargs):
                idx = len(recorded_calls)
                recorded_calls.append(kwargs)
                return SimpleNamespace(
                    id=f"inter_{idx}",
                    status="completed",
                    outputs=[SimpleNamespace(type="text", text=json.dumps(responses[idx], ensure_ascii=False))],
                    usage=SimpleNamespace(total_input_tokens=5000, total_cached_tokens=0, total_output_tokens=400, total_thought_tokens=200),
                )

        with tempfile.TemporaryDirectory() as td:
            eye = VideoEyeClient(api_key="fake", usage_log_path=Path(td) / "u.jsonl")
            eye._client = SimpleNamespace(files=_FakeFilesAPI(), interactions=_SeqInteractions())
            short_shot = {
                "shot_id": "sh1", "start_sec": 0.0, "end_sec": 4.0, "duration_sec": 4.0,
                "chain_from_prev": False, "has_dialogue": False, "dialogue_lines": [],
                "recommended_l3_fps": 2.5, "motion_analysis": {"motion_tier": "standard", "recommended_l3_fps": 2.5},
            }
            manifest = {"episode_id": "ep_test", "shots": [short_shot, *long_shots]}
            bible = {
                "era_and_film_look": {},
                "characters": [],
                "scenes": [
                    {"scene_id": "SC_SHORT", "title": "short", "shot_ids": ["sh1"]},
                    {"scene_id": "SC_LONG", "title": "long", "shot_ids": [s["shot_id"] for s in long_shots]},
                ],
            }
            out = run_l2_l3_star_cached(
                eye, manifest, bible,
                file_uri="https://generativelanguage.googleapis.com/v1beta/files/x",
                mime_type="video/mp4",
                out_dir=Path(td),
                short_scene_max_shots=5,
                star_batch_max_shots=4,
            )
            self.assertEqual(len(out["shots"]), 7)
            self.assertEqual(len(recorded_calls), 4)
            self.assertIs(out["shots"][0]["_l3_audio_kept"], True)
            self.assertIs(out["shots"][0]["has_dialogue"], False)
            self.assertEqual(recorded_calls[0]["input"][0]["processing"]["content_layers"], ["frames", "audio"])
            self.assertEqual(recorded_calls[1]["input"][0]["processing"]["content_layers"], ["frames", "audio"])
            # Both long-scene L3 batches must attach in STAR topology to L2 base interaction_id == 'inter_1'
            self.assertEqual(recorded_calls[2]["previous_interaction_id"], "inter_1")
            self.assertEqual(recorded_calls[3]["previous_interaction_id"], "inter_1")
            # Call 3 (s5 high-motion) must carry tail-appended 6.0 FPS extra video clip
            vid_parts = [p for p in recorded_calls[3]["input"] if isinstance(p, dict) and p.get("type") == "video"]
            self.assertEqual(len(vid_parts), 1)
            self.assertAlmostEqual(vid_parts[0]["processing"]["fps"], 6.0, places=1)
            self.assertEqual(vid_parts[0]["processing"]["content_layers"], ["frames", "audio"])

    def test_native_speech_metadata_in_json_and_csv(self) -> None:
        cases = [
            ("recommended_video_engine", "omni-1.2-flash", True, True),
            ("recommended_engine", "omni-1.2-flash", True, True),
            ("recommended_engine", "omni-1.2", True, True),
            ("recommended_video_engine", "omni_1.2", True, True),
            ("recommended_engine", "omni 1.2", True, True),
            ("recommended_video_engine", "omni-1.2-flash", False, False),
            ("recommended_engine", "veo-lite", True, False),
        ]
        shots, productions = [], []
        for i, (engine_key, engine, dialogue, _) in enumerate(cases):
            shot_id = f"s{i}"
            shots.append({"shot_id": shot_id, "start_sec": i, "end_sec": i + 1,
                          "duration_sec": 1, "has_dialogue": dialogue})
            productions.append({"shot_id": shot_id, engine_key: engine})
        eye = Mock()
        eye.analyze_segment.return_value = {
            "parsed_json": {"shots": productions}, "elapsed_sec": 0.1, "usage": {},
        }
        bible = {"scenes": [{"scene_id": "SC01", "shot_ids": [s["shot_id"] for s in shots]}]}
        with tempfile.TemporaryDirectory() as td:
            out = run_l2_l3_star_cached(
                eye, {"shots": shots}, bible, file_uri="https://example.test/video",
                mime_type="video/mp4", out_dir=Path(td), short_scene_max_shots=len(shots),
            )
            production_dir = Path(out["production_csv"]).parent
            exported = json.loads((production_dir / "shots_l3.json").read_text(encoding="utf-8"))["shots"]
            with (production_dir / "production_sheet.csv").open(encoding="utf-8-sig", newline="") as fh:
                csv_rows = list(csv.DictReader(fh))
        self.assertEqual(len(exported), len(cases))
        self.assertEqual(len(csv_rows), len(cases))
        for i, (_, engine, dialogue, native) in enumerate(cases):
            with self.subTest(shot=i):
                strategy = "SKIP_FLOW_OMNI_NATIVE" if native else ""
                self.assertIs(exported[i]["has_dialogue"], dialogue)
                self.assertIs(exported[i]["native_speech"], native)
                self.assertEqual(exported[i]["audio_strategy"], strategy)
                self.assertEqual(csv_rows[i]["native_speech"], str(native))
                self.assertEqual(csv_rows[i]["audio_strategy"], strategy)
                self.assertEqual(csv_rows[i]["recommended_engine"], engine)

    def test_gemini_video_mcp_stdio_handshake(self) -> None:
        server = _TOOLS_DIR / "gemini_video_mcp" / "server.py"
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "analyze_segment",
                    "arguments": {
                        "file_uri": "https://example.invalid/files/1",
                        "prompt": "test",
                        "stage": "L4-2",
                        "resolution": "low",
                    },
                },
            },
        ]
        stdin_payload = "\n".join(json.dumps(r) for r in reqs) + "\n"
        proc = subprocess.run(
            [sys.executable, "-u", str(server)],
            input=stdin_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=True,
        )
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "gemini_video")
        tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
        self.assertEqual(
            tool_names,
            ["upload_episode", "analyze_segment", "analyze_temp_video", "delete_episode", "cleanup_temp_files"],
        )
        # Call #3 must trigger Guardrail 2 error cleanly inside MCP tool result (not crash server)
        self.assertTrue(lines[2]["result"]["isError"])
        self.assertIn("GUARDRAIL_VIOLATION", lines[2]["result"]["content"][0]["text"])


class HistoricalPhase2VideoEyeTests(unittest.TestCase):
    def test_flex_retries_twice_and_blocks_standard_without_opt_in(self):
        from unittest.mock import Mock, patch
        from ext_collab.video_eye import VideoEyeClient, VideoEyeError

        client = Mock()
        client.interactions.create.side_effect = RuntimeError("503 service_unavailable")
        eye = VideoEyeClient()
        with (
            patch.object(eye, "_get_client", return_value=client) as get_client,
            patch.object(eye, "_sleep"),
            self.assertRaises(VideoEyeError) as stopped,
        ):
            eye.analyze_segment("mock-video", "video/mp4", "Analyze", service_tier="flex", timeout_sec=45)
        self.assertEqual(stopped.exception.code, "FLEX_CAPACITY_EXHAUSTED")
        self.assertEqual(client.interactions.create.call_count, 3)
        self.assertTrue(all(call.kwargs["service_tier"] == "flex" for call in client.interactions.create.call_args_list))
        self.assertEqual(get_client.call_args.kwargs, {"timeout_sec": 45.0})

    def test_flex_fallback_accounts_standard_and_issues_only_one_standard_request(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from ext_collab.video_eye import VideoEyeClient

        response = SimpleNamespace(
            id="phase2-explicit-standard", status="completed", output_text="ok",
            usage=SimpleNamespace(total_input_tokens=1_000_000),
        )
        client = Mock()
        client.interactions.create.side_effect = [RuntimeError("429 resource_exhausted")] * 3 + [response]
        eye = VideoEyeClient()
        with patch.object(eye, "_get_client", return_value=client), patch.object(eye, "_sleep"):
            result = eye.analyze_segment(
                "mock-video", "video/mp4", "Analyze", stage="PATCH", service_tier="flex",
                allow_standard_fallback=True,
            )
        self.assertEqual(result["service_tier"], "standard")
        self.assertEqual(result["estimated_usd"], 3.0)
        self.assertEqual(client.interactions.create.call_count, 4)
        self.assertNotIn("service_tier", client.interactions.create.call_args.kwargs)

    def test_patch_uses_video_and_inline_images_and_charges_flex_rate(self):
        import base64
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from ext_collab.video_eye import VideoEyeClient, VideoEyeGuardrailError

        client = Mock()
        client.interactions.create.return_value = SimpleNamespace(
            id="phase2-patch-flex", status="completed", output_text="ok",
            usage=SimpleNamespace(total_input_tokens=1_000_000),
        )
        eye = VideoEyeClient()
        with tempfile.TemporaryDirectory() as directory:
            frame = Path(directory) / "ref.png"
            frame.write_bytes(b"mock image bytes")
            with patch.object(eye, "_get_client", return_value=client):
                with self.assertRaises(VideoEyeGuardrailError):
                    eye.analyze_segment("mock-video", "video/mp4", "Analyze", extra_image_paths=[frame])
                result = eye.analyze_segment(
                    "mock-video", "video/mp4", "Analyze", stage="PATCH", has_dialogue=False,
                    extra_image_paths=[{"path": frame, "label": "first frame"}], service_tier="flex",
                )
        call = client.interactions.create.call_args.kwargs
        self.assertEqual(result["estimated_usd"], 1.5)
        self.assertEqual(call["model"], "gemini-4-neon")
        self.assertEqual(call["generation_config"]["thinking_level"], "high")
        self.assertEqual([part["type"] for part in call["input"]], ["video", "text", "image", "text"])
        self.assertEqual(call["input"][0]["resolution"], "high")
        self.assertEqual(call["input"][0]["processing"]["fps"], 4.5)
        self.assertEqual(call["input"][0]["processing"]["content_layers"], ["frames"])
        self.assertEqual(base64.b64decode(call["input"][2]["data"]), b"mock image bytes")

    def test_locked_tokens_assemble_only_incremental_frame_fields(self):
        from ext_collab.historical_9x16 import _assemble_shot_prompts, _shot_flow_locks

        shot = {"char_refs": ["a", "a"], "first_frame_delta_en": "Wide shot", "last_frame_prompt_en": "Legacy"}
        bible = {"style_anchor_en": "Film grain", "negative_anchor_en": "No text", "char_tokens": {"a": "Red coat"}}
        lighting = {"scene_lighting_anchor_en": "Warm side light"}
        result = _assemble_shot_prompts(shot, bible, lighting)
        self.assertEqual(result["first_frame_prompt_en"], "Film grain, Warm side light, Red coat, Wide shot, No text")
        self.assertEqual(result["last_frame_prompt_en"], "Legacy")
        self.assertEqual(_assemble_shot_prompts(result, bible, lighting), result)
        self.assertEqual(_shot_flow_locks({"has_dialogue": True, "duration_sec": 4.0}),
                         {"prelocked_engine": "omni-1.2-flash"})
        self.assertEqual(_shot_flow_locks({"has_dialogue": False, "duration_sec": 7.5}),
                         {"veo_end_frame_stripped": True, "veo_effective_dur_sec": 8.0})

    def test_star_cache_high_res_flex_concurrency_and_resume(self):
        from ext_collab.historical_9x16 import run_l2_l3_star_cached

        long_shots = [
            {"shot_id": f"ls{i}", "start_sec": 10.0 + i * 3.0, "end_sec": 13.0 + i * 3.0, "duration_sec": 3.0,
             "chain_from_prev": False, "has_dialogue": (i == 0), "dialogue_lines": [],
             "recommended_l3_fps": 6.0 if i == 5 else 2.5,
             "motion_analysis": {"motion_tier": "high_motion_or_flicker" if i == 5 else "standard", "recommended_l3_fps": 6.0 if i == 5 else 2.5}}
            for i in range(6)
        ]
        short_shot = {
            "shot_id": "ss0", "start_sec": 0.0, "end_sec": 4.0, "duration_sec": 4.0,
            "chain_from_prev": False, "has_dialogue": False, "dialogue_lines": [],
            "recommended_l3_fps": 2.5, "motion_analysis": {"motion_tier": "standard", "recommended_l3_fps": 2.5},
        }
        manifest = {"episode_id": "ep_phase2", "shots": [short_shot, *long_shots]}
        bible = {
            "style_anchor_en": "35mm Kodak film grain",
            "negative_anchor_en": "no subtitles",
            "char_tokens": {"C01": "soldier in wet grey tunic"},
            "era_and_film_look": {},
            "characters": [],
            "scenes": [
                {"scene_id": "SC01", "title": "short", "shot_ids": ["ss0"]},
                {"scene_id": "SC02", "title": "long", "shot_ids": [s["shot_id"] for s in long_shots]},
            ],
        }
        calls: list[dict] = []

        class _ParallelInteractions:
            def create(self, **kwargs):
                calls.append(kwargs)
                text_parts = [p["text"] for p in kwargs["input"] if isinstance(p, dict) and p.get("type") == "text"]
                joined = "\n".join(text_parts)
                if "SC01" in joined and "ss0" in joined:
                    payload = {
                        "scene_lighting": {"scene_id": "SC01", "scene_lighting_anchor_en": "cold steel moonlight"},
                        "shots": [{"shot_id": "ss0", "char_refs": ["C01"], "first_frame_delta_en": "wide alley", "video_prompt_en": "camera pushes in"}],
                    }
                    inter_id = "inter_short"
                elif "previous_interaction_id" not in kwargs:
                    payload = {"scene_id": "SC02", "scene_lighting_anchor_en": "warm firelight", "lighting_bible": {}}
                    inter_id = "inter_l2_sc02"
                elif "ls5" in joined:
                    payload = {"shots": [{"shot_id": "ls4", "video_prompt_en": "ok"}, {"shot_id": "ls5", "video_prompt_en": "ok"}]}
                    inter_id = "inter_l3_b2"
                else:
                    payload = {"shots": [{"shot_id": f"ls{i}", "video_prompt_en": "ok"} for i in range(4)]}
                    inter_id = "inter_l3_b1"
                return SimpleNamespace(
                    id=inter_id, status="completed",
                    outputs=[SimpleNamespace(type="text", text=json.dumps(payload, ensure_ascii=False))],
                    usage=SimpleNamespace(total_input_tokens=6000, total_cached_tokens=0, total_output_tokens=300, total_thought_tokens=100),
                )

        with tempfile.TemporaryDirectory() as td:
            eye = VideoEyeClient(api_key="fake", usage_log_path=Path(td) / "u.jsonl")
            eye._client = SimpleNamespace(files=_FakeFilesAPI(), interactions=_ParallelInteractions())
            out = run_l2_l3_star_cached(
                eye, manifest, bible,
                file_uri="https://generativelanguage.googleapis.com/v1beta/files/x",
                mime_type="video/mp4", out_dir=Path(td),
                service_tier="flex", scene_workers=2, star_workers=2, resume=True,
                short_scene_max_shots=5, star_batch_max_shots=4,
            )
            self.assertEqual([s["shot_id"] for s in out["shots"]], ["ss0", "ls0", "ls1", "ls2", "ls3", "ls4", "ls5"])
            self.assertEqual(len(calls), 4)
            for c in calls:
                self.assertEqual(c.get("service_tier"), "flex")
                for p in c["input"]:
                    if isinstance(p, dict) and p.get("type") == "video":
                        self.assertEqual(p["resolution"], "high")
            # Delta assembly persisted to JSON and CSV
            merged = json.loads((Path(td) / "l3_production" / "shots_l3.json").read_text(encoding="utf-8"))["shots"]
            self.assertIn("35mm Kodak film grain", merged[0]["first_frame_prompt_en"])
            self.assertIn("cold steel moonlight", merged[0]["first_frame_prompt_en"])
            self.assertIn("soldier in wet grey tunic", merged[0]["first_frame_prompt_en"])
            with (Path(td) / "l3_production" / "production_sheet.csv").open(encoding="utf-8-sig", newline="") as fh:
                csv_rows = list(csv.DictReader(fh))
            self.assertIn("cold steel moonlight", csv_rows[0]["first_frame_retouch_prompt_en"])

            # Resume run makes 0 new API calls
            out_resumed = run_l2_l3_star_cached(
                eye, manifest, bible,
                file_uri="https://generativelanguage.googleapis.com/v1beta/files/x",
                mime_type="video/mp4", out_dir=Path(td),
                service_tier="flex", scene_workers=2, star_workers=2, resume=True,
                short_scene_max_shots=5, star_batch_max_shots=4,
            )
            self.assertEqual(len(calls), 4)
            self.assertEqual(len(out_resumed["shots"]), 7)

    def test_hist_patch_closed_loop_frame_defect_and_stop_loss(self):
        from datetime import datetime, timezone
        from ext_collab.historical_9x16 import run_shot_patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            l3_dir = root / "l3_production"
            l3_dir.mkdir(parents=True, exist_ok=True)
            manifest = {
                "episode_id": "ep_patch",
                "video_path": str(root / "dummy.mp4"),
                "shots": [{
                    "shot_id": "shot_01", "parent_shot_id": "shot_01",
                    "start_sec": 1.0, "end_sec": 5.0, "duration_sec": 4.0,
                    "chain_from_prev": False, "has_dialogue": True, "dialogue_lines": [],
                    "motion_analysis": {"motion_tier": "standard"},
                }],
            }
            (root / "shots_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (root / "scene_SC01_lighting.json").write_text(json.dumps({
                "scene_id": "SC01", "scene_lighting_anchor_en": "cold steel moonlight",
            }), encoding="utf-8")
            (root / ".video_eye_ledger.json").write_text(json.dumps({
                "ep_key": {
                    "file_uri": "https://generativelanguage.googleapis.com/v1beta/files/reused_ep",
                    "mime_type": "video/mp4",
                    "uploaded_at_utc": datetime.now(timezone.utc).isoformat(),
                }
            }), encoding="utf-8")
            initial_shots = {
                "shots": [{
                    "shot_id": "shot_01", "_scene_id": "SC01",
                    "recommended_engine": "omni-1.2-flash",
                    "video_prompt_en": "In a single unbroken shot, old motion under cold steel moonlight. No on-screen text or subtitles.",
                }]
            }
            (l3_dir / "shots_l3.json").write_text(json.dumps(initial_shots), encoding="utf-8")
            (l3_dir / "shots_production_merged.json").write_text(json.dumps(initial_shots), encoding="utf-8")
            f1 = root / "first_9x16.png"
            f1.write_bytes(b"\x89PNG\r\n\x1a\nmock")

            # 1) FRAME_DEFECT blocks immediately before calling API
            defect_res = run_shot_patch(
                out_dir=root, shot_id="shot_01", reason="FRAME_DEFECT face_drift on first frame",
            )
            self.assertFalse(defect_res["passed"])
            self.assertEqual(defect_res["status"], "FRAME_DEFECT")

            # 2) Valid micro-patch reuses 44h file_uri, attaches 9:16 frame, bumps v2 & updates CSV
            recorded: list[dict] = []

            class _PatchInteractions:
                def create(self, **kwargs):
                    recorded.append(kwargs)
                    return SimpleNamespace(
                        id="inter_patch_1", status="completed",
                        outputs=[SimpleNamespace(type="text", text=json.dumps({
                            "shot_id": "shot_01",
                            "video_prompt_en": "In a single unbroken shot, smooth push-in under cold steel moonlight. No on-screen text or subtitles.",
                        }))],
                        usage=SimpleNamespace(total_input_tokens=4500, total_cached_tokens=0, total_output_tokens=200, total_thought_tokens=50),
                    )

            eye = VideoEyeClient(api_key="fake", usage_log_path=root / "u.jsonl")
            eye._client = SimpleNamespace(files=_FakeFilesAPI(), interactions=_PatchInteractions())
            ok = run_shot_patch(
                out_dir=root, shot_id="shot_01", reason="摄像头推进过快需平滑",
                first_frame_9x16=f1, eye=eye,
            )
            self.assertTrue(ok["passed"])
            self.assertEqual(ok["prompt_version"], "v2")
            self.assertEqual(ok["patch_count"], 1)
            self.assertTrue(ok["file_uri_reused"])
            self.assertEqual(len(recorded), 1)
            self.assertEqual(recorded[0]["input"][0]["uri"], "https://generativelanguage.googleapis.com/v1beta/files/reused_ep")
            self.assertIn("image", [p["type"] for p in recorded[0]["input"]])
            updated = json.loads((l3_dir / "shots_l3.json").read_text(encoding="utf-8"))["shots"][0]
            self.assertEqual(updated["prompt_version"], "v2")
            self.assertEqual(updated["patch_count"], 1)
            self.assertIn("smooth push-in", updated["video_prompt_en"])

            # 3) Stop-loss when patch_count >= 2 unless force_patch=True
            updated["patch_count"] = 2
            (l3_dir / "shots_l3.json").write_text(json.dumps({"shots": [updated]}), encoding="utf-8")
            stopped = run_shot_patch(
                out_dir=root, shot_id="shot_01", reason="第三次返修", eye=eye,
            )
            self.assertFalse(stopped["passed"])
            self.assertEqual(stopped["status"], "PATCH_LIMIT_REACHED")
            self.assertEqual(len(recorded), 1)


class HistoricalV2ZeroRedundancyTests(unittest.TestCase):
    def test_flex_create_timeout_does_not_retry_and_floor_900s(self):
        from unittest.mock import Mock, patch
        from ext_collab.video_eye import FLEX_MIN_TIMEOUT_SEC, VideoEyeClient, VideoEyeError

        self.assertGreaterEqual(FLEX_MIN_TIMEOUT_SEC, 900.0)
        client = Mock()
        client.interactions.create.side_effect = TimeoutError("read timed out after submit")
        eye = VideoEyeClient()
        with (
            patch.object(eye, "_get_client", return_value=client),
            patch.object(eye, "_sleep"),
            self.assertRaises(VideoEyeError) as stopped,
        ):
            eye.analyze_segment(
                "mock-video", "video/mp4", "Analyze", stage="L1",
                service_tier="flex", temperature=0.7,
            )
        self.assertEqual(stopped.exception.code, "CREATE_TIMEOUT")
        # Must NEVER retry create() on TimeoutError to prevent double-billing
        self.assertEqual(client.interactions.create.call_count, 1)
        # Gemini 4 Neon must drop temperature from generation_config
        self.assertNotIn("temperature", client.interactions.create.call_args.kwargs.get("generation_config", {}))

    def test_episode_root_star_cache_warmup_breaker_and_v2_flow(self):
        from ext_collab.historical_9x16 import SHORT_SCENE_MAX_SHOTS, run_l2_l3_star_cached

        self.assertGreaterEqual(SHORT_SCENE_MAX_SHOTS, 8)
        shots = [
            {
                "shot_id": f"s{i}", "parent_shot_id": f"s{i}",
                "start_sec": i * 2.0, "end_sec": (i + 1) * 2.0, "duration_sec": 2.0,
                "chain_from_prev": False, "has_dialogue": False, "dialogue_lines": [],
                "recommended_l3_fps": 2.5,
                "motion_analysis": {"motion_tier": "standard", "recommended_l3_fps": 2.5},
            }
            for i in range(4)
        ]
        manifest = {"episode_id": "ep_v2", "shots": shots}
        bible = {
            "style_anchor_en": "35mm historical film look",
            "negative_anchor_en": "no watermark, no subtitles",
            "char_tokens": {"C01": "young scout in damp blue tunic"},
            "scenes": [
                {"scene_id": "SC01", "title": "s1", "shot_ids": ["s0", "s1"]},
                {"scene_id": "SC02", "title": "s2", "shot_ids": ["s2"]},
                {"scene_id": "SC03", "title": "s3", "shot_ids": ["s3"]},
            ],
            "shot_scripts": [
                {"shot_id": f"s{i}", "scene_id": "SC01" if i < 2 else f"SC0{i}", "beat_zh": f"beat {i}",
                 "camera_and_pace_zh": "steady", "subtext_and_audio_zh": "ambient",
                 "must_keep": ["blue uniform crowd"], "handoff": {"in_zh": "a", "out_zh": "b", "lock_end_frame": False}}
                for i in range(4)
            ],
        }

        # 1) Cold cache miss on scene 1 trips circuit breaker BEFORE fanning out to scene 2/3
        cold_calls: list[dict] = []

        class _ColdMissInteractions:
            def create(self, **kwargs):
                cold_calls.append(kwargs)
                return SimpleNamespace(
                    id="inter_cold", status="completed",
                    outputs=[SimpleNamespace(type="text", text=json.dumps({
                        "scene_id": "SC01",
                        "scene_lighting": {"scene_id": "SC01", "scene_lighting_anchor_en": "cold mist"},
                        "shots": [{"shot_id": "s0", "video_prompt_en": "a"}, {"shot_id": "s1", "video_prompt_en": "b"}],
                    }))],
                    usage=SimpleNamespace(total_input_tokens=270_000, total_cached_tokens=10_000, total_output_tokens=600, total_thought_tokens=200),
                )

        with tempfile.TemporaryDirectory() as td:
            eye_cold = VideoEyeClient(api_key="fake", usage_log_path=Path(td) / "u.jsonl")
            eye_cold._client = SimpleNamespace(files=_FakeFilesAPI(), interactions=_ColdMissInteractions())
            with self.assertRaises(RuntimeError) as breaker:
                run_l2_l3_star_cached(
                    eye_cold, manifest, bible,
                    file_uri="https://generativelanguage.googleapis.com/v1beta/files/ep",
                    mime_type="video/mp4", out_dir=Path(td),
                    service_tier="flex", scene_workers=3,
                    l1_interaction_id="inter_l1_root", l1_resolution="high",
                    enforce_cache_warmup=True, frame_prompts_mode="skip",
                )
            self.assertIn("FLEX_CACHE_MISS_CIRCUIT_BREAKER", str(breaker.exception))
            self.assertEqual(len(cold_calls), 1)

        # 2) Warm hit (>=75% & >=200k) passes breaker and fans out cleanly with max_scenes=2 and file_uri=None
        warm_calls: list[dict] = []

        class _WarmHitInteractions:
            def create(self, **kwargs):
                warm_calls.append(kwargs)
                txt = "\n".join(p["text"] for p in kwargs["input"] if isinstance(p, dict) and p.get("type") == "text")
                sc_id = "SC01" if "SC01" in txt else "SC02"
                sids = ["s0", "s1"] if sc_id == "SC01" else ["s2"]
                return SimpleNamespace(
                    id=f"inter_{sc_id}", status="completed",
                    outputs=[SimpleNamespace(type="text", text=json.dumps({
                        "scene_id": sc_id,
                        "scene_lighting": {"scene_id": sc_id, "scene_lighting_anchor_en": "cold steel overcast", "vertical_expansion_en": "dark sky above, wet cobblestones below"},
                        "shots": [{"shot_id": s, "recomposition_strategy": "A_vertical_expand", "char_refs": ["C01"], "video_prompt_en": "camera tracks smoothly"} for s in sids],
                    }))],
                    usage=SimpleNamespace(total_input_tokens=275_000, total_cached_tokens=268_000, total_output_tokens=600, total_thought_tokens=200),
                )

        with tempfile.TemporaryDirectory() as td:
            eye_warm = VideoEyeClient(api_key="fake", usage_log_path=Path(td) / "u.jsonl")
            eye_warm._client = SimpleNamespace(files=_FakeFilesAPI(), interactions=_WarmHitInteractions())
            out = run_l2_l3_star_cached(
                eye_warm, manifest, bible,
                file_uri="https://generativelanguage.googleapis.com/v1beta/files/ep",
                mime_type="video/mp4", out_dir=Path(td),
                service_tier="flex", scene_workers=3,
                l1_interaction_id="inter_l1_root", l1_resolution="high",
                enforce_cache_warmup=True, max_scenes=2, frame_prompts_mode="hybrid",
            )
            self.assertEqual(len(warm_calls), 2)
            self.assertTrue(all(c["previous_interaction_id"] == "inter_l1_root" for c in warm_calls))
            # No main video part re-sent on star-chained calls
            for c in warm_calls:
                self.assertEqual([p for p in c["input"] if isinstance(p, dict) and p.get("type") == "video"], [])
                self.assertEqual(c["generation_config"]["thinking_level"], "high")
            self.assertTrue(out["warmup_telemetry"]["passed"])
            self.assertGreater(out["warmup_telemetry"]["cache_hit_ratio"], 0.95)
            # Strategy A static frame prompts deterministically assembled ($0.00) and backfilled start_sec
            self.assertIn("35mm historical film look", out["shots"][0]["first_frame_prompt_en"])
            self.assertIn("cold steel overcast", out["shots"][0]["first_frame_prompt_en"])
            self.assertEqual(out["shots"][0]["start_sec"], 0.0)

    def test_hidden_internal_cut_detection_flash_rejection_and_apply_anomalies(self):
        import cv2
        import numpy as np
        from ext_collab.historical_9x16 import apply_cut_anomalies, detect_suspect_internal_cuts

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "seg67_synth.mp4"
            fps = 25.0
            w, h = 320, 180
            writer = cv2.VideoWriter(str(vid), cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
            # 0.0-1.0s: green grass scene; 1.0s (1 frame): white muzzle flash; 1.04-2.0s: green grass;
            # 2.0-2.8s (0.8s): bright orange/red explosion cut; 2.8-4.2s: dark blue river scene
            for i in range(int(4.2 * fps)):
                t = i / fps
                frame = np.zeros((h, w, 3), dtype=np.uint8)
                if i == 25:  # single-frame white flash at 1.0s -> must be rejected!
                    frame[:] = (250, 250, 250)
                elif t < 2.0:
                    frame[:, :] = (30, 140, 40)  # BGR green
                elif t < 2.8:
                    frame[:, :] = (20, 90, 240)  # BGR bright orange-red insert cut (0.8s)
                else:
                    frame[:, :] = (190, 50, 20)  # BGR deep blue
                writer.write(frame)
            writer.release()

            cuts = detect_suspect_internal_cuts(vid, 0.0, 4.2)
            rel_times = [c["rel_sec"] for c in cuts]
            # Must NOT trigger at 1.0s single-frame flash
            self.assertFalse(any(0.75 <= t <= 1.25 for t in rel_times), f"单帧闪白误报：{cuts}")
            # Must catch both real hard cuts around 2.0s and 2.8s
            self.assertTrue(any(1.8 <= t <= 2.25 for t in rel_times), f"漏抓 2.0s 硬切：{cuts}")
            self.assertTrue(any(2.6 <= t <= 3.05 for t in rel_times), f"漏抓 2.8s 硬切：{cuts}")

            manifest = {
                "episode_id": "ep_cut",
                "video_path": str(vid),
                "video_meta": {"fps": fps},
                "shot_count": 1,
                "shots": [{
                    "shot_id": "shot_67", "parent_shot_id": "shot_67",
                    "start_sec": 0.0, "end_sec": 4.2, "duration_sec": 4.2,
                    "source_start_sec": 0.0, "source_end_sec": 4.2,
                    "has_dialogue": False, "dialogue_lines": [],
                    "motion_analysis": {"motion_tier": "standard", "recommended_l3_fps": 2.5},
                    "recommended_l3_fps": 2.5,
                }],
            }
            updated = apply_cut_anomalies(
                manifest,
                [{"shot_id": "shot_67", "suspect_cut_secs": [2.0, 2.8], "severity": "P0_MISSING_CUT"}],
                out_dir=root,
                reextract_frames=False,
            )
            self.assertEqual([s["shot_id"] for s in updated["shots"]], ["shot_67_c1", "shot_67_c2", "shot_67_c3"])
            self.assertAlmostEqual(updated["shots"][1]["duration_sec"], 0.8, places=2)
            self.assertTrue(updated["shots"][1]["instant_peak_at_0s"])

    def test_shot_flow_locks_l1_docs_and_codex_frame_prompts(self):
        from ext_collab.historical_9x16 import (
            _shot_flow_locks,
            generate_static_frame_prompts,
            render_l1_deliverables,
            validate_no_multi_subshot_i2v,
        )

        # 1) <2.0s instant_peak_at_0s + lock_end_frame forces omni-1.2-flash
        short_locks = _shot_flow_locks({"has_dialogue": False, "duration_sec": 1.16})
        self.assertTrue(short_locks["instant_peak_at_0s"])
        self.assertEqual(short_locks["effective_keep_window_sec"], 1.16)
        end_locks = _shot_flow_locks(
            {"has_dialogue": False, "duration_sec": 3.56},
            shot_script={"handoff": {"lock_end_frame": True}},
        )
        self.assertEqual(end_locks["prelocked_engine"], "omni-1.2-flash")
        self.assertTrue(end_locks["lock_end_frame"])
        self.assertNotIn("veo_end_frame_stripped", end_locks)

        # 2) Multi-subshot hard-cut directive rejected
        with self.assertRaises(ValueError):
            validate_no_multi_subshot_i2v(
                [{"shot_id": "shot_67"}],
                [{"shot_id": "shot_67", "video_prompt_en": "[AT 2.6s — INSTANT HARD CUT] switch to river"}],
            )

        # 3) Local L1 4-doc renderer + Approach X hybrid & Approach Y all_vision Codex frame prompts
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_start = root / "s1_start.png"
            p_end = root / "s1_end.png"
            p_start.write_bytes(b"\x89PNG\r\n\x1a\nmock1")
            p_end.write_bytes(b"\x89PNG\r\n\x1a\nmock2")
            manifest = {
                "episode_id": "ep_docs",
                "shots": [
                    {"shot_id": "s0", "start_sec": 0.0, "end_sec": 3.0, "duration_sec": 3.0,
                     "has_dialogue": True, "dialogue_lines": ["我叫杨惠敏"], "start_frame_png": str(p_start), "end_frame_png": str(p_end)},
                    {"shot_id": "s1", "start_sec": 3.0, "end_sec": 4.2, "duration_sec": 1.2,
                     "has_dialogue": False, "dialogue_lines": [], "start_frame_png": str(p_start), "end_frame_png": str(p_end)},
                ],
            }
            bible = {
                "episode_id": "ep_docs",
                "plot_summary": "测试剧情因果总纲",
                "era_summary_zh": "1937年上海冷青灰胶片影调",
                "style_anchor_en": "1937 wartime 35mm film grain",
                "negative_anchor_en": "no watermark, no subtitles",
                "char_tokens": {"C01": "teenage girl in wet scout uniform"},
                "voice_narration_plan": [{"shot_id": "s0", "speaker": "杨惠敏", "audio_mode": "omni_native", "clash_warning_zh": "前段旁白改第三人称避免撞声"}],
                "characters": [{"char_id": "C01", "name": "杨惠敏", "matched_portrait_asset": "yhm.png", "visual_identity_zh": "少女", "costume_props_zh": "湿透童军服", "appeared_shot_ids": ["s0", "s1"]}],
                "scenes": [{"scene_id": "SC01", "title": "河堤", "start_sec": 0.0, "end_sec": 4.2, "shot_ids": ["s0", "s1"], "causal_purpose_zh": "触发跃河", "transition_from_prev_zh": "接人群", "transition_to_next_zh": "入水", "pacing_and_subtext_zh": "紧张", "anchor_shot_id": "s0"}],
                "shot_scripts": [
                    {"shot_id": "s0", "scene_id": "SC01", "beat_zh": "表明身份", "camera_and_pace_zh": "中近景", "subtext_and_audio_zh": "坚定", "must_keep": ["人群"], "handoff": {"in_zh": "转身", "out_zh": "望河", "lock_end_frame": False}},
                    {"shot_id": "s1", "scene_id": "SC01", "beat_zh": "震惊转头", "camera_and_pace_zh": "0s即起峰", "subtext_and_audio_zh": "爆炸余震", "must_keep": ["测距仪"], "handoff": {"in_zh": "爆炸声", "out_zh": "起跑", "lock_end_frame": True}},
                ],
                "cut_anomalies": [],
            }
            docs = render_l1_deliverables(bible, manifest, root)
            self.assertEqual(len(docs), 5)
            for path_str in docs.values():
                self.assertTrue(Path(path_str).is_file(), path_str)

            codex_calls: list[dict] = []

            def _fake_codex(payload: dict) -> dict:
                codex_calls.append(payload)
                return {
                    "shot_id": "s1" if "s1" in payload["prompt"] else "s0",
                    "recomposition_layout_zh": "前景人物+远景河岸纵深重构",
                    "first_frame_delta_en": "Depth-reblocked 9:16 composition placing scout foreground and river bank deep background",
                    "last_frame_delta_en": "Scout turns sharply toward the river in shock",
                }

            lightings = {"SC01": {"scene_lighting_anchor_en": "cold overcast backlight", "vertical_expansion_en": "storm sky above"}}
            prods = [
                {"shot_id": "s0", "_scene_id": "SC01", "recomposition_strategy": "A_vertical_expand", "char_refs": ["C01"]},
                {"shot_id": "s1", "_scene_id": "SC01", "recomposition_strategy": "B_depth_reblock", "char_refs": ["C01"]},
            ]
            out_hybrid = generate_static_frame_prompts(
                manifest, bible, lightings, prods, out_dir=root, mode="hybrid",
                channel="codex_sol_bridge", runner=_fake_codex,
            )
            # Approach X: only Strategy B (s1) invokes codex_sol_bridge; Strategy A (s0) is 100% local Python
            self.assertEqual(len(codex_calls), 1)
            self.assertEqual(out_hybrid[0]["_frame_prompt_source"], "deterministic_python_strategy_a")
            self.assertEqual(out_hybrid[1]["_frame_prompt_source"], "codex_sol_bridge_hybrid")
            self.assertIn("Depth-reblocked 9:16", out_hybrid[1]["first_frame_prompt_en"])
            self.assertIn("cold overcast backlight", out_hybrid[1]["first_frame_prompt_en"])

    def test_agy_default_all_vision_pack_ingest_and_fail_closed_gates(self):
        import argparse
        from ext_collab import historical_9x16
        from ext_collab.historical_9x16_v2 import (
            DEFAULT_FRAME_PROMPTS_CHANNEL,
            DEFAULT_FRAME_PROMPTS_MODE,
            generate_static_frame_prompts,
            ingest_agy_frame_prompts,
        )

        # 1) CLI defaults: all_vision + agy, and hist-ingest-frame-prompts registered
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="cmd")
        historical_9x16.register_subcommands(sub)
        run_args = parser.parse_args(["hist-run", "--out-dir", "dummy"])
        self.assertEqual(run_args.frame_prompts, DEFAULT_FRAME_PROMPTS_MODE)
        self.assertEqual(run_args.frame_prompts, "all_vision")
        self.assertEqual(run_args.frame_prompts_channel, DEFAULT_FRAME_PROMPTS_CHANNEL)
        self.assertEqual(run_args.frame_prompts_channel, "agy")
        ingest_args = parser.parse_args(["hist-ingest-frame-prompts", "--out-dir", "dummy", "--strict"])
        self.assertTrue(ingest_args.strict)

        # 2) End-to-end AGY batch export (<=6 images/batch, scene-grouped, includes narrative_intent_zh & video_prompt_en)
        #    + strict fail-closed validation + ingest + cache resume for BOTH 9:16 (Strategy A+B) and 16:9
        for profile_id, strategy_a, target_ar in (
            ("historical_9x16", "A_vertical_expand", "9:16"),
            ("historical_16x9", "S_same_aspect_1to1", "16:9"),
        ):
            with tempfile.TemporaryDirectory() as td:
                work_dir = Path(td)
                l3_dir = work_dir / "l3_production"
                l3_dir.mkdir(parents=True, exist_ok=True)
                shots = []
                prods = []
                for idx in range(4):
                    sid = f"s{idx}"
                    sp = work_dir / f"{sid}_start.png"
                    ep = work_dir / f"{sid}_end.png"
                    sp.write_bytes(b"\x89PNG\r\n\x1a\nmock_s")
                    ep.write_bytes(b"\x89PNG\r\n\x1a\nmock_e")
                    shots.append({
                        "shot_id": sid,
                        "start_sec": float(idx * 3),
                        "end_sec": float((idx + 1) * 3),
                        "duration_sec": 3.0,
                        "chain_from_prev": idx == 3,
                        "start_frame_png": str(sp),
                        "end_frame_png": str(ep),
                    })
                    prods.append({
                        "shot_id": sid,
                        "_scene_id": "SC01",
                        "recomposition_strategy": "B_depth_reblock" if (profile_id == "historical_9x16" and idx == 1) else strategy_a,
                        "char_refs": ["C01"],
                        "must_keep_elements": ["scout", "riverbank"],
                        "narrative_intent_zh": f"镜头{sid}核心叙事意图：爆破震慑后立刻转向起跑",
                        "video_prompt_en": f"In a single unbroken shot, no scene cuts. Dynamic beat for {sid}.",
                    })

                manifest = {
                    "episode_id": "ep_agy",
                    "profile": profile_id,
                    "remake_profile": profile_id,
                    "target_aspect_ratio": target_ar,
                    "shots": shots,
                }
                bible = {
                    "episode_id": "ep_agy",
                    "style_anchor_en": "1937 wartime 35mm film grain",
                    "negative_anchor_en": "no watermark, no subtitles",
                    "char_tokens": {"C01": "young scout in rain-soaked khaki uniform"},
                    "shot_scripts": [
                        {"shot_id": f"s{i}", "scene_id": "SC01", "beat_zh": f"节拍{i}", "must_keep": ["scout"], "handoff": {}}
                        for i in range(4)
                    ],
                }
                lightings = {"SC01": {"scene_lighting_anchor_en": "cold steel dawn backlight", "vertical_expansion_en": "storm sky above"}}
                (work_dir / "shots_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
                (work_dir / "episode_bible.json").write_text(json.dumps(bible, ensure_ascii=False), encoding="utf-8")
                (work_dir / "scene_SC01_lighting.json").write_text(json.dumps(lightings["SC01"], ensure_ascii=False), encoding="utf-8")

                # Default call: all 4 shots exported as AGY packs (NEVER silently Python-assembled)
                out_pending = generate_static_frame_prompts(
                    manifest, bible, lightings, prods, out_dir=l3_dir, profile=profile_id,
                )
                self.assertTrue(all(r["_frame_prompt_source"] == "agy_pending" for r in out_pending))
                self.assertTrue(all(not r.get("first_frame_prompt_en") for r in out_pending))

                pack_manifest = json.loads((l3_dir / "agy_frame_prompt_packs" / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(pack_manifest["pending_shot_count"], 4)
                # 4 shots * 2 frames = 8 images -> must split into 2 batches (<= 6 images each)
                self.assertEqual(pack_manifest["batch_count"], 2)
                self.assertTrue(all(b["image_count"] <= 6 for b in pack_manifest["batches"]))
                first_batch_ctx = json.loads(Path(pack_manifest["batches"][0]["context_json"]).read_text(encoding="utf-8"))
                self.assertIn("narrative_intent_zh", first_batch_ctx["shots"][0])
                self.assertIn("爆破震慑", first_batch_ctx["shots"][0]["narrative_intent_zh"])
                self.assertIn("Dynamic beat for s0", first_batch_ctx["shots"][0]["video_prompt_en"])

                # Write initial shots_l3.json as hist-run would
                shot_by_id = {s["shot_id"]: s for s in shots}
                historical_9x16._write_merged_production(
                    l3_dir, shot_by_id, out_pending, scene_lightings=lightings, episode_bible=bible, manifest=manifest,
                )

                # Fail-closed checks: .png leak and chain_from_prev without REUSE prefix must raise ValueError
                bad_leak = work_dir / "bad_leak.json"
                bad_leak.write_text(json.dumps({
                    "shot_id": "s0",
                    "recomposition_layout_zh": "测试",
                    "first_frame_delta_en": "Copy pose from s0_start.png directly",
                    "last_frame_delta_en": "Scout leans forward ready to sprint",
                }, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(ValueError):
                    ingest_agy_frame_prompts(work_dir, input_path=bad_leak, strict=False)

                bad_chain = work_dir / "bad_chain.json"
                bad_chain.write_text(json.dumps({
                    "shot_id": "s3",
                    "recomposition_layout_zh": "测试链式",
                    "first_frame_delta_en": "Freshly drawn starting frame without reuse prefix",
                    "last_frame_delta_en": "Scout completes turn",
                }, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(ValueError):
                    ingest_agy_frame_prompts(work_dir, input_path=bad_chain, strict=False)

                # Strict mode with zero results must fail-closed
                with self.assertRaises(RuntimeError):
                    ingest_agy_frame_prompts(work_dir, strict=True)

                # Write valid AGY subagent results into expected_result_json paths
                for b in pack_manifest["batches"]:
                    res_shots = []
                    for sid in b["shot_ids"]:
                        is_chained = sid == "s3"
                        res_shots.append({
                            "shot_id": sid,
                            "recomposition_layout_zh": f"{target_ar} AGY子代理直看原帧精写布局 {sid}",
                            "first_frame_delta_en": (
                                "REUSE_PREV_FINAL_LAST_FRAME: Reuse finalized previous last frame"
                                if is_chained
                                else f"AGY vision bespoke {target_ar} first frame for {sid} with tense posture"
                            ),
                            "last_frame_delta_en": f"AGY vision bespoke {target_ar} last frame progression for {sid}",
                        })
                    Path(b["expected_result_json"]).write_text(
                        json.dumps({"batch_id": b["batch_id"], "shots": res_shots}, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )

                summary = ingest_agy_frame_prompts(work_dir, strict=True)
                self.assertEqual(summary["status"], "complete")
                self.assertEqual(summary["completed_count"], 4)
                self.assertEqual(summary["pending_count"], 0)
                merged = json.loads((l3_dir / "shots_l3.json").read_text(encoding="utf-8"))
                self.assertIn("AGY vision bespoke", merged["shots"][0]["first_frame_prompt_en"])
                self.assertIn("cold steel dawn backlight", merged["shots"][0]["first_frame_prompt_en"])
                self.assertTrue(merged["shots"][3]["first_frame_prompt_en"].startswith("REUSE_PREV_FINAL_LAST_FRAME:"))

                # Re-running generate_static_frame_prompts with resume=True must hit AGY cache cleanly
                resumed = generate_static_frame_prompts(
                    manifest, bible, lightings, prods, out_dir=l3_dir, profile=profile_id, resume=True,
                )
                self.assertTrue(all(r["_frame_prompt_source"] == "agy_subagent_vision" for r in resumed))
                self.assertIn("AGY vision bespoke", resumed[0]["first_frame_prompt_en"])


if __name__ == "__main__":
    unittest.main()
