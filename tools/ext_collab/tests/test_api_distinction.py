"""Tests enforcing strict separation between official Gemini API (video splitting only)
and Gemini Relay API (vision QC & all other non-video Gemini tasks)."""
from __future__ import annotations


def setUpModule():
    from tools.ext_collab.tests._official_ledger_isolation import isolate_official_ledger

    isolate_official_ledger()

import builtins
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_TOOLS_DIR = str(Path(__file__).resolve().parents[2])
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from PIL import Image

from ext_collab.adapters.base import (
    AdapterErrorCode as Code,
    AdapterRequest,
    AdapterResponse,
    AdapterStopError,
    SessionHandle,
    new_run_id,
)
from ext_collab.adapters.gemini_api_adapter import (
    OFFICIAL_GEMINI_BASE_URL,
    GeminiApiAdapter,
    _resolve_api_key,
)
from ext_collab.common import resolve_episode_paths, write_json_atomic
from ext_collab.ext_desk import Desk, DeskError, DeskOptions
from ext_collab.p2_ops import run_p2_qc


class _MockHttpxResponse:
    def __init__(self, data=None, *, status=200, headers=None, lines=None):
        self._data = data
        self.status_code = status
        self.headers = headers or {"content-type": "application/json"}
        self._lines = lines or []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            err = RuntimeError("mock HTTP failure")
            err.response = SimpleNamespace(status_code=self.status_code)
            raise err

    def json(self):
        return self._data

    def iter_lines(self):
        return iter(self._lines)

    def read(self):
        if self._lines:
            return ("\n".join(self._lines)).encode("utf-8")
        return json.dumps(self._data or {}).encode("utf-8")


class _MockHttpxClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append(("request", method, url, kwargs))
        return self.responses.pop(0)

    def stream(self, method, url, **kwargs):
        self.calls.append(("stream", method, url, kwargs))
        return self.responses.pop(0)

    def close(self):
        pass


