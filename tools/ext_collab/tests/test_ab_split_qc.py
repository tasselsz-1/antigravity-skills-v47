from __future__ import annotations


def setUpModule():
    from tools.ext_collab.tests._official_ledger_isolation import isolate_official_ledger

    isolate_official_ledger()

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

_TOOLS_DIR = Path(__file__).resolve().parents[2]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from ext_collab.ab_split_qc import (  # noqa: E402
    build_ab_split_filter_complex,
    build_ab_split_video,
    enforce_qc_gate,
    extract_ab_comparison_boards,
    review_static_keyframes_gpt,
    run_batch_qc,
    run_l4_0_local_preflight,
    run_shot_full_qc,
)
from ext_collab.adapters.base import (  # noqa: E402
    AdapterErrorCode,
    AdapterRequest,
    AdapterResponse,
    AdapterStopError,
    SessionHandle,
)
from ext_collab.ext_bridge import build_parser  # noqa: E402
from ext_collab.video_eye import VideoEyeClient, VideoEyeGuardrailError  # noqa: E402


class _FakeGPTVisionAdapter:
    """In-memory mock for OpenAIApiAdapter (api_vision / gpt-6.3-astra)."""

    backend_id = "openai_api"

    def __init__(self, responses: list[dict | Exception]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, AdapterRequest, SessionHandle | None]] = []
        self.closed = False

    def run(self, req: AdapterRequest, session: SessionHandle | None = None) -> AdapterResponse:
        self.calls.append(("run", req, session))
        item = self.responses.pop(0)
        sess = SessionHandle("openai_api", "openai_session:fake1", user_count=1, answer_count=1, model="gpt-6.3-astra", corrections=0)
        if isinstance(item, Exception):
            if isinstance(item, AdapterStopError) and item.session is None:
                item.session = sess
            raise item
        txt = "```json\n" + json.dumps(item, ensure_ascii=False) + "\n```"
        return AdapterResponse(txt, [item], "openai_api", "run_fake_1", {}, sess, "gpt-6.3-astra")

    def follow_up(self, session: SessionHandle, correction_prompt: str, req: AdapterRequest) -> AdapterResponse:
        self.calls.append(("follow_up", req, session))
        item = self.responses.pop(0)
        sess = SessionHandle("openai_api", session.url, user_count=2, answer_count=2, model="gpt-6.3-astra", corrections=1)
        txt = "```json\n" + json.dumps(item, ensure_ascii=False) + "\n```"
        return AdapterResponse(txt, [item], "openai_api", "run_fake_fix", {}, sess, "gpt-6.3-astra")

    def close(self) -> None:
        self.closed = True


class _FakeGeminiFilesAPI:
    def __init__(self) -> None:
        self.uploaded: list[str] = []
        self.deleted: list[str] = []

    def upload(self, *, file: str, config: dict) -> SimpleNamespace:
        name = f"files/qc_fake_{len(self.uploaded) + 1}"
        self.uploaded.append(name)
        return SimpleNamespace(
            name=name,
            uri=f"https://generativelanguage.googleapis.com/v1beta/{name}",
            mime_type=config.get("mime_type", "video/mp4"),
            state=SimpleNamespace(name="ACTIVE"),
        )

    def get(self, *, name: str) -> SimpleNamespace:
        return SimpleNamespace(
            name=name,
            uri=f"https://generativelanguage.googleapis.com/v1beta/{name}",
            mime_type="video/mp4",
            state=SimpleNamespace(name="ACTIVE"),
        )

    def delete(self, *, name: str) -> None:
        self.deleted.append(name)


class _FakeGeminiInteractionsAPI:
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            id="int_l4_2_fake",
            status="completed",
            outputs=[SimpleNamespace(type="text", text=json.dumps(self.payload, ensure_ascii=False))],
            usage=SimpleNamespace(
                total_input_tokens=6500,
                total_cached_tokens=1000,
                total_output_tokens=420,
                total_thought_tokens=310,
                total_tokens=7230,
            ),
        )


def _make_test_video(path: Path, *, width: int, height: int, duration: float, with_audio: bool) -> None:
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=25:duration={duration}",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={duration}"])
    cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast"])
    if with_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "128k"])
    cmd.append(str(path))
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"生成测试视频失败：{proc.stderr}")


