from __future__ import annotations

import copy
import inspect
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

TOOLS_DIR = Path(__file__).resolve().parents[2]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from ext_collab.common import (
    is_vertical_aspect_ratio,
    normalize_aspect_ratio,
    resolve_effective_aspect_request,
    resolve_episode_paths,
    resolve_explicit_project_aspect_ratio,
    resolve_project_aspect_preference,
    resolve_project_aspect_ratio,
    write_json_atomic,
)
from ext_collab.p1_lint import (
    _check_stage_a_unit,
    _check_video_track,
    _check_visual_spec_and_prompt,
    lint_episode_p1,
)
from ext_collab.p1_pack import pack_w2_part
from ext_collab.launch_board import (
    cleanup_trapped_board_chrome,
    _custom_profile_chrome_pids,
    _find_trapped_board_chrome_pids,
)
from ext_collab.agent_board import _build_gemini_official_telemetry

import ext_collab.launch_board as launch_board


ASPECT_RATIO_CODES = (
    "ASPECT_RATIO_MISMATCH",
    "ASPECT_RATIO_MISSING",
    "ASPECT_RATIO_PROMPT_CONFLICT",
)
VEO_CODES = (
    "VEO_INVALID_DURATION",
    "VEO_4S_6S_INGREDIENTS_FORBIDDEN",
)


