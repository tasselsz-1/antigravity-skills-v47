"""Offline contracts against the installed SDK, with a fake browser and temporary state."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import inspect
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4


def load_tests(loader, tests, pattern):
    if importlib.util.find_spec("gflow_cli") is not None:
        return tests

    appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    python = appdata / "uv" / "tools" / "gflow-cli" / "Scripts" / "python.exe"

    def exercise(name):
        result = subprocess.run(
            [str(python), "-u", "-B", "-m", "unittest", f"{__name__}.FlowSdkContractTest.{name}", "-v"],
            cwd=Path(__file__).resolve().parent, capture_output=True, encoding="utf-8", errors="replace",
            timeout=30, check=False,
        )
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

    suite = unittest.TestSuite()
    for name in loader.getTestCaseNames(FlowSdkContractTest):
        suite.addTest(unittest.FunctionTestCase(lambda name=name: exercise(name), description=name))
    return suite


class FlowSdkContractTest(unittest.TestCase):
    def setUp(self) -> None:
        import flow_traffic_guard as guard

        env_patch = patch.dict(os.environ, {"FLOW_ACCOUNTS_CONFIG": "off"}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.guard = guard
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ledger = self.root / "ledger.json"

    def test_three_worker_constructors_bind_to_the_installed_sdk(self) -> None:
        import flow_session_worker as image
        import flow_video_worker as video
        from gflow_cli.api import FlowApiClient
        from gflow_cli.api.submit_policy import BrowserVisibility

        async def exercise(worker, daemon):
            runtime = worker._load_gflow_runtime()
            factory = MagicMock()
            factory.return_value.__aenter__.return_value = SimpleNamespace(
                visibility=BrowserVisibility.HEADED, transport=SimpleNamespace(name="ui_automation"),
            )
            recorder = MagicMock()
            settings = SimpleNamespace(browser_engine="playwright")
            profile = self.root / "profile"
            runtime.update(
                FlowApiClient=factory, OperationRecorder=SimpleNamespace(open=Mock(return_value=recorder)),
                _resolve_profile=Mock(return_value="test"), _make_provider_dir=Mock(return_value=profile),
            )
            args = argparse.Namespace(profile="test", browser_engine="playwright", mock_ipc=False,
                                      out_dir=str(self.root), ledger_path=str(self.ledger))
            validate = Mock()
            with (
                patch.object(worker, "_load_gflow_runtime", return_value=runtime),
                patch.object(worker, "_load_settings_with_engine", return_value=settings),
                patch.object(worker, "validate_chrome_profile", validate),
                patch.object(worker, "_emit"),
                patch("sys.stdin", io.StringIO("")),
            ):
                if daemon:
                    async with worker._open_daemon_runtime(args, self.root):
                        pass
                else:
                    self.assertEqual(await worker._run_session(args), 0)
            factory.assert_called_once_with(profile_dir=profile, settings=settings, out_dir=self.root,
                                            visibility=BrowserVisibility.HEADED, transport="ui_automation")
            inspect.signature(FlowApiClient).bind(**factory.call_args.kwargs)
            validate.assert_called_once_with(profile, settings)
            recorder.close.assert_called_once()

        for worker, daemon in [(video, False), (video, True), (image, False)]:
            with self.subTest(worker=worker.__name__, daemon=daemon):
                asyncio.run(exercise(worker, daemon))

    def test_chrome_launch_before_ready_is_recorded_and_relaunch_is_blocked(self) -> None:
        context = SimpleNamespace(close=AsyncMock())
        launch = AsyncMock(return_value=context)
        client = SimpleNamespace(_launch_persistent_context=launch)
        governor = self.guard.TrafficGovernor(self.ledger)
        self.assertIs(self.guard.track_session_chrome(client, self.ledger, "confirmed", "daemon_init"), client)
        self.assertIs(asyncio.run(client._launch_persistent_context({"channel": "chrome"})), context)
        self.assertEqual(governor.summarize(self.guard.TrafficPolicy())["chrome_launches_day"], 1)
        with self.assertRaises(RuntimeError):
            asyncio.run(client._launch_persistent_context({"channel": "chrome"}))
        launch.assert_awaited_once()

        failed = SimpleNamespace(_launch_persistent_context=AsyncMock(side_effect=RuntimeError("start failed")))
        self.guard.track_session_chrome(failed, self.ledger, "failed", "warm_init")
        with self.assertRaisesRegex(RuntimeError, "start failed"):
            asyncio.run(failed._launch_persistent_context({"channel": "chrome"}))
        self.assertEqual(governor.summarize(self.guard.TrafficPolicy())["chrome_launches_day"], 1)

    def test_hot_image_upscale_and_character_sdk_calls_use_the_entered_client(self) -> None:
        import flow_session_worker as worker
        from gflow_cli.api.image_upscale import TargetResolution

        client = SimpleNamespace(
            upsample_image=AsyncMock(return_value=self.root / "actual.webp"),
            create_project=AsyncMock(return_value=SimpleNamespace(project_id="new-project")),
        )
        recorder = object()
        runtime = worker._load_gflow_runtime()
        service = AsyncMock(return_value=SimpleNamespace(entity_id="entity", name="RoleAtlas"))
        resolver = Mock(return_value="owner-project")
        runtime.update(character_create_from_files=service, resolve_upscale_project_id=resolver)
        context = dict(client=client, recorder=recorder, profile_name="isolated", profile_dir=self.root,
                       default_out_dir=self.root, rt=runtime)

        result, dead = asyncio.run(worker._handle_image_op(
            "upscale_image", {"media_id": "media", "scale": "4k", "project_id": "owner-project"},
            **context,
        ))
        self.assertTrue(result["request_sent"])
        self.assertFalse(dead)
        resolver.assert_called_once_with(media_id="media", explicit="owner-project", profile_name="isolated")
        client.upsample_image.assert_awaited_once_with(
            media_id="media", project_id="owner-project", target_resolution=TargetResolution.RES_4K,
            out_path=self.root / "media_4k.png",
        )
        self.assertEqual(result["out_path"], str(self.root / "actual.webp"))

        portrait = self.root / "portrait.png"
        portrait.touch()
        result, dead = asyncio.run(worker._handle_image_op("create_character", {
            "name": "RoleAtlas", "portrait": str(portrait), "project_name": "new workspace",
        }, **context))
        self.assertTrue(result["request_sent"])
        self.assertFalse(dead)
        self.assertEqual((result["entity_id"], result["project_id"]), ("entity", "new-project"))
        client.create_project.assert_awaited_once_with(title="new workspace")
        service.assert_awaited_once_with(
            client, recorder, profile_name="isolated", profile_dir=self.root,
            project_id="new-project", name="RoleAtlas", portrait=portrait, body=None,
        )

    def test_worker_environment_overrides_inherited_defaults(self) -> None:
        import flow_session_worker as image
        import flow_video_worker as video

        inherited = {"GFLOW_CLI_HEADLESS": "1", "GFLOW_CLI_BROWSER_VISIBILITY": "auto",
                     "GFLOW_CLI_TRANSPORT": "direct_http"}
        for worker in (image, video):
            with self.subTest(worker=worker.__name__), patch.dict(os.environ, inherited):
                settings_at_read = Mock(side_effect=lambda: dict(os.environ))
                runtime = worker._load_gflow_runtime()
                runtime.update(get_settings=settings_at_read, reset_settings=Mock())
                loaded = worker._load_settings_with_engine(runtime, "playwright")
                self.assertEqual(loaded["GFLOW_CLI_BROWSER_VISIBILITY"], "headed")
                self.assertEqual(loaded["GFLOW_CLI_TRANSPORT"], "ui_automation")
        env = self.guard.flow_subprocess_env(inherited)
        self.assertEqual(env["GFLOW_CLI_BROWSER_VISIBILITY"], "headed")
        self.assertEqual(env["GFLOW_CLI_TRANSPORT"], "ui_automation")

    def test_uuid_frame_metadata_reaches_video_dto(self) -> None:
        import flow_video_worker as video
        from gflow_cli.errors import ConfigurationError

        runtime = video._load_gflow_runtime()
        start, end, project, other = (str(uuid4()) for _ in range(4))
        cached = self.root / "start.png"
        lookup = Mock(return_value=(
            {start: "start", end: "end"}, {start: (cached, "abc")},
            {start: project, end: other},
        ))
        runtime.update(_media_picker_metadata=lookup,
                       resolve_and_apply=AsyncMock(side_effect=lambda client, req, **kw: req),
                       wire_refresh_resolver=Mock(return_value=None))
        client = SimpleNamespace(generate_video=AsyncMock(side_effect=ConfigurationError("test stop")))
        asyncio.run(video._handle_generate_video(
            {"mode": "i2v", "prompt": "frame test", "start_image": start, "end_image": end,
             "project_id": project, "max_credits": 0},
            client=client, recorder=Mock(), settings=SimpleNamespace(max_credits=None),
            profile_name="test", profile_dir=self.root, default_out_dir=self.root, rt=runtime,
        ))
        lookup.assert_called_once_with([start, end], "test")
        req = client.generate_video.await_args.kwargs["req"]
        self.assertTrue(req.start_image_ref_in_project)
        self.assertFalse(req.end_image_ref_in_project)
        self.assertEqual(req.end_image_ref_display_name, "end")
        self.assertEqual((req.start_image_ref_local_path, req.start_image_ref_local_sha256), (cached, "abc"))

    def test_click_upscale_flags_and_parse_failure(self) -> None:
        from click.testing import CliRunner
        from gflow_cli.cli_image import upscale as image_upscale
        from gflow_cli.cli_video_upscale import upscale as video_upscale
        from flow_runner import _gflow_args_to_video_worker_payload

        def opts(command):
            return {opt for param in command.params for opt in getattr(param, "opts", ())}

        self.assertTrue({"--json", "--browser-visibility"} <= opts(video_upscale))
        self.assertTrue({"--json", "--transport"} <= opts(image_upscale))
        self.assertNotIn("--browser-visibility", opts(image_upscale))
        result = CliRunner().invoke(image_upscale, ["--browser-visibility", "headed", "--json"])
        self.assertEqual(result.exit_code, 2)
        self.assertIn("No such option", result.stderr)
        self.assertFalse(self.guard.business_json(result.stdout, failed=True))
        payload = _gflow_args_to_video_worker_payload(
            "j", ["video", "i2v", "--browser-visibility", "headed", "--transport", "ui_automation",
                  "-i", "first.png", "--end-frame", "last.png", "a prompt"], self.root,
        )
        self.assertEqual((payload["prompt"], payload["start_image"], payload["end_image"]),
                         ("a prompt", "first.png", "last.png"))

    def test_doctor_blocks_before_network_and_stops_at_failed_auth(self) -> None:
        import contextlib
        import subprocess

        guard = self.guard
        governor = guard.TrafficGovernor(self.ledger)
        run = Mock(return_value=subprocess.CompletedProcess([], 3, "", "profile locked"))
        offline = guard.run_doctor_checks(governor, "fake", "test", run, online=False)
        self.assertEqual(offline["auth_status"], {"status": "skipped", "skip_reason": "offline"})
        run.assert_not_called()
        with patch.object(guard, "SingleFlightLock", return_value=contextlib.nullcontext()):
            online = guard.run_doctor_checks(governor, "fake", "test", run, online=True)
        run.assert_called_once_with("fake", ["auth", "status", "--profile", "test"], timeout=45)
        self.assertEqual(online["auth_status"]["status"], "fail")
        self.assertEqual(online["credits_probe"]["skip_reason"], "auth_failed")
        governor.trip_breaker("WAF 403", requires_manual_reset=True, is_waf=True)
        run.reset_mock()
        blocked = guard.run_doctor_checks(governor, "fake", "test", run, online=True)
        self.assertEqual(blocked["auth_status"]["skip_reason"], "breaker")
        run.assert_not_called()

    def test_frame_hashes_ignore_route_option_values(self) -> None:
        from flow_runner import _extract_job_input_image_hashes

        first, last, ignored = [self.root / name for name in ("first.png", "last.png", "ignored.png")]
        for file in (first, last, ignored):
            file.write_bytes(file.name.encode())
        hashes = _extract_job_input_image_hashes({
            "gflow_args": ["video", "i2v", "--browser-visibility", "--initial-frame", str(ignored),
                           "--transport", "ui_automation", "-i", str(first), "--end-frame", str(last)],
        })
        self.assertEqual(hashes, [self.guard.compute_file_sha256(file) for file in (first, last)])

    def test_structured_errors_preserve_legacy_codes_and_submit_evidence(self) -> None:
        from gflow_cli.api._flow_session import RelaunchFailed
        from gflow_cli.errors import RpcResponseUnavailableError, TransportTimeoutError, UpscaleUnavailableError
        from gflow_cli.json_output import error_payload

        guard = self.guard
        for rc, legacy in [(42, 6), (43, 7), (44, 9)]:
            self.assertEqual(guard.decode_gflow_failure(rc, "", "")["legacy_code"], legacy)
        unavailable = UpscaleUnavailableError("HTTP 403")
        sdk_json = "trace: {invalid}\n" + json.dumps(error_payload(unavailable))
        self.assertFalse(guard.is_waf_failure(22, sdk_json, "HTTP 403"))
        self.assertTrue(guard.is_waf_failure(7, "", "PUBLIC_ERROR_UNUSUAL_ACTIVITY"))
        governor = guard.TrafficGovernor(self.ledger)
        governor.record_event("image_upscale", "e", "j", 0, "UPSCALE_UNAVAILABLE",
                              exit_code=22, is_waf=False)
        self.assertIsNone(governor.network_block())
        failure = guard.decode_gflow_failure(
            43, json.dumps(error_payload(RpcResponseUnavailableError("missing reply"))), "",
        )
        self.assertEqual(failure["legacy_code"], 7)
        self.assertTrue(failure["request_sent"])
        self.assertTrue(guard.needs_reconciliation(failure))
        self.assertTrue(guard.request_sent_by_exception(RelaunchFailed("Flow refused the token before relaunch"), ()))
        timeout = TransportTimeoutError("free upscale wait", charged="no")
        self.assertTrue(guard.request_sent_by_exception(timeout, (), phase="upscale"))
        self.assertTrue(guard.decode_gflow_failure(23, "", "", {"request_sent": True})["request_sent"])
        self.assertFalse(guard.decode_gflow_failure(23, "", "", {"request_sent": False})["request_sent"])

    def test_cooldown_blocks_reset_and_daemon_health_until_eligible(self) -> None:
        from flow_runner import probe_video_daemon

        guard = self.guard
        governor = guard.TrafficGovernor(self.ledger)
        governor.trip_breaker("WAF 403", requires_manual_reset=True, is_waf=True)
        self.assertIsNotNone(governor.network_block())
        with self.assertRaises(ValueError):
            governor.reset_breaker()
        daemon_state = self.root / "daemon.json"
        daemon_state.write_text(json.dumps({"token": "fake", "port": 12345}), encoding="utf-8")
        capabilities = {"ok": True, "event": "pong", "engine": "playwright", "gflow_version": "0.110.0",
                        "transport": "ui_automation", "visibility": "headed", "chrome_channel": "chrome",
                        "idle_timeout_sec": 1500, "page_max_mints": 9, "page_max_age_sec": 3300}
        for info in (capabilities, {**capabilities, "idle_timeout_sec": 0}):
            with patch("flow_runner._daemon_rpc", return_value=info) as rpc:
                self.assertFalse(probe_video_daemon(daemon_state, governor=governor)["healthy"])
                self.assertEqual([c.args[3]["op"] for c in rpc.call_args_list], ["ping"])
        governor.reset_breaker(force=True)
        self.assertIsNone(governor.network_block())
        with patch("flow_runner._daemon_rpc", side_effect=[capabilities, {"healthy": True}]) as rpc:
            self.assertTrue(probe_video_daemon(daemon_state, governor=governor)["healthy"])
            self.assertEqual([c.args[3]["op"] for c in rpc.call_args_list], ["ping", "health_check"])

    def test_rotation_and_first_refusal_close_only_the_intended_page(self) -> None:
        import flow_video_worker as video

        async def exercise():
            old_page = SimpleNamespace(close=AsyncMock(), is_closed=Mock(return_value=False))
            new_page = SimpleNamespace(close=AsyncMock(), is_closed=Mock(return_value=False))
            context = SimpleNamespace(new_page=AsyncMock(return_value=new_page))
            queue = asyncio.Queue(maxsize=1)
            gate = asyncio.Event()
            client = SimpleNamespace(
                page=new_page, _context=context, _page=old_page, _pages=[old_page], _page_queue=queue,
                _relaunch_gate=gate, _relaunch_lock=asyncio.Lock(),
                transport=SimpleNamespace(_page=old_page, _generate_lock=asyncio.Lock()),
                settings=SimpleNamespace(concurrency=1),
            )
            self.assertFalse((await self.guard.rotate_warm_page(client, "borrowed"))["rotated"])
            queue.put_nowait(old_page)
            self.assertFalse((await self.guard.rotate_warm_page(client, "relaunch"))["rotated"])
            context.new_page.assert_not_awaited()
            gate.set()
            self.assertTrue((await self.guard.rotate_warm_page(client, "idle"))["rotated"])
            old_page.close.assert_awaited_once()
            self.assertIs(queue.get_nowait(), new_page)
            self.assertIs(client.transport._page, new_page)
            payload = {"ok": False, "exit_code": 10, "error_type": "WafRejectionError"}
            await video._apply_real_post_lifecycle(payload, client, video._WarmPageLifecycle(max_mints=9, max_age_sec=3300))
            self.assertTrue(payload["session_dead"])
            new_page.close.assert_awaited_once()
            context.new_page.assert_awaited_once()

        asyncio.run(exercise())

    def test_upscale_uses_exact_local_business_path(self) -> None:
        folder = self.root / "out"
        output = folder / "videos" / "2026-12-01" / "test_1080p.mp4"
        output.parent.mkdir(parents=True)
        output.touch()
        outside = self.root / "outside.mp4"
        outside.touch()
        good = {"status": "ok", "media_id": "test", "project_id": "p", "scale": "1080p", "path": str(output)}

        def parse(**override):
            stdout = "log {unstructured}\n" + json.dumps(good | override)
            return self.guard.verified_upscale_path(stdout, folder, "test", "1080p", (".mp4",), project_id="p")

        self.assertEqual(parse(), output.resolve())
        for override in ({"path": str(outside)}, {"path": "gs://bucket/media.mp4"},
                         {"media_id": "wrong"}, {"project_id": "wrong"}, {"scale": "270p"}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                parse(**override)

    def test_i2v_local_frame_reuses_upload_reference_in_place(self) -> None:
        import flow_video_worker as video
        from gflow_cli.api.image import ImageRef
        from gflow_cli.errors import ConfigurationError, MediaUploadRejectedError

        runtime = video._load_gflow_runtime()
        project = str(uuid4())
        uploaded_uuid = str(uuid4())
        cached_uuid = str(uuid4())
        start_file = self.root / "start_local.png"
        end_file = self.root / "end_local.png"
        start_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        end_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x01" * 32)

        # Case 1: Fresh local start_image -> upload_reference_in_place + DB record -> zero-upload UUID in GenerateVideoRequest
        rt1 = dict(runtime)
        rt1.update(
            recorded_in_place_upload=Mock(return_value=None),
            resolve_and_apply=AsyncMock(side_effect=lambda client, req, **kw: req),
            wire_refresh_resolver=Mock(return_value=None),
            record_failed_operation_safe=Mock(),
        )
        ref_out = ImageRef(name=uploaded_uuid, display_name="start_local-abc123.png", in_project=True)
        client1 = SimpleNamespace(
            upload_reference_in_place=AsyncMock(return_value=ref_out),
            generate_video=AsyncMock(side_effect=ConfigurationError("stop after dto")),
        )
        recorder1 = Mock()
        payload1, _ = asyncio.run(video._handle_generate_video(
            {"mode": "i2v", "prompt": "in-place test", "start_image": str(start_file),
             "project_id": project, "max_credits": 30},
            client=client1, recorder=recorder1, settings=SimpleNamespace(max_credits=None),
            profile_name="test", profile_dir=self.root, default_out_dir=self.root, rt=rt1,
        ))
        client1.upload_reference_in_place.assert_awaited_once_with(project, start_file.resolve())
        recorder1.record_upload_image.assert_called_once()
        req1 = client1.generate_video.await_args.kwargs["req"]
        self.assertIsNone(req1.start_image)
        self.assertEqual(req1.start_image_ref_id, uploaded_uuid)
        self.assertEqual(req1.start_image_ref_display_name, "start_local-abc123.png")
        self.assertTrue(req1.start_image_ref_in_project)
        self.assertEqual(payload1["in_place_frame_uploads"], 1)
        self.assertEqual(payload1["in_place_frame_reused"], 0)
        self.assertEqual(payload1["upload_tokens"], 1)
        self.assertTrue(payload1["uploads_sent"])
        self.assertFalse(payload1["upload_uncertain"])
        self.assertEqual(payload1["preuploaded_frame_ids"], {"start": uploaded_uuid})

        # Case 2: Same file already recorded in gflow.db for this project -> 0 uploads
        rt2 = dict(runtime)
        rt2.update(
            recorded_in_place_upload=Mock(
                return_value=ImageRef(name=cached_uuid, display_name="cached-cap.png", in_project=True)
            ),
            resolve_and_apply=AsyncMock(side_effect=lambda client, req, **kw: req),
            wire_refresh_resolver=Mock(return_value=None),
            record_failed_operation_safe=Mock(),
        )
        client2 = SimpleNamespace(
            upload_reference_in_place=AsyncMock(),
            generate_video=AsyncMock(side_effect=ConfigurationError("stop after dto")),
        )
        payload2, _ = asyncio.run(video._handle_generate_video(
            {"mode": "i2v", "prompt": "dedup test", "start_image": str(start_file),
             "project_id": project, "max_credits": 30},
            client=client2, recorder=Mock(), settings=SimpleNamespace(max_credits=None),
            profile_name="test", profile_dir=self.root, default_out_dir=self.root, rt=rt2,
        ))
        client2.upload_reference_in_place.assert_not_awaited()
        req2 = client2.generate_video.await_args.kwargs["req"]
        self.assertIsNone(req2.start_image)
        self.assertEqual(req2.start_image_ref_id, cached_uuid)
        self.assertEqual(payload2["upload_tokens"], 0)
        self.assertFalse(payload2["uploads_sent"])
        self.assertFalse(payload2["upload_uncertain"])
        self.assertEqual(payload2["in_place_frame_reused"], 1)

        # Case 3: Host returns None (labs fallback) -> keep local start_image intact
        rt3 = dict(runtime)
        rt3.update(
            recorded_in_place_upload=Mock(return_value=None),
            resolve_and_apply=AsyncMock(side_effect=lambda client, req, **kw: req),
            wire_refresh_resolver=Mock(return_value=None),
            record_failed_operation_safe=Mock(),
        )
        client3 = SimpleNamespace(
            upload_reference_in_place=AsyncMock(return_value=None),
            generate_video=AsyncMock(side_effect=ConfigurationError("stop after dto")),
        )
        asyncio.run(video._handle_generate_video(
            {"mode": "i2v", "prompt": "labs fallback", "start_image": str(start_file),
             "project_id": project, "max_credits": 30},
            client=client3, recorder=Mock(), settings=SimpleNamespace(max_credits=None),
            profile_name="test", profile_dir=self.root, default_out_dir=self.root, rt=rt3,
        ))
        req3 = client3.generate_video.await_args.kwargs["req"]
        self.assertEqual(req3.start_image, start_file.resolve())
        self.assertIsNone(req3.start_image_ref_id)

        # Case 4: Pre-upload fails on start_image when end_image is also local -> only 1 uncertain, request_sent=False
        rt4 = dict(runtime)
        rt4.update(
            recorded_in_place_upload=Mock(return_value=None),
            resolve_and_apply=AsyncMock(side_effect=lambda client, req, **kw: req),
            wire_refresh_resolver=Mock(return_value=None),
            record_failed_operation_safe=Mock(),
        )
        client4 = SimpleNamespace(
            upload_reference_in_place=AsyncMock(side_effect=MediaUploadRejectedError(detail="maseQ timeout")),
            generate_video=AsyncMock(),
        )
        payload4, _ = asyncio.run(video._handle_generate_video(
            {"mode": "i2v", "prompt": "fail test", "start_image": str(start_file),
             "end_image": str(end_file), "project_id": project, "max_credits": 30},
            client=client4, recorder=Mock(), settings=SimpleNamespace(max_credits=None),
            profile_name="test", profile_dir=self.root, default_out_dir=self.root, rt=rt4,
        ))
        client4.generate_video.assert_not_awaited()
        self.assertFalse(payload4["ok"])
        self.assertFalse(payload4["request_sent"])
        self.assertEqual(payload4["upload_tokens"], 1)
        self.assertFalse(payload4["uploads_sent"])
        self.assertTrue(payload4["upload_uncertain"])


if __name__ == "__main__":
    unittest.main()
