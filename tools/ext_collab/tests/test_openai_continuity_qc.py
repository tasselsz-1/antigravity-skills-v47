from __future__ import annotations

import builtins
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from ext_collab.adapters.base import AdapterRequest, AdapterResponse, AdapterStopError, SessionHandle
from ext_collab.adapters.openai_api_adapter import OpenAIApiAdapter
from ext_collab.board_render import render_scene_continuity_strip
from ext_collab.p2_pack import pack_p2_qc
from ext_collab.p2_ops import run_p2_qc
from ext_collab.ext_desk import Desk, DeskOptions
from ext_collab.common import EpisodePaths
from PIL import Image


class _Response:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def raise_for_status(self):
        if self.status_code >= 400:
            error = RuntimeError("mock HTTP failure")
            error.status_code = self.status_code
            raise error

    def json(self):
        return self.data


class _HttpxClient:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0) if self.responses else _Response({
            "choices": [{"message": {"content": '{"ok":true}'}}],
        })

    def close(self):
        pass


class OpenAIContinuityTests(unittest.TestCase):
    def test_httpx_transport_posts_chat_completion_and_keeps_session_history(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "frame.png"
            image.write_bytes(b"first image")
            client = _HttpxClient()
            adapter = OpenAIApiAdapter(api_key="mock-key", client_factory=lambda **_: client,
                                       max_history_image_bytes=1)
            with patch.object(adapter, "_httpx_client", return_value=client):
                first = adapter.run(AdapterRequest("one", "p1", "Turn one", [image]))
                second = adapter.run(AdapterRequest("two", "p1", "Turn two", [image]), session=first.session)
            self.assertEqual(first.session.url, second.session.url)
            self.assertEqual(len(client.calls), 2)
            method, url, kwargs = client.calls[1]
            self.assertEqual(method, "POST")
            self.assertTrue(url.endswith("/chat/completions"))
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer mock-key")
            messages = json.loads(kwargs["content"])["messages"]
            self.assertIn("Previously inspected board in Turn 1: frame.png", messages[0]["content"][1]["text"])
            self.assertEqual(messages[1]["content"], '{"ok":true}')
            self.assertTrue(messages[2]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_urllib_transport_uses_guard_and_retries_429_through_guard(self):
        class Guard:
            def __init__(self):
                self.calls = 0

            def call_with_retry(self, fn, **kwargs):
                self.assert_label = kwargs["label"]
                for _ in range(2):
                    self.calls += 1
                    try:
                        return fn()
                    except urllib.error.HTTPError:
                        continue
                return fn()

        class Body:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"choices":[{"message":{"content":"{\\"ok\\":true}"}}]}'

        guard = Guard()
        calls = {"count": 0, "user_agent": None}

        def urlopen(*args, **kwargs):
            calls["count"] += 1
            calls["user_agent"] = args[0].get_header("User-agent")
            if calls["count"] == 1:
                raise urllib.error.HTTPError("https://mock.invalid", 429, "limited", {"Retry-After": "1"}, None)
            return Body()

        original_import = builtins.__import__

        def no_httpx(name, *args, **kwargs):
            if name == "httpx":
                raise ImportError("mock missing httpx")
            return original_import(name, *args, **kwargs)

        adapter = OpenAIApiAdapter(api_key="mock-key", guard=guard)
        with patch("builtins.__import__", side_effect=no_httpx), patch("urllib.request.urlopen", side_effect=urlopen):
            result = adapter.run(AdapterRequest("urllib", "p1", "prompt", []))
        self.assertEqual(result.json_blocks, [{"ok": True}])
        self.assertEqual(guard.calls, 2)
        self.assertEqual(calls["count"], 2)
        self.assertEqual(guard.assert_label, "ext_collab_openai_api")
        self.assertEqual(calls["user_agent"], "ext-collab-openai-adapter/1.0")
        self.assertNotIn("Python-urllib", calls["user_agent"])

    def test_fast_fail_status_mapping_and_safe_errors(self):
        expected = {400: "SUBMISSION_UNCERTAIN", 401: "AUTH_REQUIRED", 403: "PERMISSION_DENIED",
                    404: "MODEL_UNAVAILABLE", 429: "RATE_LIMITED", 503: "RATE_LIMITED"}
        for status, code in expected.items():
            client = _HttpxClient([_Response({}, status)])
            adapter = OpenAIApiAdapter(api_key="fake-secret-value", client_factory=lambda **_: client)
            with patch.object(adapter, "_httpx_client", return_value=client):
                with self.assertRaises(AdapterStopError) as caught:
                    adapter.run(AdapterRequest("bad", "p1", "prompt", []))
            self.assertEqual(str(caught.exception.code), code)
            self.assertNotIn("fake-secret-value", str(caught.exception))

        # 真实 httpx.HTTPStatusError 将状态码挂在 exc.response.status_code 而非 exc.status_code
        class _HttpxLikeStatusError(RuntimeError):
            def __init__(self, status_code):
                super().__init__("http error with secret fake-secret-value")
                self.response = type("Resp", (), {"status_code": status_code})()

        class _RespRaisingHttpxLike:
            def __init__(self, status_code):
                self._status = status_code

            def raise_for_status(self):
                raise _HttpxLikeStatusError(self._status)

        for status, code in expected.items():
            client = _HttpxClient([_RespRaisingHttpxLike(status)])
            adapter = OpenAIApiAdapter(api_key="fake-secret-value", client_factory=lambda **_: client, sleep_fn=lambda _: None)
            with patch.object(adapter, "_httpx_client", return_value=client):
                with self.assertRaises(AdapterStopError) as caught:
                    adapter.run(AdapterRequest("bad_httpx", "p1", "prompt", []))
            self.assertEqual(str(caught.exception.code), code)
            self.assertEqual(len(client.calls), 1)
            self.assertNotIn("fake-secret-value", str(caught.exception))

    def test_sse_streaming_httpx_and_urllib_and_transient_524_retry(self):
        class _StreamResp:
            headers = {"content-type": "text/event-stream; charset=utf-8"}

            def __init__(self, lines=None, status=200):
                self._lines = lines or []
                self._status = status

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def raise_for_status(self):
                if self._status >= 400:
                    err = RuntimeError("gateway timeout")
                    err.response = type("Resp", (), {"status_code": self._status})()
                    raise err

            def iter_lines(self):
                return iter(self._lines)

        class _StreamingHttpxClient:
            def __init__(self, responses):
                self.responses = list(responses)
                self.stream_calls = []

            def stream(self, method, url, **kwargs):
                self.stream_calls.append((method, url, kwargs))
                return self.responses.pop(0)

            def close(self):
                pass

        sse_lines = [
            'data: {"choices":[{"delta":{"content":"{\\"ok\\":"}}]}',
            "",
            'data: {"choices":[{"delta":{"content":"true}"}}]}',
            "data: [DONE]",
        ]
        slept = []
        client = _StreamingHttpxClient([_StreamResp(status=524), _StreamResp(lines=sse_lines, status=200)])
        adapter = OpenAIApiAdapter(api_key="mock-key", gateway_retries=2, sleep_fn=slept.append)
        with patch.object(adapter, "_httpx_client", return_value=client):
            res = adapter.run(AdapterRequest("sse_httpx", "p1", "prompt", []))
        self.assertEqual(res.json_blocks, [{"ok": True}])
        self.assertEqual(len(client.stream_calls), 2)
        self.assertEqual(slept, [2.0])
        body = json.loads(client.stream_calls[0][2]["content"])
        self.assertTrue(body["stream"])
        self.assertIn("text/event-stream", client.stream_calls[0][2]["headers"]["Accept"])

        # Exhausted 524 -> GENERATION_TIMEOUT without leaking key
        client_fail = _StreamingHttpxClient([_StreamResp(status=524), _StreamResp(status=524)])
        adapter_fail = OpenAIApiAdapter(api_key="fake-secret-value", gateway_retries=1, sleep_fn=lambda _: None)
        with patch.object(adapter_fail, "_httpx_client", return_value=client_fail):
            with self.assertRaises(AdapterStopError) as caught:
                adapter_fail.run(AdapterRequest("sse_524", "p1", "prompt", []))
        self.assertEqual(str(caught.exception.code), "GENERATION_TIMEOUT")
        self.assertEqual(len(client_fail.stream_calls), 2)
        self.assertNotIn("fake-secret-value", str(caught.exception))

        # urllib SSE streaming path (.venv fallback)
        class _UrllibSseBody:
            status = 200
            headers = {"Content-Type": "text/event-stream"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                return iter(line.encode("utf-8") + b"\n" for line in sse_lines)

        class _PassthroughGuard:
            def call_with_retry(self, fn, **kwargs):
                return fn()

        original_import = builtins.__import__

        def no_httpx(name, *args, **kwargs):
            if name == "httpx":
                raise ImportError("mock missing httpx")
            return original_import(name, *args, **kwargs)

        adapter_u = OpenAIApiAdapter(api_key="mock-key", guard=_PassthroughGuard())
        with patch("builtins.__import__", side_effect=no_httpx), patch("urllib.request.urlopen", return_value=_UrllibSseBody()):
            res_u = adapter_u.run(AdapterRequest("sse_urllib", "p1", "prompt", []))
        self.assertEqual(res_u.json_blocks, [{"ok": True}])

        # Transient SSE stream error event recovers on retry
        sse_err_client = _StreamingHttpxClient([
            _StreamResp(lines=['data: {"error":{"type":"server_error","message":"upstream reset"}}'], status=200),
            _StreamResp(lines=sse_lines, status=200),
        ])
        adapter_sse_retry = OpenAIApiAdapter(api_key="mock-key", gateway_retries=1, sleep_fn=lambda _: None)
        with patch.object(adapter_sse_retry, "_httpx_client", return_value=sse_err_client):
            res_sse_retry = adapter_sse_retry.run(AdapterRequest("sse_err_retry", "p1", "prompt", []))
        self.assertEqual(res_sse_retry.json_blocks, [{"ok": True}])
        self.assertEqual(len(sse_err_client.stream_calls), 2)

    def test_continuity_strip_has_chronological_labels(self):
        with tempfile.TemporaryDirectory() as directory:
            frame = Path(directory) / "frame.png"
            Image.new("RGB", (40, 24), "white").save(frame)
            result = render_scene_continuity_strip([
                {"segment_key": "segment_01", "unit_id": "segment_01_a", "path": frame, "pick_index": 2},
                {"segment_key": "segment_02", "unit_id": "segment_02_a", "path": frame},
            ], Path(directory) / "out", title_prefix="test")
            self.assertLessEqual(len(result), 9)
            self.assertEqual(result[0]["labels"], ["segment_01 | segment_01_a", "segment_02 | segment_02_a"])


    def test_p2_group_by_segment_keeps_first_and_tail_on_same_page(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = EpisodePaths(root, "第01集", root / "work", root / "analysis", root / "delivery",
                                 root / "handoff", root / "batches", root / "gates")
            batch = paths.batches_dir / "batch01"
            batch.mkdir(parents=True)
            jobs = []
            for uid in ("segment_01_镜头01_首帧", "segment_01_镜头01_尾帧", "segment_02_镜头01_首帧"):
                ref = root / f"{uid}_ref.png"
                Image.new("RGB", (40, 24), "white").save(ref)
                unit_dir = batch / uid
                unit_dir.mkdir()
                Image.new("RGB", (40, 24), "blue").save(unit_dir / "初始.png")
                jobs.append({"unit_id": uid, "image_refs": [str(ref)], "scene": "ms_01"})
            (batch / "jobs.json").write_text(json.dumps({"batch_id": "batch01", "jobs": jobs}), encoding="utf-8")
            manifest = pack_p2_qc(paths, batch="batch01", per_page=2, group_by="segment")
            self.assertEqual(manifest["total_pages"], 2)
            page = json.loads(Path(manifest["pages"][0]["input_json"]).read_text(encoding="utf-8"))
            self.assertEqual([item["unit_id"] for item in page["units"]], [j["unit_id"] for j in jobs[:2]])
            self.assertEqual(page["group_by"], "segment")
            self.assertTrue(all(item["candidate_paths"] for item in page["units"]))
            scene_manifest = pack_p2_qc(paths, batch="batch01", per_page=2, group_by="scene")
            self.assertEqual(scene_manifest["total_pages"], 2)
            scene_page = json.loads(Path(scene_manifest["pages"][0]["input_json"]).read_text(encoding="utf-8"))
            self.assertEqual([item["unit_id"] for item in scene_page["units"]], [j["unit_id"] for j in jobs[:2]])
            self.assertEqual(scene_page["group_by"], "scene")

    def test_desk_options_accept_openai_and_clean_secret_values(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = EpisodePaths(root, "第01集", root / "work", root / "analysis", root / "delivery",
                                 root / "handoff", root / "batches", root / "gates")
            options = DeskOptions().with_public_overrides({
                "qc_backend": "openai_api", "qc_model": "gpt-6.3-astra", "audit_granularity": "scene",
            })
            desk = Desk(paths, "test-desk-token-value", options)
            with patch.dict("os.environ", {"OPENAI_API_KEY": "mock-openai-secret", "GEMINI_RELAY_API_KEY": "mock-gemini-secret"}):
                cleaned = desk._clean("mock-openai-secret mock-gemini-secret")
            self.assertEqual(options.qc_backend, "openai_api")
            self.assertEqual(options.qc_model, "gpt-6.3-astra")
            self.assertNotIn("mock-openai-secret", cleaned)
            self.assertNotIn("mock-gemini-secret", cleaned)


    def test_run_p2_qc_applies_continuity_pick_and_verdict_override(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = EpisodePaths(root, "第01集", root / "work", root / "analysis", root / "delivery",
                                 root / "handoff", root / "batches", root / "gates")
            page_dir = root / "page"
            page_dir.mkdir()
            board = page_dir / "board.png"
            candidate_a, candidate_b = root / "candidate_a.png", root / "candidate_b.png"
            for path, color in ((board, "white"), (candidate_a, "blue"), (candidate_b, "green")):
                Image.new("RGB", (40, 24), color).save(path)
            input_path, review_path = page_dir / "page_01_input.json", page_dir / "page_01_review.json"
            input_path.write_text(json.dumps({"units": [{
                "unit_id": "segment_01_a", "segment_key": "segment_01", "continuity_group": "ms_01",
                "board_filename": board.name, "candidate_paths": [str(candidate_a), str(candidate_b)],
                "candidate_indices": [1, 2],
            }]}), encoding="utf-8")
            packed = {"batch_id": "batch01", "pages": [{"status": "PACKED", "page_index": 1,
                "input_json": str(input_path), "expected_review_json": str(review_path)}]}

            class FakeAdapter:
                def __init__(self, *_args, **_kwargs):
                    self.calls = []

                def run(self, req, session=None):
                    self.calls.append(session)
                    if len(self.calls) == 1:
                        payload = {"units": [{"unit_id": "segment_01_a", "pick_index": 1, "verdict": "PASS",
                                  "chosen_source": "INITIAL", "reason": "主帧人物衣色动作清楚，平视构图完整且光影均匀。",
                                  "remedy_category": None, "remedy_prompt": None, "defect_tags": []}]}
                    else:
                        payload = {"mode": "scene_continuity_review", "continuity_status": "FAIL",
                                   "overrides": {"segment_01_a": {
                            "pick_index": 2, "verdict": "REMEDY", "reason": "第二候选服色更连贯但手部有畸变，近景高光偏硬。",
                            "remedy_category": "prompt_fix", "remedy_prompt": "1) Reference Mapping: keep the same face. 2) Camera: close shot. 3) Pose: natural hands. 4) Environment: same room. 5) Lighting & Style: clean image.",
                            "defect_tags": ["hand_distortion"],
                        }}}
                    handle = SessionHandle("openai_api", "openai_session:mock", user_count=len(self.calls),
                                           answer_count=len(self.calls), model="gpt-6.2-sol")
                    return AdapterResponse(json.dumps(payload), [payload], "openai_api", f"run{len(self.calls)}",
                                           session=handle, model="gpt-6.2-sol")

                def close(self):
                    pass

            fake = FakeAdapter()

            def apply(*_args, **_kwargs):
                review = json.loads(review_path.read_text(encoding="utf-8"))
                self.assertEqual(review["units"][0]["pick_index"], 2)
                self.assertEqual(review["units"][0]["verdict"], "REMEDY")
                return {"passed": True, "round": 1}

            with patch("ext_collab.p2_ops.pack_p2_qc", return_value=packed), \
                 patch("ext_collab.adapters.openai_api_adapter.OpenAIApiAdapter", return_value=fake), \
                 patch("ext_collab.p2_ops.apply_p2_qc", side_effect=apply):
                result = run_p2_qc(paths, batch="batch01")
            self.assertTrue(result["passed"])
            self.assertEqual(len(fake.calls), 2)
            self.assertEqual(fake.calls[0], None)
            self.assertEqual(fake.calls[1].url, "openai_session:mock")



if __name__ == "__main__":
    unittest.main()
