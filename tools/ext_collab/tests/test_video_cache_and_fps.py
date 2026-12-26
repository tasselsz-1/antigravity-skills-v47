from __future__ import annotations


def setUpModule():
    from tools.ext_collab.tests._official_ledger_isolation import isolate_official_ledger

    isolate_official_ledger()

import argparse
import asyncio
import dataclasses
import inspect
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_type_hints
from unittest import mock


TOOLS_DIR = Path(__file__).resolve().parents[2]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from ext_collab import ext_desk, p1_pack
from ext_collab.adapters import gemini_api_adapter


EPISODE = "第01集"
API_KEY_SENTINEL = "UNIT_TEST_API_KEY_DO_NOT_LOG"
PROMPT_SENTINEL = "UNIT_TEST_PRIVATE_PROMPT_DO_NOT_LOG"
VIDEO_SENTINEL = b"UNIT_TEST_PRIVATE_VIDEO_DO_NOT_LOG"
PART_ONE_BRIEF = "PART_ONE_BRIEF: establish the locked observatory."
PART_TWO_BRIEF = "PART_TWO_BRIEF: reveal the hidden transmitter."
SEGMENT_ONE_TEXT = "SEGMENT_ONE_ONLY: Mara opens the brass door."
SEGMENT_TWO_TEXT = "SEGMENT_TWO_ONLY: Ivo activates the transmitter."
VISUAL_STYLE = "Restrained cinematic realism with amber practical lighting."
SHARED_CHARACTER = "Mara: silver braid, navy field coat, observant expression."
SHARED_SCENE_MASTER = "Observatory: brass telescope, circular skylight, stone floor."
SHARED_CONTEXT = (
    "Maintain screen direction, wardrobe, architecture, lighting, and prop "
    "continuity throughout this episode. "
) * 20