class TestAbSplitQc(unittest.TestCase):
    def test_enforce_qc_gate_blocks_lenient_pass(self) -> None:
        # Model claims PASS, but gives lighting score=3 -> must override to FAIL + REDO_FRAMES
        lenient = {
            "shot_id": "shot_95b",
            "overall_pass": True,
            "verdict": "PASS",
            "scores": {
                "composition_and_no_crop": 5,
                "face_and_identity_stability": 4,
                "lighting_and_no_sticker_feel": 3,
                "motion_and_camera_curve_fidelity": 4,
                "physics_and_temporal_consistency": 4,
                "cleanliness_no_watermark_or_text": 5,
            },
            "defects": [
                {"severity": "P1_WARN", "category": "sticker_lighting", "detail": "脸部偏平"}
            ],
        }
        gated = enforce_qc_gate(lenient, stage_kind="l4_2")
        self.assertFalse(gated["overall_pass"])
        self.assertEqual(gated["verdict"], "REDO_FRAMES")
        self.assertTrue(gated["gate_overridden"])
        self.assertIn("lighting_and_no_sticker_feel", gated["low_score_dimensions"])

        # Model claims PASS with all scores=4, but includes P0_BLOCK -> must override
        p0_case = {
            "shot_id": "shot_88a",
            "overall_pass": True,
            "verdict": "PASS",
            "scores": {"anti_sticker_relighting": 4, "no_crop_and_vertical_expansion": 4},
            "defects": [
                {"target_frame": "last_frame", "severity": "P0_BLOCK", "category": "first_last_jump", "detail": "尾帧衣服变色"}
            ],
        }
        gated_kf = enforce_qc_gate(p0_case, stage_kind="static_keyframe")
        self.assertFalse(gated_kf["overall_pass"])
        self.assertEqual(gated_kf["verdict"], "REDO_LAST_FRAME")
        self.assertEqual(gated_kf["p0_block_count"], 1)

        # Clean pass stays PASS
        clean = {
            "shot_id": "shot_87",
            "overall_pass": True,
            "verdict": "PASS",
            "scores": {"anti_sticker_relighting": 5, "no_crop_and_vertical_expansion": 4, "first_to_last_continuity": None},
            "defects": [],
        }
        gated_ok = enforce_qc_gate(clean, stage_kind="static_keyframe")
        self.assertTrue(gated_ok["overall_pass"])
        self.assertEqual(gated_ok["verdict"], "PASS")
        self.assertFalse(gated_ok["gate_overridden"])

    def test_filter_complex_geometry_audio_and_timecode(self) -> None:
        fc = build_ab_split_filter_complex(
            shot_id="shot_95b",
            target_height=720,
            target_fps=25.0,
            orig_start=0.0,
            orig_end=7.24,
            gen_start=0.0,
            gen_end=7.00,
            aligned_duration=7.24,
            pad_gen_sec=0.24,
            include_audio=True,
            audio_input_idx=0,
            audio_start=0.0,
            audio_end=7.24,
            font_posix="C:/Windows/Fonts/consola.ttf",
            overlay_labels=True,
        )
        self.assertIn("scale=-2:720:flags=lanczos,setsar=1", fc)
        self.assertIn("tpad=stop_mode=clone:stop_duration=0.2400", fc)
        self.assertIn("hstack=inputs=2", fc)
        self.assertIn("pts\\:hms", fc)
        self.assertIn("C\\:/Windows/Fonts/consola.ttf", fc)
        self.assertIn("[0:a]atrim=start=0.0000:end=7.2400,asetpts=PTS-STARTPTS[aout]", fc)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg 与 ffprobe")
    def test_real_ffmpeg_ab_split_and_boards_and_full_qc_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            orig_mp4 = root / "orig_16x9.mp4"
            gen_mp4 = root / "gen_9x16.mp4"
            _make_test_video(orig_mp4, width=640, height=360, duration=1.5, with_audio=True)
            _make_test_video(gen_mp4, width=720, height=1280, duration=2.0, with_audio=False)

            # 1) Real AB split render with trim alignment & original audio retention
            split_out = root / "split.mp4"
            meta = build_ab_split_video(
                orig_mp4,
                gen_mp4,
                split_out,
                shot_id="shot_test_01",
                target_height=360,
                audio_source="orig",
            )
            self.assertTrue(split_out.is_file())
            self.assertEqual(meta["height"], 360)
            self.assertTrue(meta["aspect_ratio_preserved"])
            self.assertTrue(meta["audio_retained"])
            self.assertEqual(meta["audio_source"], "orig")
            self.assertAlmostEqual(meta["duration_sec"], 1.5, delta=0.15)

            # 2) Extract L4-1 high-res 2-up comparison boards
            boards = extract_ab_comparison_boards(split_out, root / "boards", shot_id="shot_test_01")
            self.assertEqual(len(boards["board_paths"]), 2)
            for bp in boards["board_paths"]:
                self.assertTrue(Path(bp).is_file())

            # Create dummy PNG frames for static keyframe QC test
            orig_first = Path(boards["frame_paths"][0])
            gen_first = Path(boards["frame_paths"][1])

            # 3) Static keyframe QC with 1-shot JSON repair via Fake GPT adapter
            bad_json_err = AdapterStopError(AdapterErrorCode.JSON_EXTRACT_FAILED, "extra prose")
            kf_ok_payload = {
                "shot_id": "shot_test_01",
                "overall_pass": True,
                "verdict": "PASS",
                "scores": {
                    "anti_sticker_relighting": 4,
                    "no_crop_and_vertical_expansion": 5,
                    "identity_and_era_fidelity": 4,
                    "first_to_last_continuity": None,
                    "scene_anchor_consistency": None,
                    "cleanliness_no_watermark_or_text": 5,
                },
                "defects": [],
                "summary_zh": "光影融合自然无贴纸感",
            }
            fake_gpt = _FakeGPTVisionAdapter([bad_json_err, kf_ok_payload])
            kf_res = review_static_keyframes_gpt(
                shot_id="shot_test_01",
                orig_first_16x9=orig_first,
                gen_first_9x16=gen_first,
                adapter=fake_gpt,  # type: ignore[arg-type]
            )
            self.assertTrue(kf_res["overall_pass"])
            self.assertEqual(kf_res["channel"], "api_vision")
            self.assertEqual(len(fake_gpt.calls), 2)
            self.assertEqual(fake_gpt.calls[1][0], "follow_up")

            # 4) Full two-tier shot QC (L4-1 PASS via GPT + L4-2 FAIL via Gemini 4 high+medium)
            l4_1_pass = {
                "shot_id": "shot_test_01",
                "overall_pass": True,
                "verdict": "PASS",
                "scores": {
                    "composition_and_no_crop": 5,
                    "face_and_identity_stability": 4,
                    "lighting_and_no_sticker_feel": 4,
                    "temporal_keyframe_consistency": 4,
                    "cleanliness_no_watermark_or_text": 5,
                },
                "defects": [],
                "summary_zh": "静态关键帧通过",
            }
            l4_2_fail = {
                "shot_id": "shot_test_01",
                "overall_pass": False,
                "verdict": "RETRY_VIDEO",
                "scores": {
                    "composition_and_no_crop": 5,
                    "face_and_identity_stability": 4,
                    "lighting_and_no_sticker_feel": 4,
                    "motion_and_camera_curve_fidelity": 2,
                    "physics_and_temporal_consistency": 3,
                    "cleanliness_no_watermark_or_text": 5,
                },
                "defects": [
                    {
                        "timestamp_sec": "0.6s-1.2s",
                        "severity": "P0_BLOCK",
                        "category": "camera_mismatch",
                        "detail": "右侧推进速度过慢且出现背景果冻晃动",
                        "fix_action": "强化 video_prompt_en 中 0.5-1.2s 急推镜头曲线并重生视频",
                    }
                ],
            }
            fake_files = _FakeGeminiFilesAPI()
            fake_inter = _FakeGeminiInteractionsAPI(l4_2_fail)
            fake_eye = VideoEyeClient(api_key="fake_key", usage_log_path=root / "usage.jsonl")
            fake_eye._client = SimpleNamespace(files=fake_files, interactions=fake_inter)

            gpt_for_full = _FakeGPTVisionAdapter([l4_1_pass])
            report = run_shot_full_qc(
                shot_id="shot_test_01",
                orig_video=orig_mp4,
                gen_video=gen_mp4,
                out_dir=root / "qc_out",
                target_height=360,
                shot_manifest_entry={"motion_analysis": {"motion_tier": "high_motion_or_flicker", "recommended_l3_fps": 5.5}},
                gpt_adapter=gpt_for_full,  # type: ignore[arg-type]
                eye=fake_eye,
            )
            self.assertFalse(report["overall_pass"])
            self.assertEqual(report["final_verdict"], "RETRY_VIDEO")
            self.assertTrue(report["l4_0_preflight"]["passed"])
            self.assertFalse(report["l4_0_short_circuited"])
            self.assertTrue(report["gate_summary"]["l4_1_static_pass"])
            self.assertFalse(report["gate_summary"]["l4_2_dynamic_pass"])
            self.assertEqual(report["gate_summary"]["p0_block_count"], 1)
            self.assertTrue((root / "qc_out" / "shot_test_01_qc_report.json").is_file())
            self.assertTrue((root / "qc_out" / "qc_report.json").is_file())

            # Assert L4-2 hard guardrails: high resolution + medium thinking + gemini-4-hydrogen + temp file deleted
            self.assertEqual(len(fake_inter.calls), 1)
            call_kw = fake_inter.calls[0]
            self.assertEqual(call_kw["model"], "gemini-4-hydrogen")
            self.assertEqual(call_kw["generation_config"]["thinking_level"], "medium")
            self.assertEqual(call_kw["input"][0]["resolution"], "high")
            self.assertEqual(call_kw["input"][0]["processing"]["content_layers"], ["frames"])
            self.assertAlmostEqual(call_kw["input"][0]["processing"]["fps"], 4.5, places=2)
            self.assertEqual(fake_files.deleted, ["files/qc_fake_1"])
            self.assertTrue(report["l4_2_dynamic_qc"]["temp_file_deleted"])

            # 5) Stop-on-L4-1-fail short-circuits L4-2 (0 extra Gemini calls)
            l4_1_fail = {
                "shot_id": "shot_test_02",
                "overall_pass": False,
                "verdict": "REDO_FRAMES",
                "scores": {
                    "composition_and_no_crop": 2,
                    "face_and_identity_stability": 3,
                    "lighting_and_no_sticker_feel": 2,
                    "temporal_keyframe_consistency": 4,
                    "cleanliness_no_watermark_or_text": 5,
                },
                "defects": [{"timestamp_sec": "0.10s", "severity": "P0_BLOCK", "category": "sticker_lighting", "detail": "棚拍平光贴纸感"}],
            }
            gpt_stop = _FakeGPTVisionAdapter([l4_1_fail])
            report_stop = run_shot_full_qc(
                shot_id="shot_test_02",
                orig_video=orig_mp4,
                gen_video=gen_mp4,
                out_dir=root / "qc_stop",
                target_height=360,
                stop_on_l4_1_fail=True,
                gpt_adapter=gpt_stop,  # type: ignore[arg-type]
                eye=fake_eye,
            )
            self.assertFalse(report_stop["overall_pass"])
            self.assertEqual(report_stop["final_verdict"], "REDO_FRAMES")
            self.assertIsNone(report_stop["l4_2_dynamic_qc"])
            self.assertTrue(bool(report_stop["gate_summary"]["l4_2_skipped_reason"]))
            self.assertEqual(len(fake_inter.calls), 1)  # still 1, not called again

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg 与 ffprobe")
    def test_l4_0_accepts_720p_and_1080p_rejects_invalid_geometry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for width, height, passed in (
                (720, 1280, True), (1080, 1920, True), (1280, 720, False), (360, 640, False),
            ):
                with self.subTest(width=width, height=height):
                    video = Path(td) / f"{width}x{height}.mp4"
                    _make_test_video(video, width=width, height=height, duration=0.6, with_audio=False)
                    report = run_l4_0_local_preflight(video)
                    self.assertIs(report["passed"], passed, report)
                    self.assertEqual((report["width"], report["height"]), (width, height))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg 与 ffprobe")
    def test_l4_0_rejects_black_and_still_frames_but_allows_subtle_night_motion(self) -> None:
        width, height = 720, 1280
        still_row = bytes([8, 9, 10, 11, 12]) * (width // 5)
        slight_shift_row = bytes([9, 10, 11, 12, 12]) * 72 + still_row[360:]
        with tempfile.TemporaryDirectory() as td:
            for name, rows, passed in (
                ("black", (bytes(width),) * 2, False),
                ("still", (still_row,) * 2, False),
                ("night_motion", (still_row, slight_shift_row), True),
            ):
                with self.subTest(name=name):
                    video = Path(td) / f"{name}.mkv"
                    frames = b"".join(rows[i % 2] * height for i in range(8))
                    subprocess.run([
                        "ffmpeg", "-y", "-loglevel", "error",
                        "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{width}x{height}",
                        "-r", "10", "-i", "pipe:0", "-c:v", "ffv1", str(video),
                    ], input=frames, capture_output=True, check=True)
                    report = run_l4_0_local_preflight(video)
                    self.assertIs(report["passed"], passed, report)
                    self.assertEqual(report["sampled_frames"], 8)
                    if name == "black":
                        self.assertEqual(report["black_frame_ratio"], 1.0)
                    elif name == "still":
                        self.assertEqual(report["max_adjacent_frame_diff"], 0.0)
                    else:
                        self.assertEqual(report["black_frame_ratio"], 0.0)
                        self.assertAlmostEqual(report["max_adjacent_frame_diff"], 0.4, delta=0.1)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg 与 ffprobe")
    def test_l4_0_duration_allows_implicit_veo_handles_but_checks_explicit_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orig, gen = Path(td) / "orig.mp4", Path(td) / "gen.mp4"
            _make_test_video(orig, width=640, height=360, duration=4.0, with_audio=False)
            _make_test_video(gen, width=720, height=1280, duration=8.0, with_audio=False)
            self.assertTrue(run_l4_0_local_preflight(gen, orig_video=orig)["passed"])
            self.assertFalse(run_l4_0_local_preflight(gen, expected_duration_sec=4.0)["passed"])

    def test_l4_0_reject_short_circuits_ab_split_and_both_model_calls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            broken = root / "bad.mp4"
            broken.write_bytes(b"unreadable video")
            gpt, eye = Mock(), Mock()
            with patch("ext_collab.ab_split_qc.build_ab_split_video") as split:
                report = run_shot_full_qc(
                    shot_id="bad", orig_video=broken, gen_video=broken, out_dir=root,
                    gpt_adapter=gpt, eye=eye,
                )
            self.assertFalse(report["l4_0_preflight"]["passed"])
            self.assertTrue(report["l4_0_short_circuited"])
            self.assertFalse(report["final_pass"])
            self.assertFalse(report["overall_pass"])
            self.assertEqual(report["final_verdict"], "RETRY_VIDEO")
            self.assertEqual(json.loads((root / "qc_report.json").read_text(encoding="utf-8")), report)
            split.assert_not_called()
            self.assertEqual(gpt.mock_calls, [])
            self.assertEqual(eye.mock_calls, [])

    def test_ext_bridge_cli_registers_phase2_commands(self) -> None:
        parser = build_parser()
        args1 = parser.parse_args([
            "hist-ab-split", "--shot-id", "shot_01",
            "--orig-video", "a.mp4", "--gen-video", "b.mp4", "--out-video", "c.mp4",
        ])
        self.assertEqual(args1.command, "hist-ab-split")
        self.assertEqual(args1.audio_source, "orig")

        args2 = parser.parse_args([
            "hist-qc-frames", "--shot-id", "shot_01",
            "--orig-first", "o1.png", "--gen-first", "g1.png",
        ])
        self.assertEqual(args2.command, "hist-qc-frames")
        self.assertEqual(args2.qc_channel, "api_vision")
        self.assertEqual(args2.reasoning_effort, "high")
        self.assertEqual(args2.gpt_model, "gpt-6.3-astra")

        args3 = parser.parse_args([
            "hist-qc-video", "--shot-id", "shot_01",
            "--orig-video", "a.mp4", "--gen-video", "b.mp4", "--out-dir", "out",
            "--force-l4-2", "--keep-audio-for-lipsync", "--service-tier", "standard", "--allow-standard-fallback",
        ])
        self.assertEqual(args3.command, "hist-qc-video")
        self.assertEqual(args3.gpt_reasoning_effort, "high")
        self.assertEqual(args3.l4_2_model, "gemini-4-hydrogen")
        self.assertEqual(args3.l4_2_thinking_level, "medium")
        self.assertTrue(args3.force_l4_2)
        self.assertTrue(args3.keep_audio_for_lipsync)
        self.assertEqual(args3.service_tier, "standard")
        self.assertTrue(args3.allow_standard_fallback)

        args4 = parser.parse_args([
            "hist-qc-batch", "--batch-json", "batch.json", "--out-dir", "out",
            "--qc-workers", "4", "--force-l4-2",
        ])
        self.assertEqual(args4.command, "hist-qc-batch")
        self.assertEqual(args4.gpt_reasoning_effort, "high")
        self.assertEqual(args4.qc_workers, 4)
        self.assertEqual(args4.service_tier, "flex")
        self.assertTrue(args4.force_l4_2)

    def test_explicit_cli_effort_and_batch_forwarding(self) -> None:
        parser = build_parser()
        video = parser.parse_args([
            "hist-qc-video", "--shot-id", "s1", "--orig-video", "a.mp4",
            "--gen-video", "b.mp4", "--out-dir", "out", "--gpt-reasoning-effort", "medium",
        ])
        self.assertEqual(video.gpt_reasoning_effort, "medium")

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "batch.json"
            manifest.write_text(json.dumps({"items": [
                {"shot_id": "s1", "orig_video": "a.mp4", "gen_video": "b.mp4"}
            ]}), encoding="utf-8")
            for effort, flags in (("high", []), ("medium", ["--gpt-reasoning-effort", "medium"]),
                                  ("xhigh", ["--gpt-reasoning-effort", "xhigh"])):
                args = parser.parse_args([
                    "hist-qc-batch", "--batch-json", str(manifest), "--out-dir", tmp,
                    "--skip-l4-2", *flags,
                ])
                with (
                    self.subTest(effort=effort),
                    patch("ext_collab.ab_split_qc.OpenAIApiAdapter") as adapter,
                    patch("ext_collab.ab_split_qc.run_shot_full_qc", return_value={
                        "shot_id": "s1", "overall_pass": True, "final_verdict": "PASS",
                        "report_path": "mock", "gate_summary": {"p0_block_count": 0},
                    }) as shot,
                    patch("builtins.print"),
                ):
                    self.assertEqual(args.func(args), 0)
                    adapter.assert_called_once_with(model_hint="gpt-6.3-astra", reasoning_effort=effort)
                    self.assertEqual(shot.call_args.kwargs["gpt_reasoning_effort"], effort)
                    self.assertIs(shot.call_args.kwargs["gpt_adapter"], adapter.return_value)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg 与 ffprobe")
    def test_l4_1_bypass_valve_lightweight_split_lipsync_and_batch_workers(self) -> None:
        from ext_collab.ab_split_qc import run_l4_2_dynamic_qc

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            orig_mp4 = root / "orig.mp4"
            gen_mp4 = root / "gen.mp4"
            _make_test_video(orig_mp4, width=640, height=360, duration=1.2, with_audio=True)
            _make_test_video(gen_mp4, width=720, height=1280, duration=1.2, with_audio=False)

            l4_1_high_pass = {
                "shot_id": "calm_01",
                "overall_pass": True,
                "verdict": "PASS",
                "scores": {
                    "composition_and_no_crop": 5,
                    "face_and_identity_stability": 4,
                    "lighting_and_no_sticker_feel": 5,
                    "temporal_keyframe_consistency": 4,
                    "cleanliness_no_watermark_or_text": 5,
                },
                "defects": [],
                "summary_zh": "高分通过",
            }
            l4_2_ok = {
                "shot_id": "calm_01",
                "overall_pass": True,
                "verdict": "PASS",
                "scores": {
                    "composition_and_no_crop": 5,
                    "face_and_identity_stability": 5,
                    "lighting_and_no_sticker_feel": 4,
                    "motion_and_camera_curve_fidelity": 4,
                    "physics_and_temporal_consistency": 4,
                    "cleanliness_no_watermark_or_text": 5,
                },
                "defects": [],
            }
            fake_files = _FakeGeminiFilesAPI()
            fake_inter = _FakeGeminiInteractionsAPI(l4_2_ok)
            fake_eye = VideoEyeClient(api_key="fake_key", usage_log_path=root / "usage.jsonl")
            fake_eye._client = SimpleNamespace(files=fake_files, interactions=fake_inter)

            # 1) Non-high-risk shot with high L4-1 bypasses L4-2 & uses lightweight no-audio split
            rep_bypass = run_shot_full_qc(
                shot_id="calm_01", orig_video=orig_mp4, gen_video=gen_mp4, out_dir=root / "bypass",
                target_height=1080,
                shot_manifest_entry={"has_dialogue": False, "motion_analysis": {"motion_tier": "standard"}},
                gpt_adapter=_FakeGPTVisionAdapter([l4_1_high_pass]),  # type: ignore[arg-type]
                eye=fake_eye,
            )
            self.assertTrue(rep_bypass["overall_pass"])
            self.assertIsNone(rep_bypass["l4_2_dynamic_qc"])
            self.assertEqual(rep_bypass["gate_summary"]["l4_2_skipped_reason"], "L4-1 高分非高危直通")
            self.assertEqual(len(fake_inter.calls), 0)
            self.assertEqual(rep_bypass["ab_split_video"]["height"], 720)
            self.assertFalse(rep_bypass["ab_split_video"]["audio_retained"])

            # 2) Close-up or dialogue shot is high-risk -> runs L4-2 in flex tier even on high L4-1
            rep_high_risk = run_shot_full_qc(
                shot_id="cu_01", orig_video=orig_mp4, gen_video=gen_mp4, out_dir=root / "high_risk",
                target_height=360,
                shot_manifest_entry={"has_dialogue": False, "shot_scale": "close_up"},
                gpt_adapter=_FakeGPTVisionAdapter([{**l4_1_high_pass, "shot_id": "cu_01"}]),  # type: ignore[arg-type]
                eye=fake_eye,
            )
            self.assertTrue(rep_high_risk["overall_pass"])
            self.assertIsNotNone(rep_high_risk["l4_2_dynamic_qc"])
            self.assertEqual(len(fake_inter.calls), 1)
            self.assertEqual(fake_inter.calls[0].get("service_tier"), "flex")

            # 3) --force-l4-2 disables bypass on non-high-risk shot
            rep_forced = run_shot_full_qc(
                shot_id="calm_forced", orig_video=orig_mp4, gen_video=gen_mp4, out_dir=root / "forced",
                target_height=360, l4_2_bypass_on_high_l4_1=False,
                shot_manifest_entry={"has_dialogue": False},
                gpt_adapter=_FakeGPTVisionAdapter([{**l4_1_high_pass, "shot_id": "calm_forced"}]),  # type: ignore[arg-type]
                eye=fake_eye,
            )
            self.assertIsNotNone(rep_forced["l4_2_dynamic_qc"])
            self.assertEqual(len(fake_inter.calls), 2)

            # 4) L4-2 rejects default keep_audio=True, allows explicit allow_audio_for_lipsync=True
            split_path = Path(rep_bypass["ab_split_video"]["path"])
            with self.assertRaises(VideoEyeGuardrailError):
                run_l4_2_dynamic_qc(shot_id="calm_01", ab_split_video=split_path, keep_audio=True, eye=fake_eye)
            lip = run_l4_2_dynamic_qc(
                shot_id="calm_01", ab_split_video=split_path, allow_audio_for_lipsync=True, eye=fake_eye,
            )
            self.assertEqual(lip["content_layers"], ["frames", "audio"])

            # 5) run_batch_qc with qc_workers=2 preserves deterministic order and JSONL progress
            batch_json = root / "batch.json"
            batch_json.write_text(json.dumps({
                "episode_id": "ep_batch",
                "items": [
                    {"shot_id": "b1", "orig_video": str(orig_mp4), "gen_video": str(gen_mp4), "target_height": 360},
                    {"shot_id": "b2", "orig_video": str(orig_mp4), "gen_video": str(gen_mp4), "target_height": 360},
                ],
            }), encoding="utf-8")
            with (
                patch("ext_collab.ab_split_qc.OpenAIApiAdapter", side_effect=lambda **_: _FakeGPTVisionAdapter([
                    {**l4_1_high_pass, "shot_id": "b1"},
                    {**l4_1_high_pass, "shot_id": "b2"},
                ])),
                patch("ext_collab.ab_split_qc.VideoEyeClient", return_value=fake_eye),
            ):
                summary = run_batch_qc(batch_json, root / "batch_out", qc_workers=2)
            self.assertEqual(summary["total_shots"], 2)
            self.assertEqual(summary["passed_shots"], ["b1", "b2"])
            prog_lines = (root / "batch_out" / "qc_progress.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(prog_lines), 2)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg 与 ffprobe")
    def test_dynamic_aspect_ratio_labels_and_l4_0_preflight(self) -> None:
        fc_default = build_ab_split_filter_complex(
            shot_id="s01",
            target_height=360,
            target_fps=24.0,
            orig_start=0.0,
            orig_end=1.0,
            gen_start=0.0,
            gen_end=1.0,
            aligned_duration=1.0,
        )
        self.assertIn("A ORIG 16\\:9 | s01", fc_default)
        self.assertIn("B GEN 9\\:16 | s01", fc_default)

        fc_landscape = build_ab_split_filter_complex(
            shot_id="s02",
            target_height=360,
            target_fps=24.0,
            orig_start=0.0,
            orig_end=1.0,
            gen_start=0.0,
            gen_end=1.0,
            aligned_duration=1.0,
            orig_aspect_label="16:9",
            gen_aspect_label="16:9",
        )
        self.assertIn("A ORIG 16\\:9 | s02", fc_landscape)
        self.assertIn("B GEN 16\\:9 | s02", fc_landscape)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid_16x9 = root / "gen_16x9.mp4"
            vid_9x16 = root / "gen_9x16.mp4"
            _make_test_video(vid_16x9, width=1280, height=720, duration=1.5, with_audio=False)
            _make_test_video(vid_9x16, width=720, height=1280, duration=1.5, with_audio=False)

            rep_ok = run_l4_0_local_preflight(vid_16x9, expected_aspect_ratio="16:9")
            self.assertTrue(rep_ok["passed"], rep_ok)
            self.assertEqual(rep_ok["expected_aspect_ratio"], "16:9")
            self.assertEqual(rep_ok["inferred_aspect_ratio"], "16:9")

            rep_bad = run_l4_0_local_preflight(vid_9x16, expected_aspect_ratio="16:9")
            self.assertFalse(rep_bad["passed"], rep_bad)
            self.assertTrue(any("16:9 横屏" in r for r in rep_bad["hard_fail_reasons"]), rep_bad)

            with self.assertRaises(ValueError):
                run_l4_0_local_preflight(vid_16x9, expected_aspect_ratio="bad-ratio")

        parser = build_parser()
        args = parser.parse_args([
            "hist-qc-video", "--shot-id", "s02",
            "--orig-video", "a.mp4", "--gen-video", "b.mp4", "--out-dir", "out",
            "--orig-aspect", "16:9", "--expected-aspect", "16:9",
        ])
        self.assertEqual(args.orig_aspect, "16:9")
        self.assertEqual(args.expected_aspect, "16:9")

    def test_semantic_mismatch_veto_and_l4_1_high_risk_non_bypass(self) -> None:
        from ext_collab.ab_split_qc import _compact_context_block, _is_high_risk_shot, _should_bypass_l4_2

        # 1) Technical scores all 5/5 + model claims PASS, but semantic_mismatch present -> MUST override to FAIL
        lenient_semantic_video = {
            "shot_id": "segment_67",
            "overall_pass": True,
            "verdict": "PASS",
            "scores": {
                "composition_and_no_crop": 5,
                "face_and_identity_stability": 5,
                "lighting_and_no_sticker_feel": 5,
                "temporal_keyframe_consistency": 5,
                "narrative_meaning_fidelity": 5,
                "cleanliness_no_watermark_or_text": 5,
            },
            "defects": [
                {
                    "timestamp_sec": "1.0s-4.0s",
                    "severity": "P1_WARN",
                    "category": "semantic_mismatch",
                    "detail": "结构干净但难民只是淡定蹲在篱笆后，未表现爆破冲击震落苏州河的因果",
                    "fix_action": "REDO_FRAMES 重绘含河堤落差与爆破冲击的锚点帧再走多图 r2v",
                }
            ],
        }
        gated_v = enforce_qc_gate(lenient_semantic_video, stage_kind="l4_1", shot_id="segment_67")
        self.assertFalse(gated_v["overall_pass"])
        self.assertEqual(gated_v["verdict"], "REDO_FRAMES")
        self.assertEqual(gated_v["semantic_mismatch_count"], 1)
        self.assertTrue(gated_v["gate_overridden"])

        # 2) Static keyframe semantic_mismatch routes to target_frame redo even with technical scores 5/5
        lenient_semantic_kf = {
            "shot_id": "segment_68",
            "overall_pass": True,
            "verdict": "PASS",
            "scores": {"anti_sticker_relighting": 5, "identity_and_era_fidelity": 5},
            "defects": [
                {
                    "target_frame": "first_frame",
                    "severity": "P0_BLOCK",
                    "category": "semantic_mismatch",
                    "detail": "抹掉左下角测距仪导致视觉瞬移且神态平静无起跑意图",
                }
            ],
        }
        gated_kf = enforce_qc_gate(lenient_semantic_kf, stage_kind="static_keyframe", shot_id="segment_68")
        self.assertFalse(gated_kf["overall_pass"])
        self.assertEqual(gated_kf["verdict"], "REDO_FIRST_FRAME")
        self.assertEqual(gated_kf["semantic_mismatch_count"], 1)

        # 3) Core causal / emotional-turn / trajectory / cross-space shots MUST NOT bypass L4-2 on high L4-1 scores
        clean_l4_1 = {
            "overall_pass": True,
            "p0_block_count": 0,
            "p1_warn_count": 0,
            "semantic_mismatch_count": 0,
            "scores": {"composition_and_no_crop": 5, "narrative_meaning_fidelity": 5},
        }
        self.assertTrue(_should_bypass_l4_2(clean_l4_1, {}, {}))
        for prod_flag in (
            {"is_semantic_high_risk": True},
            {"has_causal_action": True},
            {"has_emotional_turn": True},
            {"has_complex_trajectory": True},
            {"is_cross_space_transition": True},
            {"narrative_risk": "causal"},
        ):
            self.assertTrue(_is_high_risk_shot({}, prod_flag), prod_flag)
            self.assertFalse(_should_bypass_l4_2(clean_l4_1, {}, prod_flag), prod_flag)

        # 4) Context block forwards narrative_intent_zh / causal_context_zh / narration_cue
        ctx = _compact_context_block(
            shot_id="segment_68",
            shot_production={
                "narrative_intent_zh": "保留测距仪证明仍在阵地，震惊转头后立即起跑救人",
                "causal_context_zh": "承接67镜气浪震落难民，触发70镜冲下河堤",
                "narration_cue": "气浪把难民震进了苏州河。",
            },
        )
        self.assertIn("narrative_intent_zh", ctx)
        self.assertIn("causal_context_zh", ctx)
        self.assertIn("narration_cue", ctx)

    def test_l4_0_catches_handles_motion_inversion_and_start_frame_overwrite(self) -> None:
        import cv2
        import numpy as np

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) Handles motion inversion (like seg68): first 1.2s frozen statue, tail 1.2-3.6s intense motion
            inv_vid = root / "handles_inverted.mp4"
            fps = 25.0
            w, h = 720, 1280
            writer = cv2.VideoWriter(str(inv_vid), cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
            static_bg = np.full((h, w, 3), (60, 80, 90), dtype=np.uint8)
            cv2.rectangle(static_bg, (200, 300), (520, 900), (140, 160, 180), -1)
            for i in range(int(3.6 * fps)):
                t = i / fps
                fr = static_bg.copy()
                if t >= 1.4:
                    shift = int((t - 1.4) * 260) % 400
                    cv2.circle(fr, (160 + shift, 600), 140, (240, 240, 30), -1)
                writer.write(fr)
            writer.release()

            rep_inv = run_l4_0_local_preflight(inv_vid, effective_keep_window_sec=1.2)
            self.assertFalse(rep_inv["passed"], rep_inv)
            self.assertTrue(rep_inv["handles_motion_inversion"], rep_inv)
            self.assertTrue(any("动量倒挂" in r for r in rep_inv["hard_fail_reasons"]), rep_inv)

            # 2) Start frame overwrite check (like seg70 r2v f000 overwrite)
            active_vid = root / "active.mp4"
            writer2 = cv2.VideoWriter(str(active_vid), cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
            f0_frame = None
            for i in range(int(2.0 * fps)):
                fr = np.full((h, w, 3), (30, 50, 70), dtype=np.uint8)
                cv2.rectangle(fr, (100 + i * 6, 300), (260 + i * 6, 700), (200, 210, 220), -1)
                if i == 0:
                    f0_frame = fr.copy()
                writer2.write(fr)
            writer2.release()

            good_ref = root / "good_f0.png"
            bad_ref = root / "bad_f0.png"
            cv2.imwrite(str(good_ref), f0_frame)
            bad_img = np.full((h, w, 3), (235, 225, 210), dtype=np.uint8)
            cv2.circle(bad_img, (360, 640), 260, (10, 20, 230), -1)
            cv2.imwrite(str(bad_ref), bad_img)

            rep_match = run_l4_0_local_preflight(active_vid, start_frame_ref=good_ref)
            self.assertTrue(rep_match["passed"], rep_match)
            self.assertFalse(rep_match["start_frame_overwrite"])

            rep_over = run_l4_0_local_preflight(active_vid, start_frame_ref=bad_ref)
            self.assertFalse(rep_over["passed"], rep_over)
            self.assertTrue(rep_over["start_frame_overwrite"], rep_over)
            self.assertTrue(any("首帧" in r for r in rep_over["hard_fail_reasons"]), rep_over)

    def test_hist_ab_preview_concats_reel_and_codex_static_qc(self) -> None:
        from ext_collab.ab_split_qc import build_ab_preview_reel, review_static_keyframes_gpt

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            orig1 = root / "o1.mp4"
            gen1 = root / "g1.mp4"
            orig2 = root / "o2.mp4"
            gen2 = root / "g2.mp4"
            _make_test_video(orig1, width=640, height=360, duration=1.0, with_audio=True)
            _make_test_video(gen1, width=720, height=1280, duration=1.0, with_audio=False)
            _make_test_video(orig2, width=640, height=360, duration=1.0, with_audio=True)
            _make_test_video(gen2, width=720, height=1280, duration=1.0, with_audio=False)

            batch_file = root / "batch.json"
            batch_file.write_text(json.dumps({
                "shots": [
                    {"shot_id": "shot_01", "scene_id": "SC01", "orig_video": str(orig1), "gen_video": str(gen1)},
                    {"shot_id": "shot_02", "scene_id": "SC01", "orig_video": str(orig2), "gen_video": str(gen2)},
                ]
            }), encoding="utf-8")
            reel = root / "ep_preview.mp4"
            summary = build_ab_preview_reel(batch_file, out_video=reel, out_dir=root / "parts")
            self.assertEqual(summary["api_cost_usd"], 0.0)
            self.assertEqual(summary["total_shots"], 2)
            self.assertEqual(summary["l4_0_failed_count"], 0)
            self.assertTrue(reel.is_file() and reel.stat().st_size > 1000)
            self.assertTrue((root / "parts" / "ab_preview_manifest.json").is_file())

            # Codex desktop subscription static keyframe QC ($0.00 marginal cash)
            img_a = root / "a.png"
            img_b = root / "b.png"
            img_a.write_bytes(b"\x89PNG\r\n\x1a\nmockA")
            img_b.write_bytes(b"\x89PNG\r\n\x1a\nmockB")
            seen_payloads: list[dict] = []

            def _fake_codex(payload: dict) -> dict:
                seen_payloads.append(payload)
                return {
                    "shot_id": "shot_01",
                    "overall_pass": True,
                    "verdict": "PASS",
                    "scores": {
                        "anti_sticker_relighting": 5,
                        "no_crop_and_vertical_expansion": 5,
                        "identity_and_era_fidelity": 4,
                        "first_to_last_continuity": None,
                        "scene_anchor_consistency": None,
                        "cleanliness_no_watermark_or_text": 5,
                    },
                    "defects": [],
                    "summary_zh": "光场自然无贴纸感",
                }

            qc_res = review_static_keyframes_gpt(
                shot_id="shot_01", orig_first_16x9=img_a, gen_first_9x16=img_b,
                qc_channel="codex_sol_bridge", codex_runner=_fake_codex,
            )
            self.assertTrue(qc_res["overall_pass"])
            self.assertEqual(qc_res["channel"], "codex_sol_bridge")
            self.assertEqual(qc_res["backend"], "codex_sol_bridge")
            self.assertEqual(len(seen_payloads), 1)
            self.assertEqual(seen_payloads[0]["model"], "gpt-6.2-sol")

        # Verify explicit desktop compatibility and the hist-ab-preview command
        parser = build_parser()
        kf_args = parser.parse_args(["hist-qc-frames", "--shot-id", "s1", "--orig-first", "a.png", "--gen-first", "b.png", "--qc-channel", "codex_sol_bridge"])
        self.assertEqual(kf_args.qc_channel, "codex_sol_bridge")
        prev_args = parser.parse_args(["hist-ab-preview", "--batch-json", "b.json", "--out-video", "out.mp4"])
        self.assertEqual(prev_args.command, "hist-ab-preview")


if __name__ == "__main__":
    unittest.main()