def _diagnostic_text(value):
    """兼容字符串、字典及诊断对象组成的错误列表。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(
            f"{key}: {_diagnostic_text(item)}" for key, item in value.items()
        )
    if isinstance(value, (list, tuple, set)):
        return "\n".join(_diagnostic_text(item) for item in value)
    return str(value)


def _call_with_context(function, context):
    """按形参名绑定，兼容检查函数的位置参数及仅限关键字参数。"""
    positional = []
    keywords = {}
    signature = inspect.signature(function)

    for name, parameter in signature.parameters.items():
        if parameter.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue

        if name not in context:
            if parameter.default is not inspect.Parameter.empty:
                continue
            raise AssertionError(
                f"测试夹具未提供 {function.__name__} 的必需参数 {name!r}；"
                f"当前签名为 {signature}"
            )

        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            positional.append(context[name])
        else:
            keywords[name] = context[name]

    return function(*positional, **keywords)


def _check_context(value, errors, *, paths=None, target="9:16"):
    return {
        "unit": value,
        "seg": value,
        "u": value,
        "track": value,
        "video_track": value,
        "item": value,
        "data": value,
        "banned_names": [],
        "errors": errors,
        "errs": errors,
        "issues": errors,
        "problems": errors,
        "warnings": [],
        "where": "test",
        "context": "test",
        "label": "test",
        "prefix": "test",
        "location": "test",
        "path": "test",
        "unit_id": value.get("unit_id", "U001"),
        "shot_id": value.get("shot_id", "S001"),
        "index": 0,
        "idx": 0,
        "paths": paths,
        "target_aspect_ratio": target,
        "expected_aspect_ratio": target,
        "project_aspect_ratio": target,
        "aspect_ratio": target,
        "require_aspect_ratio_field": True,
        "require_aspect_ratio": True,
        "require_visual_spec": True,
    }


def _run_check(function, value, *, paths=None, target="9:16"):
    errors = []
    context = _check_context(value, errors, paths=paths, target=target)
    result = _call_with_context(function, context)
    return _diagnostic_text([errors, result])


def _stage_a_unit(aspect_ratio="9:16", prompt_ratio="9:16 vertical"):
    prompt = (
        f"1) Reference Mapping & Format: Standalone character portrait in {prompt_ratio} framing. "
        "2) Camera & Horizon: Eye-level medium close-up, centered horizon, 50mm lens, timecode 00:05. "
        "3) Subject Identity, Bone Structure & Pose: STRICTLY 1 PERSON(S), bareheaded young man standing still. "
        "4) Spatial Layers & Cleanliness: Clean solid pure #FFFFFF white backdrop, zero props. "
        "5) Lighting & Style: Soft directional film lighting, bleach bypass cinema texture, strictly no watermarks."
    )
    return {
        "unit_id": "角色01_甲_肖像",
        "type": "character_portrait",
        "wave": 1,
        "wave_label": "Wave 1",
        "target_path": "分集/第01集/人物/角色01_甲_肖像.png",
        "aspect_ratio": aspect_ratio,
        "exact_person_count": 1,
        "image_refs": [],
        "image_prompt": prompt,
        "visual_spec": {
            "camera_and_horizon": f"Eye-level medium close-up, {prompt_ratio}",
            "spatial_layers": {
                "foreground": "none",
                "midground": "single portrait subject",
                "background": "100% solid pure #FFFFFF white backdrop",
            },
            "lighting_vector": "soft key from front-left",
            "exact_person_count": 1,
            "subjects_inventory": [
                {
                    "identity_or_garment": "plain grey tunic",
                    "grid_pos": "center",
                    "torso_angle": "front",
                    "left_hand": "out of frame",
                    "right_hand": "out of frame",
                    "gaze_target": "camera",
                }
            ],
        },
    }


def _video_track(
    *,
    model="Veo 3.1 Lite",
    duration=8,
    mode="Frames",
    characters=None,
    prompt="9:16 vertical，固定镜头，角色站在门边，时间码00:04",
):
    return {
        "track_id": "V001",
        "unit_id": "U001",
        "shot_id": "S001",
        "shot_ids": ["S001"],
        "model": model,
        "model_route": model,
        "video_model": model,
        "video_mode": mode,
        "gen_duration_sec": duration,
        "duration_sec": duration,
        "start_sec": 0.0,
        "end_sec": float(duration),
        "characters": [] if characters is None else list(characters),
        "aspect_ratio": "9:16",
        "video_prompt": prompt,
    }


class TemporaryEpisodeTestCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.root = Path(temporary_directory.name)
        self.project_dir = self.root / "测试项目"
        self.episode_dir = self.project_dir / "第01集"
        self.episode_dir.mkdir(parents=True)
        self.paths = resolve_episode_paths(self.episode_dir)

    def write_registry(self, value=None):
        registry_path = (
            self.project_dir / "全局设定" / "全剧世界观与角色注册表.json"
        )
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            registry_path,
            {"aspect_ratio": "9:16"} if value is None else value,
        )
        return registry_path

    def assertNoCodes(self, diagnostics, codes):
        text = _diagnostic_text(diagnostics)
        for code in codes:
            with self.subTest(unexpected_code=code):
                self.assertNotIn(code, text, text)


class TestAspectRatioLintGates(TemporaryEpisodeTestCase):
    def test_explicit_ratio_requires_project_configuration(self):
        self.assertIsNone(resolve_explicit_project_aspect_ratio(self.paths))

        self.write_registry()
        self.assertEqual(
            resolve_explicit_project_aspect_ratio(self.paths), "9:16"
        )
        self.assertEqual(resolve_project_aspect_ratio(self.paths), "9:16")

    def test_stage_a_rejects_mismatched_ratio(self):
        diagnostics = _run_check(
            _check_stage_a_unit,
            _stage_a_unit(aspect_ratio="16:9"),
            paths=self.paths,
        )
        self.assertIn("ASPECT_RATIO_MISMATCH", diagnostics)

    def test_stage_a_requires_ratio_field(self):
        unit = _stage_a_unit()
        del unit["aspect_ratio"]

        diagnostics = _run_check(
            _check_stage_a_unit, unit, paths=self.paths
        )
        self.assertIn("ASPECT_RATIO_MISSING", diagnostics)

    def test_stage_a_rejects_conflicting_prompt_in_both_directions(self):
        for target, conflicting in (
            ("9:16", "16:9 widescreen"),
            ("16:9", "9:16 vertical"),
        ):
            with self.subTest(target=target, conflicting=conflicting):
                unit = _stage_a_unit(
                    aspect_ratio=target, prompt_ratio=conflicting
                )
                diagnostics = _run_check(
                    _check_stage_a_unit,
                    unit,
                    paths=self.paths,
                    target=target,
                )
                self.assertIn("ASPECT_RATIO_PROMPT_CONFLICT", diagnostics)

    def test_stage_a_accepts_vertical_prompt_with_timecode(self):
        unit = _stage_a_unit()
        self.assertIn("00:05", unit["image_prompt"])
        self.assertNotIn("16:9", unit["image_prompt"])

        diagnostics = _run_check(
            _check_stage_a_unit, unit, paths=self.paths
        )
        self.assertNoCodes(diagnostics, ASPECT_RATIO_CODES)

    def test_video_prompt_ratio_and_timecode(self):
        for prompt, expected_conflict in (
            ("16:9 widescreen，固定镜头", True),
            ("9:16 vertical，固定镜头，时间码00:04", False),
        ):
            with self.subTest(prompt=prompt):
                diagnostics = _run_check(
                    _check_video_track,
                    _video_track(prompt=prompt),
                    paths=self.paths,
                )
                if expected_conflict:
                    self.assertIn(
                        "ASPECT_RATIO_PROMPT_CONFLICT", diagnostics
                    )
                else:
                    self.assertNoCodes(diagnostics, ASPECT_RATIO_CODES)


class TestVeoRoutingAndAutopilotPayload(TemporaryEpisodeTestCase):



    def test_veo_rejects_unsupported_durations(self):
        for duration in (3, 5, 7):
            with self.subTest(duration=duration):
                diagnostics = _run_check(
                    _check_video_track,
                    _video_track(duration=duration),
                    paths=self.paths,
                )
                self.assertIn("VEO_INVALID_DURATION", diagnostics)

    def test_veo_short_clips_reject_ingredients_or_characters(self):
        for duration in (4, 6):
            for mode, characters in (
                ("Ingredients", []),
                ("Frames", ["角色01"]),
                ("Ingredients", ["角色01"]),
            ):
                with self.subTest(
                    duration=duration,
                    mode=mode,
                    characters=characters,
                ):
                    diagnostics = _run_check(
                        _check_video_track,
                        _video_track(
                            duration=duration,
                            mode=mode,
                            characters=characters,
                        ),
                        paths=self.paths,
                    )
                    self.assertIn(
                        "VEO_4S_6S_INGREDIENTS_FORBIDDEN",
                        diagnostics,
                    )

    def test_veo_short_frames_without_characters_are_allowed(self):
        for duration in (4, 6):
            with self.subTest(duration=duration):
                diagnostics = _run_check(
                    _check_video_track,
                    _video_track(
                        duration=duration,
                        mode="Frames",
                        characters=[],
                    ),
                    paths=self.paths,
                )
                self.assertNoCodes(diagnostics, VEO_CODES)

    def test_veo_eight_second_ingredients_are_allowed(self):
        diagnostics = _run_check(
            _check_video_track,
            _video_track(
                duration=8,
                mode="Ingredients",
                characters=["角色01"],
            ),
            paths=self.paths,
        )
        self.assertNoCodes(diagnostics, VEO_CODES)

    def test_omni_five_second_ingredients_are_allowed(self):
        diagnostics = _run_check(
            _check_video_track,
            _video_track(
                model="Omni Flash 1.2",
                duration=5,
                mode="Ingredients",
                characters=["角色01"],
            ),
            paths=self.paths,
        )
        self.assertNoCodes(diagnostics, VEO_CODES)


class TestW2CachePrefixThreshold(TemporaryEpisodeTestCase):
    def test_two_parts_share_identical_long_project_prefix(self):
        self.write_registry()
        video_path = self.episode_dir / "正片母本_CFR.mp4"
        video_path.touch()

        shots = [
            {
                "shot_id": "S001",
                "start_sec": 0.0,
                "end_sec": 5.0,
                "duration_sec": 5.0,
            },
            {
                "shot_id": "S002",
                "start_sec": 5.0,
                "end_sec": 10.0,
                "duration_sec": 5.0,
            },
        ]
        parts = [
            {
                "part_index": 1,
                "part_total": 2,
                "position_label": "Part 1/2",
                "start_sec": 0.0,
                "end_sec": 5.0,
                "duration_sec": 5.0,
                "episode_total_sec": 10.0,
                "shot_ids": ["S001"],
                "shots": [shots[0]],
            },
            {
                "part_index": 2,
                "part_total": 2,
                "position_label": "Part 2/2",
                "start_sec": 5.0,
                "end_sec": 10.0,
                "duration_sec": 5.0,
                "episode_total_sec": 10.0,
                "shot_ids": ["S002"],
                "shots": [shots[1]],
            },
        ]
        registry = {"aspect_ratio": "9:16"}
        asr = {"segments": [], "text": ""}
        snapshots = copy.deepcopy((shots, parts, registry, asr))

        payloads = [
            pack_w2_part(
                self.paths,
                part,
                all_shots=shots,
                asr_json=asr,
                reg_json=registry,
                prior_state=None,
                video_path=video_path,
                locked_cuts=None,
            )
            for part in parts
        ]
        p1, p2 = payloads
        prefix1 = p1["cache_prefix_text"]
        prefix2 = p2["cache_prefix_text"]
        manifest1 = json.loads(Path(p1["upload_list"]).read_text(encoding="utf-8"))
        manifest2 = json.loads(Path(p2["upload_list"]).read_text(encoding="utf-8"))

        self.assertIsInstance(prefix1, str)
        self.assertIsInstance(prefix2, str)
        self.assertEqual(prefix1, prefix2)
        self.assertEqual(prefix1.encode("utf-8"), prefix2.encode("utf-8"))
        self.assertGreaterEqual(len(prefix1), 9000)
        self.assertIn("9:16", prefix1)
        self.assertEqual(manifest1["target_aspect_ratio"], "9:16")
        self.assertEqual(manifest2["target_aspect_ratio"], "9:16")
        self.assertEqual((shots, parts, registry, asr), snapshots)


class TestLaunchBoardChromeCleanup(TemporaryEpisodeTestCase):
    @staticmethod
    def _process(pid, command_line, *, parent_name="", visible=False):
        return {
            "pid": pid,
            "name": "chrome.exe",
            "parent_pid": 0,
            "parent_name": parent_name,
            "command_line": command_line,
            "cmdline": command_line,
            "visible": visible,
            "ProcessId": pid,
            "ParentProcessId": 0,
            "Name": "chrome.exe",
            "CommandLine": command_line,
        }

    def _cleanup(self, processes, visible_pids):
        killed = []

        def fake_kill(pid):
            killed.append(pid)
            return True

        with ExitStack() as stack:
            stack.enter_context(patch("ext_collab.launch_board.os.name", "nt"))
            stack.enter_context(patch("ext_collab.launch_board.time.sleep"))
            result = cleanup_trapped_board_chrome(
                desktop_checker=lambda: (True, "ok"),
                visible_pids_getter=lambda: set(visible_pids),
                process_lister=lambda: copy.deepcopy(processes),
                killer=fake_kill,
            )

        return result, killed

    def test_custom_profile_is_never_killed(self):
        for parent_name in ("", "python.exe"):
            with self.subTest(parent_name=parent_name):
                processes = [
                    self._process(
                        57160,
                        r'chrome.exe --user-data-dir=C:\Users\tester\profile_flow',
                        visible=True,
                    ),
                    self._process(
                        61216,
                        "chrome.exe --new-window "
                        "http://127.0.0.1:18765/board",
                        parent_name=parent_name,
                    ),
                ]
                result, killed = self._cleanup(processes, {57160})
                self.assertEqual(result, [61216])
                self.assertNotIn(57160, killed)
                self.assertEqual(killed, [61216])

    def test_visible_default_profile_aborts_cleanup(self):
        processes = [
            self._process(
                57160,
                r"chrome.exe --user-data-dir=C:\Users\tester\profile_flow",
                visible=True,
            ),
            self._process(
                61216,
                "chrome.exe --new-window http://127.0.0.1:18765/board",
                parent_name="python.exe",
            ),
            self._process(
                11111,
                "chrome.exe https://example.invalid/",
                visible=True,
            ),
        ]
        result, killed = self._cleanup(processes, {57160, 11111})
        self.assertEqual(result, [])
        self.assertEqual(killed, [])


class TestAgentBoardPerEpisodeTelemetry(TemporaryEpisodeTestCase):
    @staticmethod
    def _event(episode, *, cached, is_followup=False):
        return {
            "worker": "gemini_official",
            "status": "done",
            "episode": episode,
            "model": "gemini-4-neon",
            "tokens": {
                "input": 10000,
                "cached": cached,
                "output": 500,
                "thought": 100,
                "is_followup": is_followup,
            },
        }

    def _mixed_events(self):
        return [
            self._event("第02集", cached=0),
            self._event("第03集", cached=2000),
            self._event("第02集", cached=0, is_followup=True),
            self._event("第03集", cached=8000, is_followup=True),
        ]

    def test_active_episode_isolates_turn1_and_followup(self):
        events = self._mixed_events()
        before = copy.deepcopy(events)

        telemetry = _build_gemini_official_telemetry(
            events, active_episode="第03集"
        )

        self.assertEqual(telemetry["scope"], "episode")
        self.assertEqual(telemetry["episode"], "第03集")
        self.assertEqual(telemetry["total_runs"], 2)
        self.assertEqual(telemetry["turn1_runs"], 1)
        self.assertEqual(telemetry["followup_runs"], 1)
        self.assertAlmostEqual(telemetry["turn1_cache_hit_ratio"], 0.2)
        self.assertAlmostEqual(telemetry["followup_cache_hit_ratio"], 0.8)
        self.assertAlmostEqual(telemetry["cache_hit_ratio"], 0.5)
        self.assertEqual(events, before)

    def test_missing_active_episode_falls_back_to_all_events(self):
        telemetry = _build_gemini_official_telemetry(
            self._mixed_events(), active_episode="第99集"
        )

        self.assertEqual(telemetry["scope"], "all")
        self.assertEqual(telemetry["total_runs"], 4)
        self.assertEqual(telemetry["turn1_runs"], 2)
        self.assertEqual(telemetry["followup_runs"], 2)
        self.assertAlmostEqual(telemetry["cache_hit_ratio"], 0.25)

    def test_only_completed_official_events_contribute(self):
        events = self._mixed_events()
        ignored = [
            self._event("第03集", cached=10000),
            self._event("第03集", cached=10000),
            self._event("第03集", cached=10000),
        ]
        ignored[0]["worker"] = "other_worker"
        ignored[1]["status"] = "running"
        del ignored[2]["tokens"]

        telemetry = _build_gemini_official_telemetry(
            events + ignored, active_episode="第03集"
        )

        self.assertEqual(telemetry["total_runs"], 2)
        self.assertAlmostEqual(telemetry["turn1_cache_hit_ratio"], 0.2)
        self.assertAlmostEqual(telemetry["followup_cache_hit_ratio"], 0.8)


class TestAspectContractIntegration(TemporaryEpisodeTestCase):
    def test_normalize_and_vertical_delegate_to_aspect_contract(self):
        self.assertEqual(normalize_aspect_ratio("9：16"), "9:16")
        self.assertEqual(normalize_aspect_ratio("16x9"), "16:9")
        self.assertEqual(normalize_aspect_ratio("9×16"), "9:16")
        self.assertIsNone(normalize_aspect_ratio("auto"))
        self.assertIsNone(normalize_aspect_ratio(169))
        self.assertTrue(is_vertical_aspect_ratio("9:16"))
        self.assertFalse(is_vertical_aspect_ratio("16:9"))

    def test_project_preference_preserves_0agy_precedence_and_tracks_conflicts(self):
        # 1) Unconfigured -> None (never fabricates default)
        empty = resolve_project_aspect_preference(self.paths)
        self.assertIsNone(empty.aspect_ratio)
        self.assertEqual(empty.source, "none")

        # 2) Fallback to core AspectContract file (分集索引.json) when 0agy files absent
        ep_index = self.paths.work_dir / "分集索引.json"
        write_json_atomic(ep_index, {"aspect_ratio": "3:4"})
        from_index = resolve_project_aspect_preference(self.paths)
        self.assertEqual(from_index.aspect_ratio, "3:4")
        self.assertEqual(from_index.source, "work_dir.episode_index")

        # 3) style_and_cast (incl. visual_genes.镜) overrides episode_index
        style_path = self.paths.work_dir / "style_and_cast.json"
        write_json_atomic(style_path, {"visual_genes": {"镜": "16:9 宽银幕"}})
        from_style = resolve_project_aspect_preference(self.paths)
        self.assertEqual(from_style.aspect_ratio, "16:9")
        self.assertEqual(from_style.source, "work_dir.style_and_cast")

        # 4) episode_director_bible overrides style_and_cast
        bible_path = self.paths.work_dir / "episode_director_bible.json"
        write_json_atomic(bible_path, {"aspect_ratio": "9:16"})
        from_bible = resolve_project_aspect_preference(self.paths)
        self.assertEqual(from_bible.aspect_ratio, "9:16")
        self.assertEqual(from_bible.source, "work_dir.episode_director_bible")

        # 5) global registry has highest precedence and records conflict warning
        self.write_registry({"project": {"aspect_ratio": "21:9"}})
        from_reg = resolve_project_aspect_preference(self.paths)
        self.assertEqual(from_reg.aspect_ratio, "21:9")
        self.assertEqual(from_reg.source, "project.global_registry")
        self.assertTrue(any("冲突" in w for w in from_reg.warnings), from_reg.warnings)

    def test_effective_aspect_request_supports_explicit_and_profile_overrides(self):
        self.write_registry({"aspect_ratio": "16:9"})

        # Profile overrides project preference
        req_profile = resolve_effective_aspect_request(
            self.paths, profile="historical_9x16"
        )
        self.assertEqual(req_profile.aspect_ratio, "9:16")
        self.assertTrue(req_profile.explicit_override)
        self.assertEqual(req_profile.source, "profile(historical_9x16)")
        self.assertEqual(
            resolve_project_aspect_ratio(self.paths, profile="historical_9x16"), "9:16"
        )

        # Explicit aspect overrides profile and records conflict warning
        req_explicit = resolve_effective_aspect_request(
            self.paths, explicit_aspect="16:9", profile="historical_9x16"
        )
        self.assertEqual(req_explicit.aspect_ratio, "16:9")
        self.assertTrue(req_explicit.explicit_override)
        self.assertEqual(req_explicit.source, "explicit_aspect")
        self.assertTrue(
            any("ASPECT_OVERRIDE_CONFLICT" in w for w in req_explicit.warnings),
            req_explicit.warnings,
        )

        # Invalid explicit aspect fails fast
        with self.assertRaises(ValueError):
            resolve_effective_aspect_request(self.paths, explicit_aspect="not-a-ratio")


if __name__ == "__main__":
    unittest.main()