class Record(dict):
    """A small fake SDK value supporting attribute and mapping access."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def model_dump(self, **_: Any) -> dict[str, Any]:
        return dict(self)

    def to_dict(self) -> dict[str, Any]:
        return dict(self)


def _value(obj: Any, name: str) -> Any:
    return obj[name] if isinstance(obj, Mapping) else getattr(obj, name)


def _invoke(function: Any, values: Mapping[str, Any]) -> Any:
    """Bind known fixture values without silently dropping required arguments."""
    signature = inspect.signature(function)
    args: list[Any] = []
    kwargs: dict[str, Any] = {}

    for name, parameter in signature.parameters.items():
        if parameter.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue

        if name not in values:
            if parameter.default is inspect.Parameter.empty:
                raise AssertionError(
                    f"No fixture value for required parameter "
                    f"{function.__qualname__}.{name}{signature}"
                )
            continue

        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            args.append(values[name])
        else:
            kwargs[name] = values[name]

    result = function(*args, **kwargs)
    if inspect.isawaitable(result):
        return asyncio.run(result)
    return result


def _walk(value: Any):
    yield value
    if isinstance(value, Mapping):
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _walk(child)


def _strings(value: Any) -> list[str]:
    return [item for item in _walk(value) if isinstance(item, str)]


def _find_resolver():
    for module in (p1_pack, ext_desk):
        resolver = getattr(module, "resolve_episode_paths", None)
        if callable(resolver):
            return resolver
    raise AssertionError(
        "resolve_episode_paths must be available from a module under test."
    )


def _path_fields(paths: Any) -> dict[str, Any]:
    if isinstance(paths, Mapping):
        return dict(paths)
    if dataclasses.is_dataclass(paths):
        return {
            field.name: getattr(paths, field.name)
            for field in dataclasses.fields(paths)
        }
    if hasattr(paths, "_asdict"):
        return dict(paths._asdict())
    return vars(paths)


class OfflineEpisodeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        temporary = tempfile.TemporaryDirectory(prefix="ext_collab_video_test_")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project_dir = self.root / "project"
        self.project_dir.mkdir()
        self.board_file = self.root / "board-events.jsonl"

        env_patcher = mock.patch.dict(
            os.environ,
            {
                "GEMINI_API_KEY": API_KEY_SENTINEL,
                "GOOGLE_API_KEY": API_KEY_SENTINEL,
                "EXT_COLLAB_BOARD_EVENTS_FILE": str(self.board_file),
            },
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        for target in (
            "socket.create_connection",
            "socket.socket.connect",
            "socket.socket.connect_ex",
        ):
            patcher = mock.patch(
                target,
                side_effect=AssertionError("Network access is forbidden in unit tests"),
            )
            patcher.start()
            self.addCleanup(patcher.stop)

        sleep_patcher = mock.patch("time.sleep", return_value=None)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

        self.paths = _find_resolver()(
            project_dir=self.project_dir,
            episode=EPISODE,
        )
        self.analysis_dir = Path(_value(self.paths, "analysis_dir"))
        self.work_dir = Path(_value(self.paths, "work_dir"))
        self.delivery_dir = Path(_value(self.paths, "delivery_dir"))

        for directory in (
            self.analysis_dir,
            self.work_dir,
            self.delivery_dir,
            self.delivery_dir / "原视频段落",
            self.analysis_dir / "ref_clean_frames",
        ):
            directory.mkdir(parents=True, exist_ok=True)

        self.video_path = self.delivery_dir / "原视频段落" / "part_01.mp4"
        self.video_path.write_bytes(VIDEO_SENTINEL)
        self._write_episode_sources()

    def _write_episode_sources(self) -> None:
        self.parts = [
            {
                "id": "part_01",
                "part_id": "part_01",
                "part_no": 1,
                "part_index": 0,
                "part_number": 1,
                "total_parts": 2,
                "brief": PART_ONE_BRIEF,
                "part_brief": PART_ONE_BRIEF,
                "start_sec": 0,
                "end_sec": 15,
                "video_path": str(self.video_path),
                "micro_scene_ids": ["ms_01"],
            },
            {
                "id": "part_02",
                "part_id": "part_02",
                "part_no": 2,
                "part_index": 1,
                "part_number": 2,
                "total_parts": 2,
                "brief": PART_TWO_BRIEF,
                "part_brief": PART_TWO_BRIEF,
                "start_sec": 15,
                "end_sec": 30,
                "video_path": str(self.video_path),
                "micro_scene_ids": ["ms_02"],
            },
        ]
        self.segments = [
            {
                "id": "seg_01",
                "segment_id": "seg_01",
                "micro_scene_id": "ms_01",
                "start_sec": 0,
                "end_sec": 15,
                "description": SEGMENT_ONE_TEXT,
                "text": SEGMENT_ONE_TEXT,
                "is_golden_15s": False,
                "is_climax": False,
            },
            {
                "id": "seg_02",
                "segment_id": "seg_02",
                "micro_scene_id": "ms_02",
                "start_sec": 15,
                "end_sec": 30,
                "description": SEGMENT_TWO_TEXT,
                "text": SEGMENT_TWO_TEXT,
                "is_golden_15s": False,
                "is_climax": False,
            },
        ]
        self.micro_scenes = [
            {
                "id": f"ms_{number:02d}",
                "micro_scene_id": f"ms_{number:02d}",
                "scene_id": "scene_01",
                "part_id": f"part_{number:02d}",
                "start_sec": (number - 1) * 15,
                "end_sec": number * 15,
                "segment_ids": [segment["id"]],
                "segments": [segment],
                "brief": self.parts[number - 1]["brief"],
                "is_golden_15s": False,
                "is_climax": False,
            }
            for number, segment in enumerate(self.segments, 1)
        ]
        self.episode_sources = {
            "schema_version": 1,
            "episode": EPISODE,
            "episode_id": EPISODE,
            "title": "The Observatory",
            "duration_sec": 30,
            "fps": 3,
            "visual_style_en": VISUAL_STYLE,
            "episode_summary": SHARED_CONTEXT,
            "synopsis": SHARED_CONTEXT,
            "characters": [
                {
                    "id": "char_mara",
                    "name": "Mara",
                    "description": SHARED_CHARACTER,
                    "description_en": SHARED_CHARACTER,
                }
            ],
            "scene_masters": [
                {
                    "id": "scene_01",
                    "scene_id": "scene_01",
                    "description": SHARED_SCENE_MASTER,
                    "description_en": SHARED_SCENE_MASTER,
                }
            ],
            "parts": self.parts,
            "micro_scenes": self.micro_scenes,
            "segments": self.segments,
        }

        json_paths = {
            self.analysis_dir / "episode_analysis.json",
            self.analysis_dir / "analysis.json",
            self.analysis_dir / "episode_plan.json",
            self.analysis_dir / "episode_sources.json",
            self.analysis_dir / "micro_scenes.json",
            self.analysis_dir / "segments.json",
            self.analysis_dir / "characters.json",
            self.analysis_dir / "scene_masters.json",
            self.work_dir / "episode_sources.json",
            self.work_dir / "episode_plan.json",
            self.work_dir / "parts.json",
            self.work_dir / "micro_scenes.json",
        }
        for field_value in _path_fields(self.paths).values():
            if isinstance(field_value, (str, Path)):
                path = Path(field_value)
                if path.suffix.lower() == ".json":
                    json_paths.add(path)

        encoded = json.dumps(self.episode_sources, ensure_ascii=False, indent=2)
        for path in json_paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(encoded, encoding="utf-8")

        for name in ("episode.md", "episode_brief.md", "analysis.md"):
            (self.analysis_dir / name).write_text(
                f"# {EPISODE}\n\n{SHARED_CONTEXT}\n",
                encoding="utf-8",
            )

    def fixture_arguments(self) -> dict[str, Any]:
        return {
            "project_dir": self.project_dir,
            "project_root": self.project_dir,
            "episode": EPISODE,
            "episode_id": EPISODE,
            "paths": self.paths,
            "episode_paths": self.paths,
            "analysis_dir": self.analysis_dir,
            "work_dir": self.work_dir,
            "delivery_dir": self.delivery_dir,
            "output_dir": self.work_dir,
            "out_dir": self.work_dir,
            "sources": self.episode_sources,
            "episode_sources": self.episode_sources,
            "episode_data": self.episode_sources,
            "data": self.episode_sources,
        }

    def board_events(self) -> list[dict[str, Any]]:
        if not self.board_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.board_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


class VideoFpsValidationTests(unittest.TestCase):
    def test_accepts_supported_fps_and_auto(self) -> None:
        for fps in (1, 2, 3, 4, 1.5, 3.5, None):
            with self.subTest(fps=fps):
                gemini_api_adapter._validate_video_fps(fps)

    def test_rejects_invalid_fps_including_bool_and_nan(self) -> None:
        for fps in (0, 0.5, 4.1, 24, -1, True, float("nan")):
            with self.subTest(fps=repr(fps)):
                with self.assertRaises(ValueError):
                    gemini_api_adapter._validate_video_fps(fps)


class GeminiApiAdapterTests(OfflineEpisodeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.usage = SimpleNamespace(
            total_input_tokens=10000,
            total_cached_tokens=7500,
            total_output_tokens=1200,
            total_thought_tokens=500,
            total_tool_use_tokens=300,
        )
        self.completed = self.interaction("completed")
        self.client = mock.Mock(name="offline_gemini_client")
        self.client.interactions.create.return_value = self.completed
        self.client.interactions.get.return_value = self.completed

        uploaded = Record(
            name="files/offline-video",
            uri="https://offline.invalid/files/offline-video",
            mime_type="video/mp4",
            state=Record(name="ACTIVE"),
        )
        self.client.files.upload.return_value = uploaded
        self.client.files.get.return_value = uploaded
        self.client_factory = mock.Mock(return_value=self.client)

    def interaction(self, status: str) -> Record:
        return Record(
            id="interaction-offline-001",
            status=status,
            output_text='{"ok": true, "result": "offline"}' if status == "completed" else "",
            outputs=(
                [Record(type="text", text='{"ok": true, "result": "offline"}')]
                if status == "completed"
                else []
            ),
            usage=self.usage,
            error=None,
        )

    def make_adapter(self, *, emit_board_events: bool | None = None):
        kwargs: dict[str, Any] = {"client_factory": self.client_factory}
        if emit_board_events is not None:
            kwargs["emit_board_events"] = emit_board_events
        return gemini_api_adapter.GeminiApiAdapter(**kwargs)

    def invoke_adapter(self, adapter: Any, metadata: dict[str, Any]) -> Any:
        method = next(
            (
                getattr(adapter, name)
                for name in ("run", "generate", "execute", "complete")
                if callable(getattr(adapter, name, None))
            ),
            None,
        )
        self.assertIsNotNone(method, "GeminiApiAdapter has no request entry point")

        attachment = Record(
            path=self.video_path,
            file_path=self.video_path,
            local_path=self.video_path,
            name=self.video_path.name,
            filename=self.video_path.name,
            kind="video",
            type="video",
            media_type="video",
            mime_type="video/mp4",
        )
        request_values = {
            "request_id": "request-offline-001",
            "task_id": "task-offline-001",
            "stage": "w2",
            "model": "gemini-4-hydrogen",
            "model_id": "gemini-4-hydrogen",
            "prompt_text": PROMPT_SENTINEL,
            "prompt": PROMPT_SENTINEL,
            "metadata": {
                "model": "gemini-4-hydrogen",
                "video_fps": 3,
                "media_resolution": "high",
                **metadata,
            },
            "attachments": [self.video_path],
            "expected_json_blocks": 1,
            "model_hint": "gemini-4-hydrogen",
            "media": [attachment],
            "media_files": [attachment],
            "files": [attachment],
            "inputs": [attachment],
            "media_paths": [self.video_path],
            "input_paths": [self.video_path],
            "video_paths": [self.video_path],
            "video_path": self.video_path,
            "output_dir": self.work_dir,
            "timeout_s": 1,
            "timeout_seconds": 1,
        }
        request: Any = Record(request_values)

        try:
            hints = get_type_hints(method)
        except (NameError, TypeError):
            hints = {}

        parameters = [
            parameter
            for parameter in inspect.signature(method).parameters.values()
            if parameter.kind
            not in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            )
        ]
        self.assertTrue(parameters, "Adapter entry point must accept a request")
        request_type = hints.get(parameters[0].name)

        if inspect.isclass(request_type) and request_type not in (
            object,
            dict,
            Mapping,
        ):
            request = _invoke(request_type, request_values)
        else:
            exported_type = getattr(gemini_api_adapter, "AdapterRequest", None)
            if inspect.isclass(exported_type):
                request = _invoke(exported_type, request_values)

        arguments = {
            **self.fixture_arguments(),
            "req": request,
            "request": request,
            parameters[0].name: request,
        }
        result = _invoke(method, arguments)
        success = (
            result.get("success")
            if isinstance(result, Mapping)
            else getattr(result, "success", None)
        )
        if success is not None:
            self.assertTrue(success, repr(result))
        return result

    def create_kwargs(self) -> dict[str, Any]:
        self.client.interactions.create.assert_called()
        return self.client.interactions.create.call_args_list[0].kwargs

    def video_parts(self, kwargs: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        return [
            item
            for item in _walk(kwargs["input"])
            if isinstance(item, Mapping) and item.get("type") == "video"
        ]

    def test_cache_prefix_is_system_instruction_and_only_dynamic_prompt_is_sent(
        self,
    ) -> None:
        prefix = "Stable shared episode context.\n" * 60
        dynamic = "Describe only part 1 of 2."
        result = self.invoke_adapter(
            self.make_adapter(),
            {
                "cache_prefix_text": prefix,
                "dynamic_prompt_text": dynamic,
            },
        )

        kwargs = self.create_kwargs()
        self.assertEqual(kwargs["system_instruction"], prefix)
        input_strings = _strings(kwargs["input"])
        self.assertTrue(input_strings)
        self.assertTrue(input_strings[-1].endswith(dynamic))
        self.assertNotIn(PROMPT_SENTINEL, input_strings)
        self.assertNotIn(PROMPT_SENTINEL, json.dumps(kwargs["input"]))
        self.assertEqual(
            _value(result, "artifacts")["cache_prefix_chars"],
            len(prefix),
        )

    def test_missing_cache_metadata_preserves_legacy_input_order(self) -> None:
        self.invoke_adapter(self.make_adapter(), {})
        kwargs = self.create_kwargs()

        self.assertNotIn("system_instruction", kwargs)
        items = kwargs["input"]
        self.assertIsInstance(items, list)
        self.assertEqual(len(items), 3)
        self.assertTrue(
            any(
                text.startswith("[Attached file 1:")
                for text in _strings(items[0])
            )
        )
        self.assertEqual(items[1]["type"], "video")
        self.assertIn(PROMPT_SENTINEL, _strings(items[2]))

    def test_agentic_video_uses_background_polling_without_fps(self) -> None:
        self.client.interactions.create.return_value = self.interaction(
            "in_progress"
        )
        self.client.interactions.get.return_value = self.completed

        result = self.invoke_adapter(
            self.make_adapter(),
            {
                "video_processing": "agentic",
                "video_fps": 3,
                "media_resolution": "high",
            },
        )

        kwargs = self.create_kwargs()
        self.assertIs(kwargs["background"], True)
        videos = self.video_parts(kwargs)
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]["processing"], "agentic")
        self.assertEqual(videos[0]["resolution"], "high")
        self.assertNotIn("fps", videos[0])
        self.client.interactions.create.assert_called_once()
        self.client.interactions.get.assert_called_once_with(
            id="interaction-offline-001"
        )
        self.assertIsNotNone(result)

    def test_usage_reports_cached_tokens_and_cache_hit_ratio(self) -> None:
        result = self.invoke_adapter(self.make_adapter(), {})
        usage = _value(result, "artifacts")["usage"]

        self.assertEqual(usage["total_cached_tokens"], 7500)
        self.assertEqual(usage["cache_hit_ratio"], 0.75)

    def test_opt_in_board_event_has_cache_telemetry_and_no_secrets(self) -> None:
        self.invoke_adapter(
            self.make_adapter(emit_board_events=True),
            {
                "cache_prefix_text": "Shared cache prefix. " * 100,
                "dynamic_prompt_text": "Inspect the attached video.",
            },
        )

        events = self.board_events()
        official_events = [
            event
            for event in events
            if "gemini_official" in _strings(event)
        ]
        self.assertTrue(official_events, events)

        done_events = [e for e in official_events if e.get("status") == "done"]
        running_events = [e for e in official_events if e.get("status") == "running"]
        self.assertTrue(done_events, official_events)
        self.assertTrue(running_events, official_events)
        self.assertEqual(running_events[0].get("run_id"), done_events[-1].get("run_id"))

        event = done_events[-1]
        self.assertEqual(event.get("worker"), "gemini_official")
        self.assertEqual((event.get("tokens") or {}).get("cached"), 7500)
        self.assertIn("cache=75.0%", str(event.get("output_preview") or ""))

        serialized = self.board_file.read_text(encoding="utf-8")
        for secret in (
            API_KEY_SENTINEL,
            PROMPT_SENTINEL,
            VIDEO_SENTINEL.decode("ascii"),
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, serialized)

    def test_default_client_factory_configuration_does_not_emit_board_events(
        self,
    ) -> None:
        adapter = gemini_api_adapter.GeminiApiAdapter(
            client_factory=self.client_factory
        )
        self.invoke_adapter(adapter, {})
        self.assertEqual(self.board_events(), [])


class PromptPackCacheTests(OfflineEpisodeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.all_shots = [
            {"shot_id": "shot_01", "start_sec": 0.0, "end_sec": 15.0, "duration": 15.0, "hsv_sim_first_mid": 0.95, "hsv_sim_mid_last": 0.94},
            {"shot_id": "shot_02", "start_sec": 15.0, "end_sec": 30.0, "duration": 15.0, "hsv_sim_first_mid": 0.94, "hsv_sim_mid_last": 0.93},
        ]
        self.asr_json = {
            "segments": [
                {"start": 1.0, "end": 10.0, "text": PART_ONE_BRIEF},
                {"start": 16.0, "end": 26.0, "text": PART_TWO_BRIEF},
            ]
        }
        self.reg_json = {"world": SHARED_CONTEXT, "characters": [{"name": "Mara", "desc": SHARED_CHARACTER}]}
        (self.analysis_dir / "物理切点清单.json").write_text(
            json.dumps({"shots": self.all_shots}, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (self.work_dir / "asr_transcript.json").write_text(
            json.dumps(self.asr_json, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (self.delivery_dir / "原视频段落" / "segment_01.mp4").write_bytes(VIDEO_SENTINEL)
        (self.delivery_dir / "原视频段落" / "segment_02.mp4").write_bytes(VIDEO_SENTINEL)
        (self.analysis_dir / "ref_clean_frames" / "seg_01_shot_01_first_净参考.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        (self.analysis_dir / "ref_clean_frames" / "seg_02_shot_02_first_净参考.jpg").write_bytes(b"\xff\xd8\xff\xd9")

        bible = {
            "episode": EPISODE,
            "episode_title": "The Observatory",
            "flow_tier": "paid",
            "p4_profile": "flow",
            "visual_style_constitution": {"visual_style_en": VISUAL_STYLE},
            "lighting_and_color_bible": {"palette": "cool silver"},
            "routing_policy": {"default": "Omni Flash 1.2"},
            "characters": [{"role_id": "C01", "new_name": "Mara", "desc": SHARED_CHARACTER}],
            "scenes": [{"scene_id": "S01", "master_path": f"中间文件/在制工作区/{EPISODE}/场景_{SHARED_SCENE_MASTER}.png"}],
            "micro_scenes": [
                {"micro_scene_id": "ms_01", "title": "Opening", "segments": ["segment_01"], "is_golden_15s": False, "is_climax": False},
                {"micro_scene_id": "ms_02", "title": "Second", "segments": ["segment_02"], "is_golden_15s": False, "is_climax": False},
            ],
            "segments": [
                {"segment": "segment_01", "shot_ids": ["shot_01"], "start_sec": 0.0, "end_sec": 15.0, "duration_sec": 15.0, "beat_summary_zh": SEGMENT_ONE_TEXT, "characters": ["C01_Mara"]},
                {"segment": "segment_02", "shot_ids": ["shot_02"], "start_sec": 15.0, "end_sec": 30.0, "duration_sec": 15.0, "beat_summary_zh": SEGMENT_TWO_TEXT, "characters": ["C01_Mara"]},
            ],
        }
        style_cast = {
            "episode": EPISODE,
            "visual_style_en": VISUAL_STYLE,
            "characters": {
                "C01_Mara": {
                    "role_id": "C01",
                    "new_name": "Mara",
                    "description": SHARED_CHARACTER,
                    "portrait_path": f"中间文件/在制工作区/{EPISODE}/C01_Mara_肖像.png",
                    "subject_path": f"中间文件/在制工作区/{EPISODE}/C01_Mara_主体.png",
                }
            },
            "scenes": {
                "S01": {"master_path": f"中间文件/在制工作区/{EPISODE}/场景_{SHARED_SCENE_MASTER}.png"}
            },
        }
        (self.work_dir / "episode_director_bible.json").write_text(json.dumps(bible, ensure_ascii=False, indent=2), encoding="utf-8")
        (self.work_dir / "style_and_cast.json").write_text(json.dumps(style_cast, ensure_ascii=False, indent=2), encoding="utf-8")

    def pack_w2(self, number: int) -> Mapping[str, Any]:
        shot = self.all_shots[number - 1]
        part = {
            "part_index": number,
            "part_total": 2,
            "position_label": f"第{number}段",
            "start_sec": shot["start_sec"],
            "end_sec": shot["end_sec"],
            "duration_sec": shot["duration"],
            "shots": [shot],
            "shot_ids": [shot["shot_id"]],
            "episode_total_sec": 30.0,
            "episode_total_shots": 2,
        }
        return p1_pack.pack_w2_part(
            self.paths,
            part,
            all_shots=self.all_shots,
            asr_json=self.asr_json,
            reg_json=self.reg_json,
            video_path=self.video_path,
        )

    def pack_w3(self, number: int) -> Mapping[str, Any]:
        ms_id = f"ms_{number:02d}"
        return p1_pack.pack_w3_chunk(self.paths, ms_id, [f"segment_{number:02d}"])

    def markdown(self, packed: Mapping[str, Any]) -> str:
        self.assertIn("pack_md", packed)
        markdown = packed["pack_md"]
        candidate = Path(markdown) if isinstance(markdown, (str, Path)) else None
        if candidate is not None and candidate.is_file():
            markdown = candidate.read_text(encoding="utf-8")
        self.assertIsInstance(markdown, str)
        self.assertTrue(markdown.strip())
        return markdown

    def test_w2_parts_share_byte_identical_substantial_cache_prefix(self) -> None:
        first = self.pack_w2(1)
        second = self.pack_w2(2)

        self.assertIsInstance(first["cache_prefix_text"], str)
        self.assertEqual(
            first["cache_prefix_text"].encode("utf-8"),
            second["cache_prefix_text"].encode("utf-8"),
        )
        self.assertGreater(len(first["cache_prefix_text"]), 1000)
        self.assertNotEqual(
            first["dynamic_prompt_text"],
            second["dynamic_prompt_text"],
        )
        self.assertIn(PART_ONE_BRIEF, first["dynamic_prompt_text"])
        self.assertIn(PART_TWO_BRIEF, second["dynamic_prompt_text"])
        self.assertIn(PART_ONE_BRIEF, self.markdown(first))
        self.assertIn(PART_TWO_BRIEF, self.markdown(second))

    def test_w3_micro_scenes_share_context_but_not_segment_payloads(self) -> None:
        first = self.pack_w3(1)
        second = self.pack_w3(2)

        prefix = first["cache_prefix_text"]
        self.assertEqual(
            prefix.encode("utf-8"),
            second["cache_prefix_text"].encode("utf-8"),
        )
        for shared in (VISUAL_STYLE, SHARED_CHARACTER, SHARED_SCENE_MASTER):
            with self.subTest(shared=shared):
                self.assertIn(shared, prefix)

        for segment_text in (SEGMENT_ONE_TEXT, SEGMENT_TWO_TEXT):
            with self.subTest(segment=segment_text):
                self.assertNotIn(segment_text, prefix)

        first_payload = first["dynamic_prompt_text"].split("## 附：本块微场次与分镜定义", 1)[1]
        second_payload = second["dynamic_prompt_text"].split("## 附：本块微场次与分镜定义", 1)[1]
        self.assertIn(SEGMENT_ONE_TEXT, first_payload)
        self.assertNotIn(SEGMENT_TWO_TEXT, first_payload)
        self.assertIn(SEGMENT_TWO_TEXT, second_payload)
        self.assertNotIn(SEGMENT_ONE_TEXT, second_payload)
        self.assertNotEqual(
            first["dynamic_prompt_text"],
            second["dynamic_prompt_text"],
        )
        self.assertIn(SEGMENT_ONE_TEXT, self.markdown(first))
        self.assertIn(SEGMENT_TWO_TEXT, self.markdown(second))




class DeskOptionsTests(unittest.TestCase):
    def options_with_overrides(self, **overrides: Any):
        options = ext_desk.DeskOptions()
        method = options.with_public_overrides
        signature = inspect.signature(method)
        parameters = list(signature.parameters.values())

        if any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        ):
            return method(**overrides)

        concrete = [
            parameter
            for parameter in parameters
            if parameter.kind
            not in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            )
        ]
        if len(concrete) == 1 and concrete[0].name not in overrides:
            return method(overrides)
        return method(**overrides)

    def test_accepts_public_gemini_options(self) -> None:
        overrides = {
            "writer_backend": "gemini_api",
            "api_model": "gemini-4-hydrogen",
            "api_edge_model": "gemini-4-neon",
            "api_video_fps": 3,
            "api_video_processing": "w2_agentic",
            "api_media_resolution": "high",
        }
        options = self.options_with_overrides(**overrides)
        for name, expected in overrides.items():
            with self.subTest(option=name):
                self.assertEqual(_value(options, name), expected)

    def test_accepts_auto_video_fps(self) -> None:
        options = self.options_with_overrides(
            writer_backend="gemini_api",
            api_video_fps=None,
        )
        self.assertIsNone(_value(options, "api_video_fps"))

    def test_rejects_invalid_public_media_options(self) -> None:
        for overrides in (
            {"api_video_fps": 5},
            {"api_video_fps": 0},
            {"api_video_processing": "invalid"},
            {"api_media_resolution": "bad"},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ext_desk.DeskError):
                    self.options_with_overrides(
                        writer_backend="gemini_api",
                        **overrides,
                    )


class DeskCliTests(OfflineEpisodeTestCase):
    def capture_autopilot_command(self, backend: str) -> list[str]:
        options_helper = DeskOptionsTests()
        options = options_helper.options_with_overrides(
            writer_backend=backend,
            api_model="gemini-4-hydrogen",
            api_edge_model="gemini-4-neon",
            api_video_fps=3,
            api_video_processing="w2_agentic",
            api_media_resolution="high",
        )
        payload = {
            "project_dir": str(self.project_dir),
            "episode": EPISODE,
            "writer_backend": backend,
            "api_model": "gemini-4-hydrogen",
            "api_edge_model": "gemini-4-neon",
            "api_video_fps": 3,
            "api_video_processing": "w2_agentic",
            "api_media_resolution": "high",
        }
        commands: list[list[str]] = []

        def record_command(
            args: Any = None,
            *positional: Any,
            **kwargs: Any,
        ) -> subprocess.CompletedProcess:
            command = args if args is not None else kwargs.get("args")
            self.assertIsInstance(
                command,
                (list, tuple),
                "CLI must use an argument vector, not a shell command string",
            )
            commands.append([os.fspath(item) for item in command])
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout='{"passed": true, "status": "OK"}\n',
                stderr="",
            )

        values = {
            **self.fixture_arguments(),
            **payload,
            "project_dir": self.project_dir,
            "root": self.project_dir,
            "workspace": self.project_dir,
            "workspace_dir": self.project_dir,
            "workspace_root": self.project_dir,
            "token": "desk_token_0123456789_ABCDEFGHIJKLMN",
            "runner": record_command,
            "options": options,
            "opts": options,
            "config": options,
            "python": sys.executable,
            "python_executable": sys.executable,
        }
        desk = _invoke(ext_desk.Desk, values)

        def fake_popen(*args: Any, **kwargs: Any):
            completed = record_command(*args, **kwargs)
            process = mock.MagicMock()
            process.args = completed.args
            process.pid = 12345
            process.returncode = 0
            process.stdout = io.StringIO(completed.stdout)
            process.stderr = io.StringIO("")
            process.communicate.return_value = (completed.stdout, "")
            process.wait.return_value = 0
            process.poll.return_value = 0
            process.__enter__.return_value = process
            return process

        cli_values = {
            **values,
            "command": "autopilot",
            "cmd": "autopilot",
            "action": "autopilot",
            "scope": None,
            "subcommand": "autopilot",
            "name": "autopilot",
            "args": [],
            "argv": [],
            "extra_args": [],
            "cli_args": [],
            "payload": payload,
            "request": payload,
            "data": payload,
            "params": payload,
        }
        with (
            mock.patch("subprocess.run", side_effect=record_command),
            mock.patch("subprocess.Popen", side_effect=fake_popen),
            mock.patch(
                "subprocess.check_output",
                side_effect=lambda *args, **kwargs: record_command(
                    *args, **kwargs
                ).stdout,
            ),
        ):
            _invoke(desk._run_cli, cli_values)

        autopilot_commands = [
            command for command in commands if "autopilot" in command
        ]
        self.assertEqual(
            len(autopilot_commands),
            1,
            f"Expected one autopilot invocation, got {commands!r}",
        )
        return autopilot_commands[0]

    def test_gemini_autopilot_forwards_all_api_media_flags(self) -> None:
        command = self.capture_autopilot_command("gemini_api")
        for flag, expected in (
            ("--api-edge-model", "gemini-4-neon"),
            ("--api-video-fps", "3"),
            ("--api-video-processing", "w2_agentic"),
            ("--api-media-resolution", "high"),
        ):
            with self.subTest(flag=flag):
                self.assertIn(flag, command)
                index = command.index(flag)
                self.assertLess(index + 1, len(command))
                self.assertEqual(command[index + 1], expected)

    def test_assisted_backend_does_not_forward_api_flags(self) -> None:
        command = self.capture_autopilot_command("aistudio_assist")
        self.assertFalse(
            [argument for argument in command if argument.startswith("--api-")],
            command,
        )


class _UiParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: set[str] = set()
        self.inline_attributes: list[tuple[str, str]] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        for name, value in attrs:
            normalized = name.lower()
            if normalized == "id" and value is not None:
                self.ids.add(value)
            if normalized == "style" or normalized.startswith("on"):
                self.inline_attributes.append((tag, name))

    def handle_startendtag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        self.handle_starttag(tag, attrs)


class DeskUiSanityTests(unittest.TestCase):
    def test_api_controls_exist_without_inline_handlers_styles_or_inner_html(
        self,
    ) -> None:
        package_dir = Path(ext_desk.__file__).resolve().parent
        candidates = sorted(package_dir.rglob("desk_ui.html"))
        self.assertEqual(
            len(candidates),
            1,
            f"Expected exactly one desk_ui.html under {package_dir}",
        )
        html = candidates[0].read_text(encoding="utf-8")
        parser = _UiParser()
        parser.feed(html)
        parser.close()

        for control_id in (
            "optApiEdgeModel",
            "optApiVideoFps",
            "optApiVideoProcessing",
            "optApiMediaResolution",
        ):
            with self.subTest(control_id=control_id):
                self.assertIn(control_id, parser.ids)

        self.assertEqual(parser.inline_attributes, [])
        self.assertNotIn("innerhtml", html.lower())


import unittest as _thinking_unittest




class ThinkingValidationTests(_thinking_unittest.TestCase):
    def test_adapter_level_validation(self):
        for level in ('low', 'medium', 'high', 'xhigh', None, ''):
            with self.subTest(level=level):
                gemini_api_adapter._validate_thinking_level(level)
        for level in ('minimal', 'bad'):
            with self.subTest(level=level), self.assertRaises(ValueError):
                gemini_api_adapter._validate_thinking_level(level)

    def test_desk_public_levels(self):
        for level in ('auto', 'low', 'medium', 'high', 'xhigh'):
            with self.subTest(level=level):
                options = ext_desk.DeskOptions().with_public_overrides({'api_thinking_level': level})
                self.assertEqual(options.api_thinking_level, level)
        for level in ('minimal', 'bad', None, 1, []):
            with self.subTest(level=level), self.assertRaises(ext_desk.DeskError):
                ext_desk.DeskOptions().with_public_overrides({'api_thinking_level': level})

    def test_desk_ui_thinking_control(self):
        candidates = list(Path(ext_desk.__file__).resolve().parent.rglob('desk_ui.html'))
        self.assertTrue(candidates, 'desk_ui.html must exist')
        self.assertTrue(any('optApiThinkingLevel' in path.read_text(encoding='utf-8') for path in candidates))

    def test_desk_preference_round_trip(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(ext_desk, '_desk_state_dir', return_value=Path(directory)):
                for level in ('auto', 'medium', 'high', 'xhigh'):
                    with self.subTest(level=level):
                        ext_desk._save_desk_prefs(ext_desk.DeskOptions(api_thinking_level=level))
                        self.assertEqual(ext_desk._load_desk_prefs()['api_thinking_level'], level)




class PrefixAnchorAndFollowUpCacheTests(OfflineEpisodeTestCase):
    def _make_mock_client(self, id_seq):
        client = mock.Mock(name="anchor_mock_client")
        usage = SimpleNamespace(
            total_input_tokens=12761,
            total_cached_tokens=10115,
            total_output_tokens=400,
            total_thought_tokens=200,
            total_tool_use_tokens=0,
        )
        it = iter(id_seq)

        def create_side_effect(**kwargs):
            nxt = next(it)
            if isinstance(nxt, Exception):
                raise nxt
            return Record(
                id=nxt,
                status="completed",
                output_text='{"ok": true}',
                usage=usage,
            )

        client.interactions.create.side_effect = create_side_effect
        uploaded = Record(
            name="files/offline-video",
            uri="https://offline.invalid/files/offline-video",
            mime_type="video/mp4",
            state=Record(name="ACTIVE"),
        )
        client.files.upload.return_value = uploaded
        client.files.get.return_value = uploaded
        return client

    def test_follow_up_preserves_system_instruction(self) -> None:
        client = self._make_mock_client(["turn-1", "turn-2"])
        adapter = gemini_api_adapter.GeminiApiAdapter(
            model_hint="gemini-4-neon",
            client_factory=lambda *_: client,
            use_prefix_anchor=False,
        )
        prefix = "SHARED_EPISODE_PREFIX\n" * 300
        req = gemini_api_adapter.AdapterRequest(
            "w3.ms_13", "w3", "fallback", [self.video_path], 1, "gemini-4-neon", 60,
            metadata={"cache_prefix_text": prefix, "dynamic_prompt_text": "scene 13", "thinking_level": "high"},
        )
        r1 = adapter.run(req)
        r2 = adapter.follow_up(r1.session, "fix validation errors", req)
        self.assertEqual(r2.session.url, "turn-2")
        self.assertEqual(client.interactions.create.call_count, 2)
        second_kwargs = client.interactions.create.call_args_list[1].kwargs
        self.assertEqual(second_kwargs["previous_interaction_id"], "turn-1")
        self.assertEqual(second_kwargs["system_instruction"], prefix)
        self.assertEqual(
            second_kwargs["generation_config"],
            {"thinking_level": "high", "thinking_summaries": "auto"},
        )
        self.assertIs(second_kwargs["background"], True)

    def test_prefix_anchor_parallel_branching_and_persistence(self) -> None:
        store_path = self.work_dir / "gemini_prefix_anchors.json"
        prefix = "SHARED_W3_CONSTITUTION\n" * 300
        client = self._make_mock_client(["anchor-high", "scene-1", "scene-2", "anchor-med", "scene-3"])
        adapter = gemini_api_adapter.GeminiApiAdapter(
            model_hint="gemini-4-neon",
            client_factory=lambda *_: client,
            use_prefix_anchor=True,
            prefix_anchor_store=store_path,
        )
        req1 = gemini_api_adapter.AdapterRequest(
            "w3.ms_13", "w3", "fallback", [self.video_path], 1, "gemini-4-neon", 60,
            metadata={"cache_prefix_text": prefix, "dynamic_prompt_text": "scene 13", "thinking_level": "high"},
        )
        req2 = gemini_api_adapter.AdapterRequest(
            "w3.ms_14", "w3", "fallback", [self.video_path], 1, "gemini-4-neon", 60,
            metadata={"cache_prefix_text": prefix, "dynamic_prompt_text": "scene 14", "thinking_level": "high"},
        )
        req3 = gemini_api_adapter.AdapterRequest(
            "w3.ms_15", "w3", "fallback", [self.video_path], 1, "gemini-4-neon", 60,
            metadata={"cache_prefix_text": prefix, "dynamic_prompt_text": "scene 15", "thinking_level": "medium"},
        )
        r1 = adapter.run(req1)
        r2 = adapter.run(req2)
        r3 = adapter.run(req3)

        self.assertEqual(r1.artifacts["prefix_anchor_id"], "anchor-high")
        self.assertEqual(r2.artifacts["prefix_anchor_id"], "anchor-high")
        self.assertEqual(r3.artifacts["prefix_anchor_id"], "anchor-med")
        calls = [c.kwargs for c in client.interactions.create.call_args_list]
        self.assertEqual(len(calls), 5)
        # Call 0: anchor creation for high + bg=True
        self.assertNotIn("previous_interaction_id", calls[0])
        self.assertEqual(calls[0]["system_instruction"], prefix)
        self.assertEqual(calls[0]["generation_config"]["thinking_level"], "high")
        self.assertIs(calls[0]["background"], True)
        # Call 1 & 2: both branch off anchor-high (context-isolated!)
        self.assertEqual(calls[1]["previous_interaction_id"], "anchor-high")
        self.assertEqual(calls[2]["previous_interaction_id"], "anchor-high")
        # Call 3 & 4: distinct anchor for medium tier
        self.assertEqual(calls[3]["generation_config"]["thinking_level"], "medium")
        self.assertEqual(calls[4]["previous_interaction_id"], "anchor-med")

        # Fresh adapter instance reloads persisted anchor without re-warming
        client2 = self._make_mock_client(["scene-4"])
        adapter2 = gemini_api_adapter.GeminiApiAdapter(
            model_hint="gemini-4-neon",
            client_factory=lambda *_: client2,
            use_prefix_anchor=True,
            prefix_anchor_store=store_path,
        )
        r4 = adapter2.run(req1)
        self.assertEqual(r4.session.url, "scene-4")
        self.assertEqual(client2.interactions.create.call_count, 1)
        self.assertEqual(client2.interactions.create.call_args.kwargs["previous_interaction_id"], "anchor-high")

    def test_stale_prefix_anchor_auto_rebuilds_once(self) -> None:
        store_path = self.work_dir / "gemini_prefix_anchors.json"
        prefix = "SHARED_W3_CONSTITUTION\n" * 300

        class StaleErr(RuntimeError):
            status_code = 400

        client = self._make_mock_client([
            "anchor-old",
            StaleErr("previous_interaction_id not found or expired"),
            "anchor-new",
            "scene-ok",
        ])
        adapter = gemini_api_adapter.GeminiApiAdapter(
            model_hint="gemini-4-neon",
            client_factory=lambda *_: client,
            use_prefix_anchor=True,
            prefix_anchor_store=store_path,
        )
        req = gemini_api_adapter.AdapterRequest(
            "w3.ms_16", "w3", "fallback", [self.video_path], 1, "gemini-4-neon", 60,
            metadata={"cache_prefix_text": prefix, "dynamic_prompt_text": "scene 16", "thinking_level": "high"},
        )
        res = adapter.run(req)
        self.assertEqual(res.session.url, "scene-ok")
        self.assertEqual(res.artifacts["prefix_anchor_id"], "anchor-new")
        self.assertEqual(client.interactions.create.call_count, 4)


if __name__ == "__main__":
    unittest.main()