class OfficialGeminiBoundaryTests(unittest.TestCase):
    def test_official_adapter_rejects_qc_and_audit_stages(self):
        adapter = GeminiApiAdapter(api_key="official-test-key", client_factory=lambda *_: object())
        for stage in ("p1_audit", "p2_qc", "qc", "audit"):
            with self.subTest(stage=stage):
                with self.assertRaises(AdapterStopError) as caught:
                    adapter.run(AdapterRequest("t1", stage, "审图", []))
                self.assertEqual(caught.exception.code, Code.PERMISSION_DENIED)
                self.assertIn("openai_api", str(caught.exception))

    def test_official_key_prefers_gemini_over_stale_google_and_never_uses_relay(self):
        with patch.dict(
            os.environ,
            {
                "GEMINI_API_KEY": "fresh-official-key",
                "GOOGLE_API_KEY": "stale-google-key",
                "GEMINI_RELAY_API_KEY": "relay-secret-key",
            },
            clear=False,
        ):
            key, source = _resolve_api_key()
            self.assertEqual(key, "fresh-official-key")
            self.assertEqual(source, "GEMINI_API_KEY")

        with patch.dict(
            os.environ,
            {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": "", "GEMINI_RELAY_API_KEY": "relay-only"},
            clear=False,
        ), patch("ext_collab.adapters.gemini_api_adapter._read_windows_user_env", return_value=""):
            with self.assertRaises(AdapterStopError) as caught:
                _resolve_api_key()
            self.assertEqual(caught.exception.code, Code.AUTH_REQUIRED)

    def test_official_client_pins_official_base_url_and_doctor_reports_role(self):
        captured = {}

        class _FakeGenai:
            @staticmethod
            def Client(**kwargs):
                captured.update(kwargs)
                return SimpleNamespace(
                    models=SimpleNamespace(get=lambda model: SimpleNamespace(name=f"models/{model}")),
                    close=lambda: None,
                )

        adapter = GeminiApiAdapter(model_hint="gemini-4-hydrogen", api_key="official-test-key")
        with patch.dict(os.environ, {"GOOGLE_GEMINI_BASE_URL": "https://api.openai.com"}, clear=False), \
             patch.dict("sys.modules", {"google": SimpleNamespace(genai=_FakeGenai), "google.genai": _FakeGenai}):
            report = adapter.doctor()
        self.assertEqual(captured["http_options"]["base_url"], OFFICIAL_GEMINI_BASE_URL)
        self.assertTrue(report["passed"])
        self.assertEqual(report["role_boundary"], "video_split_only_replace_aistudio")
        self.assertTrue(report["supports_video_fps_and_resolution"])

    def test_official_adapter_retries_failed_video_with_temp_pts_normalization(self):
        with tempfile.TemporaryDirectory() as td:
            vid = Path(td) / "segment_28.mp4"
            orig_bytes = b"orig-mp4-bytes"
            vid.write_bytes(orig_bytes)
            uploaded_names = []

            class _Files:
                def upload(self, *, file, config):
                    name = config["display_name"]
                    uploaded_names.append((name, file.read()))
                    if "_norm" in name:
                        return SimpleNamespace(name="files/norm1", state="ACTIVE", uri="https://f/norm1", mime_type="video/mp4")
                    return SimpleNamespace(name="files/raw1", state="FAILED", uri=None, mime_type="video/mp4", error="code=13")

                def delete(self, *, name):
                    pass

            adapter = GeminiApiAdapter(
                "gemini-4-neon",
                api_key="AIza-test",
                client_factory=lambda _k, _t: SimpleNamespace(files=_Files()),
                sleep_fn=lambda _s: None,
            )

            def _fake_norm(src, dst):
                dst.write_bytes(b"normalized-mp4-bytes")
                return True

            with patch("ext_collab.adapters.gemini_api_adapter._normalize_video_for_upload", side_effect=_fake_norm):
                parts = adapter._upload_attachments(
                    adapter._get_client(30.0), [vid], 60.0,
                    video_fps=2, media_resolution="high", video_processing="static",
                )
            self.assertEqual([n for n, _ in uploaded_names], ["ext_att_01.mp4", "ext_att_01_norm.mp4"])
            self.assertEqual(vid.read_bytes(), orig_bytes)
            self.assertEqual(parts[1]["uri"], "https://f/norm1")

    def test_official_static_video_uses_background_polling_with_transient_get_retry(self):
        with tempfile.TemporaryDirectory() as td:
            vid = Path(td) / "seg.mp4"
            vid.write_bytes(b"mp4-data")
            create_calls = []
            get_calls = [0]

            class _TransientNetErr(Exception):
                pass

            _TransientNetErr.__name__ = "APIConnectionError"

            class _Files:
                def upload(self, *, file, config):
                    return SimpleNamespace(name="files/v1", state="ACTIVE", uri="https://f/v1", mime_type="video/mp4")

                def delete(self, *, name):
                    pass

            class _Interactions:
                def create(self, **kwargs):
                    create_calls.append(kwargs)
                    return SimpleNamespace(id="inter_bg_01", status="queued")

                def get(self, *, id):
                    get_calls[0] += 1
                    if get_calls[0] == 1:
                        raise _TransientNetErr("connection reset")
                    if get_calls[0] == 2:
                        return SimpleNamespace(id=id, status="in_progress")
                    return SimpleNamespace(id=id, status="completed", output_text='```json\n{"ok": true}\n```')

            adapter = GeminiApiAdapter(
                "gemini-4-neon",
                api_key="AIza-test",
                client_factory=lambda _k, _t: SimpleNamespace(files=_Files(), interactions=_Interactions()),
                sleep_fn=lambda _s: None,
            )
            req = AdapterRequest("w3.ms_14.c02of02", "w3", "prompt", [vid], 1, "gemini-4-neon", 120)
            resp = adapter.run(req)
            self.assertIs(create_calls[0]["background"], True)
            self.assertEqual(get_calls[0], 3)
            self.assertEqual(resp.json_blocks, [{"ok": True}])
            self.assertEqual(resp.session.url, "inter_bg_01")




class IntegrationDistinctionTests(unittest.TestCase):

    def test_desk_options_and_cli_support_official_writer_and_relay_qc(self):
        opts = DeskOptions().with_public_overrides({
            "writer_backend": "gemini_api",
            "api_model": "gemini-4-hydrogen",
            "qc_backend": "openai_api",
            "qc_model": "gpt-6.3-astra",
        })
        self.assertEqual(opts.writer_backend, "gemini_api")
        self.assertEqual(opts.api_model, "gemini-4-hydrogen")
        self.assertEqual(opts.qc_backend, "openai_api")
        self.assertEqual(opts.qc_model, "gpt-6.3-astra")

        with self.assertRaises(DeskError):
            DeskOptions().with_public_overrides({"qc_backend": "gemini_relay"})
        with self.assertRaises(DeskError):
            DeskOptions().with_public_overrides({"qc_backend": "gemini_api"})
        with self.assertRaises(DeskError):
            DeskOptions().with_public_overrides({"writer_backend": "gemini_relay"})

        with tempfile.TemporaryDirectory() as tmp:
            paths = resolve_episode_paths(project_dir=tmp, episode="第01集")
            captured = []

            def fake_runner(argv):
                captured.append(list(argv))
                return SimpleNamespace(returncode=0, stdout=json.dumps({"passed": True, "status": "OK"}), stderr="")

            desk = Desk(paths, "desk_token_0123456789_ABCDEFGHIJKLMN", opts, runner=fake_runner)
            res = desk._run_cli("autopilot", None, opts)
            self.assertTrue(res["passed"])
            cmd = captured[0]
            self.assertIn("--writer-backend", cmd)
            self.assertEqual(cmd[cmd.index("--writer-backend") + 1], "gemini_api")
            self.assertNotIn("--assist-mode", cmd)
            self.assertIn("--api-model", cmd)
            self.assertEqual(cmd[cmd.index("--api-model") + 1], "gemini-4-hydrogen")
            self.assertIn("--qc-backend", cmd)
            self.assertEqual(cmd[cmd.index("--qc-backend") + 1], "openai_api")

    def test_run_p2_qc_uses_openai_api_and_rejects_retired_gemini_relay_and_official_gemini_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = resolve_episode_paths(project_dir=root, episode="第01集")
            with self.assertRaises(ValueError):
                run_p2_qc(paths, batch="批次01", round_num=1, qc_backend="gemini_api")
            with self.assertRaises(ValueError):
                run_p2_qc(paths, batch="批次01", round_num=1, qc_backend="gemini_relay")

            batch_dir = paths.batches_dir / "批次01"
            flow_dir = batch_dir / "_flow_work"
            unit_id = "segment_01_镜头01_首帧"
            cand = flow_dir / "outputs" / unit_id / "cand_1.png"
            cand.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (64, 64), (30, 80, 120)).save(cand)
            ref = paths.analysis_dir / "ref_clean_frames" / "shot_001.png"
            ref.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (64, 64), (30, 80, 120)).save(ref)
            write_json_atomic(batch_dir / "jobs.json", {
                "batch_id": "批次01",
                "episode": "第01集",
                "jobs": [{
                    "unit_id": unit_id,
                    "scene": "场景01",
                    "image_prompt": "1) Subject ... 2) Scene ... 3) Framing ... 4) Lighting ... 5) Texture ...",
                    "image_refs": ["原片净参考帧/shot_001.png"],
                }],
            })
            write_json_atomic(flow_dir / "flow_image_state.json", {
                "jobs": {
                    unit_id: {
                        "status": "DONE",
                        "candidates": [{"index": 1, "local_path": str(cand)}],
                    }
                }
            })

            replies = [
                {"units": [{
                    "unit_id": unit_id,
                    "pick_index": 1,
                    "verdict": "PASS",
                    "reason": "中景士兵手持步枪微侧身，人物神态和背景砖墙光影与原片高度贴合。",
                }]},
                {
                    "schema_version": "4.9",
                    "batch_id": "批次01",
                    "round": 1,
                    "scene": "场景01",
                    "mode": "scene_continuity_review",
                    "continuity_status": "PASS",
                    "continuity_summary": "同场景首尾衔接自然，光影服饰一致。",
                    "overrides": {},
                },
            ]

            class _StubOpenAI:
                backend_id = "openai_api"

                def __init__(self, qc_model=None):
                    self.qc_model = qc_model

                def run(self, req, session=None):
                    return AdapterResponse(
                        "", [replies.pop(0)], "openai_api", new_run_id(), {},
                        SessionHandle("openai_api", "openai_session:s1", 1, 1, "gpt-6.3-astra"),
                        "gpt-6.3-astra",
                    )

                def close(self):
                    pass

            with patch("ext_collab.adapters.openai_api_adapter.OpenAIApiAdapter", _StubOpenAI):
                out = run_p2_qc(paths, batch="批次01", round_num=1, qc_backend="openai_api", handoff_only=True)
            self.assertTrue(out["passed"])
            audit = json.loads(Path(out["audit_file"]).read_text(encoding="utf-8"))
            self.assertEqual(audit["inspector_agent"], "openai_api")

    def test_openai_adapter_gpt63_default_and_max_responses_sse(self):
        from ext_collab.adapters.base import AdapterRequest
        from ext_collab.adapters.openai_api_adapter import DEFAULT_OPENAI_MODEL, OpenAIApiAdapter

        self.assertEqual(DEFAULT_OPENAI_MODEL, "gpt-6.3-astra")
        captured: list[tuple[str, str, dict]] = []

        class _FakeStreamResp:
            def __init__(self, lines):
                self.headers = {"content-type": "text/event-stream"}
                self._lines = lines

            def raise_for_status(self):
                return None

            def iter_lines(self):
                return iter(self._lines)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        class _FakeClient:
            def stream(self, method, url, headers=None, content=None, timeout=None):
                captured.append((method, url, json.loads(content.decode("utf-8"))))
                if len(captured) == 1:
                    return _FakeStreamResp([
                        'data: {"type":"response.failed","response":{"error":{"code":"gateway_queue_full","message":"busy"}}}',
                        "",
                    ])
                return _FakeStreamResp([
                    'data: {"type":"response.output_text.delta","delta":"```json\\n{\\"pass\\": true}\\n```"}',
                    "",
                    'data: {"type":"response.completed","response":{"usage":{"input_tokens":50,"output_tokens":80}}}',
                    "",
                ])

            def close(self):
                pass

        adapter = OpenAIApiAdapter(
            model_hint="gpt-6.3-astra-max",
            api_key="test-key",
            sleep_fn=lambda _: None,
            client_factory=lambda timeout=120: _FakeClient(),
        )
        self.assertEqual(adapter.model_hint, "gpt-6.3-astra")
        self.assertEqual(adapter.reasoning_effort, "max")
        resp = adapter.run(AdapterRequest(
            task_id="max_sse_test",
            stage="p2_qc",
            prompt_text="check continuity",
            attachments=[],
            expected_json_blocks=1,
            timeout_sec=480,
        ))
        self.assertEqual(resp.model, "gpt-6.3-astra")
        self.assertEqual(resp.json_blocks, [{"pass": True}])
        self.assertEqual(len(captured), 2)
        self.assertTrue(captured[0][1].endswith("/responses"))
        self.assertEqual(captured[0][2]["reasoning"], {"effort": "max"})
        self.assertTrue(captured[0][2]["stream"])






class SecondaryApiAdapterTests(unittest.TestCase):
    def test_secondary_api_never_falls_back_to_openai_api_key(self):
        from ext_collab.adapters.secondary_api_adapter import SecondaryApiAdapter

        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-primary-only", "SECONDARY_API_KEY": ""}, clear=False):
            adapter = SecondaryApiAdapter("gpt-6.1-sol")
            with self.assertRaises(AdapterStopError) as ctx:
                adapter._key()
            self.assertEqual(ctx.exception.code, Code.AUTH_REQUIRED)

    def test_secondary_api_responses_multiturn_vision_and_sse_parsing(self):
        from ext_collab.adapters.secondary_api_adapter import SecondaryApiAdapter

        resp1 = _MockHttpxResponse(
            status=200,
            headers={"content-type": "text/event-stream"},
            lines=[
                "event: response.created",
                'data: {"type":"response.created","response":{"id":"resp_1"}}',
                "",
                "event: response.output_text.delta",
                'data: {"type":"response.output_text.delta","delta":"```json\\n{\\"status\\":\\"PASS\\"}\\n```"}',
                "",
                "event: response.completed",
                'data: {"type":"response.completed","response":{"id":"resp_1"}}',
                "",
            ],
        )
        resp2 = _MockHttpxResponse(
            status=200,
            headers={"content-type": "text/event-stream"},
            lines=[
                'data: {"type":"response.output_text.done","text":"```json\\n{\\"continuity_status\\":\\"PASS\\"}\\n```"}',
                'data: {"type":"response.completed","response":{"id":"resp_2"}}',
            ],
        )
        client = _MockHttpxClient([resp1, resp2])

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "board.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            adapter = SecondaryApiAdapter(
                "gpt-6.1-sol",
                api_key="sk-secondary_api-test",
                base_url="https://api.secondary-gateway.example/v1",
                client_factory=lambda timeout: client,
            )
            req1 = AdapterRequest(
                task_id="p1_audit.ms_01.seg_01",
                stage="p1_audit",
                prompt_text="Inspect segment 1",
                attachments=[img],
                expected_output=Path(tmp) / "out.json",
                expected_json_blocks=1,
            )
            res1 = adapter.run(req1)
            self.assertEqual(res1.agent_name, "secondary_api")
            self.assertEqual(res1.json_blocks[0]["status"], "PASS")
            self.assertTrue(adapter.has_session(res1.session))

            req2 = AdapterRequest(
                task_id="p1_audit.ms_01.continuity",
                stage="p1_audit",
                prompt_text="Check continuity",
                attachments=[],
                expected_output=Path(tmp) / "out2.json",
                expected_json_blocks=1,
            )
            res2 = adapter.run(req2, session=res1.session)
            self.assertEqual(res2.json_blocks[0]["continuity_status"], "PASS")

            call1_payload = json.loads(client.calls[0][3]["content"].decode("utf-8"))
            call2_payload = json.loads(client.calls[1][3]["content"].decode("utf-8"))
            self.assertEqual(client.calls[0][2], "https://api.secondary-gateway.example/v1/responses")
            self.assertNotIn("temperature", call1_payload)
            self.assertEqual(call1_payload["input"][0]["content"][0]["type"], "input_text")
            self.assertEqual(call1_payload["input"][0]["content"][1]["type"], "input_image")
            self.assertEqual(call2_payload["input"][1]["role"], "assistant")
            self.assertEqual(call2_payload["input"][1]["content"][0]["type"], "output_text")

    def test_secondary_api_peak_block_is_not_retried(self):
        from ext_collab.adapters.secondary_api_adapter import SecondaryApiAdapter
        from tools.secondary_api_guard.policy import SecondaryAPIPeakHourBlockedError, PeakWindowStatus

        calls = 0

        class _PeakGuard:
            def acquire_lease(self, **kwargs):
                nonlocal calls
                calls += 1
                raise SecondaryAPIPeakHourBlockedError(
                    "blocked",
                    peak_status=PeakWindowStatus(
                        is_peak=True,
                        local_time_iso="2026-12-05T16:00:00+08:00",
                        timezone="Asia/Shanghai",
                        peak_start="15:00",
                        peak_end="24:00",
                        remaining_peak_sec=28800.0,
                        next_off_peak_iso="2026-12-06T00:00:00+08:00",
                        next_peak_start_iso=None,
                    ),
                )

        adapter = SecondaryApiAdapter("gpt-6.1-sol", api_key="sk-secondary_api-test", guard=_PeakGuard(), client_factory=lambda timeout: None)
        with self.assertRaises(AdapterStopError) as ctx:
            adapter._send("GET", "/models", None, 10)
        self.assertEqual(ctx.exception.code, Code.RATE_LIMITED)
        self.assertEqual(calls, 1)

    def test_secondary_api_transcodes_large_png_under_1mb_without_touching_disk(self):
        from PIL import Image
        from ext_collab.adapters.secondary_api_adapter import SecondaryApiAdapter

        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "huge_board.png"
            # Generate noisy 1400x1000 PNG (>1 MiB) to exercise >1MB transcoding cap
            import random
            rng = random.Random(42)
            raw_pixels = bytes(rng.getrandbits(8) for _ in range(1400 * 1000 * 3))
            im = Image.frombytes("RGB", (1400, 1000), raw_pixels)
            im.save(img_path, format="PNG", compress_level=0)
            orig_bytes = img_path.read_bytes()
            self.assertGreater(len(orig_bytes), 1_048_576)

            mime, wire = SecondaryApiAdapter._encode_image_bytes(img_path, "image/png")
            self.assertEqual(mime, "image/jpeg")
            self.assertLessEqual(len(wire), 1_000_000)
            self.assertEqual(img_path.read_bytes(), orig_bytes)


if __name__ == "__main__":
    unittest.main()
