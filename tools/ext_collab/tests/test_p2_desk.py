import base64
import inspect
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import wave
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ext_collab.common import resolve_episode_paths
from ext_collab.ext_desk import Desk, create_desk_server
import ext_collab.p2_desk as p2_desk


TOKEN = "p2_fixture_0123456789_ABCDEFGHIJKLMNO"


class FakeCompleted:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class P2DeskRegressionTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ep_dir = self.root / "中间文件" / "原片分析" / "第02集"
        self.work_dir = self.root / "中间文件" / "在制工作区" / "第02集"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.paths = resolve_episode_paths(self.work_dir)
        self.delivery_dir = self.paths.delivery_dir
        self.batch_dir = self.paths.batches_dir / "批次01"
        self.board_events_file = self.root / "board_events.jsonl"

        for p in (
            self.ep_dir,
            self.work_dir,
            self.delivery_dir / "声线",
            self.batch_dir,
            self.batch_dir / "unit_01",
        ):
            p.mkdir(parents=True, exist_ok=True)

        (self.batch_dir / "jobs.json").write_text(
            json.dumps(
                {
                    "batch_id": "批次01",
                    "wave": 1,
                    "jobs": [
                        {"unit_id": "unit_01", "text": "测试画面", "prompt": "测试提示词"}
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (self.batch_dir / "unit_01" / "prompt.txt").write_text(
            "测试提示词", encoding="utf-8"
        )

        self.old_env = {}
        env_overrides = {
            "DESK_TOKEN": TOKEN,
            "EXT_DESK_TOKEN": TOKEN,
            "P2_DESK_TOKEN": TOKEN,
            "EXT_COLLAB_TOKEN": TOKEN,
            "EXT_COLLAB_BOARD_EVENTS_FILE": str(self.board_events_file),
        }
        for name, val in env_overrides.items():
            self.old_env[name] = os.environ.get(name)
            os.environ[name] = val

        self.desk = Desk(self.paths, TOKEN)
        self.p2 = self.desk.p2
        self.calls = []
        self.p2.runner = self._runner

        self.server = create_desk_server(self.desk, "127.0.0.1", 0)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.port = self.server.server_address[1]
        self.cookie = ""
        self._unlock()

    def _wait_idle(self, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            worker = self.p2.worker
            if worker is None or not worker.is_alive():
                if self.p2.job is None:
                    return
            time.sleep(0.02)

    def tearDown(self):
        try:
            self.server.shutdown()
            self.server.server_close()
        finally:
            self.thread.join(timeout=1)
            for name, value in self.old_env.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            self.tmp.cleanup()

    def _build_desk(self):
        candidates = []
        for name in ("Desk", "ExtDesk", "ExternalDesk", "DeskApp"):
            obj = getattr(ext_desk, name, None)
            if inspect.isclass(obj):
                candidates.append(obj)

        for cls in candidates:
            attempts = (
                ((str(self.root),), {}),
                ((self.root,), {}),
                ((str(self.ep_dir),), {}),
                ((self.ep_dir,), {}),
                ((), {"project_root": str(self.root)}),
                ((), {"root": str(self.root)}),
                ((), {"project_root": self.root}),
                ((), {"root": self.root}),
            )
            for args, kwargs in attempts:
                try:
                    desk = cls(*args, **kwargs)
                except Exception:
                    continue
                if hasattr(desk, "p2"):
                    return desk

        for cls_name in ("P2Desk", "P2DeskBackend", "P2Backend"):
            cls = getattr(p2_desk, cls_name, None)
            if inspect.isclass(cls):
                for args, kwargs in (
                    ((str(self.root),), {}),
                    ((self.root,), {}),
                    ((str(self.ep_dir),), {}),
                    ((self.ep_dir,), {}),
                    ((), {"project_root": str(self.root)}),
                    ((), {"root": str(self.root)}),
                ):
                    try:
                        return cls(*args, **kwargs)
                    except Exception:
                        pass

        raise RuntimeError("无法构造 ext_collab desk")

    def _install_runner(self):
        target = self.p2
        for attr in ("runner", "command_runner", "run_command"):
            if hasattr(target, attr):
                setattr(target, attr, self._runner)
                return
        target.runner = self._runner

    def _runner(self, command, *args, **kwargs):
        if isinstance(command, (tuple, list)):
            cmd = [str(x) for x in command]
        else:
            cmd = [str(command)]
        self.calls.append(cmd)
        return FakeCompleted(0, "ok", "")

    def _request(self, method, path, body=None, token=True, headers=None):
        headers = dict(headers or {})
        if token:
            headers.setdefault("X-Desk-Token", TOKEN)
            if self.cookie:
                headers.setdefault("Cookie", self.cookie)
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        else:
            raw = None

        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        result_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, result_headers, data

    def _json(self, method, path, body=None, token=True, headers=None):
        status, hdrs, data = self._request(
            method, path, body=body, token=token, headers=headers
        )
        try:
            value = json.loads(data.decode("utf-8"))
        except Exception:
            value = {}
        return status, hdrs, value, data

    def _unlock(self):
        status, headers, data = self._request(
            "GET", "/p2?token=" + urllib.parse.quote(TOKEN), token=False
        )
        self.assertEqual(status, 200)
        self.cookie = headers.get("set-cookie", "").split(";", 1)[0]

    def _config(self, **values):
        return self._json("POST", "/api/p2/config", values)

    def test_p2_html_route_csp_and_security_static_check(self):
        status, headers, data = self._request("GET", "/p2", token=False)
        self.assertEqual(status, 200)
        unlock = data.decode("utf-8", "replace")
        self.assertIn('action="/p2"', unlock)

        status, headers, data = self._request(
            "GET", "/p2?token=" + urllib.parse.quote(TOKEN), token=False
        )
        self.assertEqual(status, 200)
        html = data.decode("utf-8", "replace")
        self.assertIn("Set-Cookie".lower(), "\n".join(headers))
        csp = headers.get("content-security-policy", "")
        self.assertIn("script-src 'nonce-", csp)
        self.assertIn("style-src 'nonce-", csp)
        self.assertIn("img-src 'self'", csp)
        self.assertIn("media-src 'self'", csp)
        self.assertIn(TOKEN, html)
        self.assertNotIn("gemini_api", html.lower())

        static = re.sub(
            r"<script\b[^>]*>.*?</script\s*>", "", html,
            flags=re.I | re.S
        )
        self.assertEqual([], re.findall(r"\sstyle\s*=", static, re.I))
        self.assertEqual([], re.findall(r"\son[a-z]+\s*=", static, re.I))
        self.assertNotIn("__DESK_BOOTSTRAP__", html)
        self.assertNotIn("__DESK_NONCE__", html)

    def test_p2_state_auth_and_frozen_schema(self):
        status, _, _, _ = self._json("GET", "/api/p2/state", token=False)
        self.assertEqual(status, 403)

        status, _, state, _ = self._json("GET", "/api/p2/state")
        self.assertEqual(status, 200)
        expected = {
            "ok", "episode", "work_dir", "read_only", "phase_status", "config",
            "pipeline", "telemetry", "voice", "stage_a", "waves", "busy",
            "active_job", "last_stop", "logs",
        }
        self.assertEqual(set(state), expected)
        self.assertEqual(len(state["pipeline"]), 7)
        self.assertEqual(len(state["waves"]), 4)
        self.assertIsInstance(state["telemetry"]["primary_api"], dict)
        self.assertGreaterEqual(int(state["telemetry"]["primary_api"].get("limit", 0)), 1)
        self.assertIsNone(state["config"]["image_backend"])
        self.assertEqual(state["config"]["qc_backend"], "openai_api")
        self.assertEqual(state["config"]["qc_model"], "gpt-6.3-astra")
        self.assertIsNone(state["config"]["qc_thinking_level"])

    def test_p2_config_forbids_official_gemini_api_and_locks_backend(self):
        status, _, body, _ = self._config(qc_backend="gemini_api")
        self.assertEqual(status, 400)
        self.assertTrue(
            "OFFICIAL_API_FORBIDDEN_IN_P2" in json.dumps(body)
            or "INVALID_QC_BACKEND" in json.dumps(body)
        )

        status, _, body, _ = self._config(qc_backend="gemini_relay")
        self.assertEqual(status, 400)
        self.assertIn("INVALID_QC_BACKEND", json.dumps(body))

        status, _, _, _ = self._config(
            image_backend="flow", qc_backend="openai_api", board_mode="native"
        )
        self.assertEqual(status, 200)
        config_file = self.p2.config_path
        self.assertTrue(config_file.exists())
        saved = json.loads(config_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["image_backend"], "flow")
        self.assertEqual(saved["qc_backend"], "openai_api")
        self.assertEqual(saved["qc_model"], "gpt-6.3-astra")

        (self.batch_dir / "_flow_work").mkdir(exist_ok=True)
        (self.batch_dir / "_flow_work" / "flow_image_state.json").write_text(
            json.dumps({"generated": [{"unit_id": "unit_01", "path": "x.png"}]}),
            encoding="utf-8",
        )
        status, _, body, _ = self._config(image_backend="codex")
        self.assertEqual(status, 409)
        self.assertIn("BACKEND_LOCKED", json.dumps(body))

    def _unlock_p1_gate(self):
        for name, content in (
            ("待生图帧清单.json", "[]"),
            ("style_and_cast.json", "{}"),
            ("cuts.csv", "shot_id,start,end\n1,0,1\n"),
            ("当前制作审核分类.json", "{}"),
        ):
            (self.work_dir / name).write_text(content, encoding="utf-8")

    def _make_batch(self, batch_id: str, wave: int = 1) -> Path:
        bdir = self.paths.batches_dir / batch_id
        (bdir / "unit_01").mkdir(parents=True, exist_ok=True)
        (bdir / "jobs.json").write_text(
            json.dumps(
                {
                    "batch_id": batch_id,
                    "wave": wave,
                    "jobs": [
                        {"unit_id": "unit_01", "text": "测试画面", "prompt": "测试提示词"}
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return bdir

    def test_p2_batch_generate_gate_and_three_backends(self):
        self._unlock_p1_gate()
        self._make_batch("批次02", wave=1)
        self._make_batch("批次03", wave=1)

        status, _, body, _ = self._json(
            "POST", "/api/p2/batch/generate",
            {"batch_id": "批次01", "round": 1}
        )
        self.assertEqual(status, 409)
        self.assertIn("BACKEND_NOT_LOCKED", json.dumps(body))

        self._config(image_backend="codex")
        status, _, body, _ = self._json(
            "POST", "/api/p2/batch/generate",
            {"batch_id": "批次01", "round": 1}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body.get("mode"), "agy_handoff")
        self.assertIn("codex_generate_batch", json.dumps(body))

        self._config(image_backend="local")
        status, _, body, _ = self._json(
            "POST", "/api/p2/batch/generate",
            {"batch_id": "批次01", "round": 1}
        )
        self.assertEqual(status, 409)
        self.assertIn("MIXED_BACKEND_FORBIDDEN", json.dumps(body))

        status, _, body, _ = self._json(
            "POST", "/api/p2/batch/generate",
            {"batch_id": "批次02", "round": 1}
        )
        self.assertEqual(status, 200)
        self.assertIn("quota", json.dumps(body).lower())
        self.assertIn("hard", json.dumps(body).lower())

        self._config(image_backend="flow")
        self.calls.clear()
        # Exercise both states against a test-owned lock, even if a production job is running.
        temporary_lock = self.root / ".gemini" / "gflow_single_flight.lock"
        temporary_lock.parent.mkdir()
        temporary_lock.touch()
        body = {"batch_id": "批次03", "round": 1}
        with patch.object(Path, "home", return_value=self.root):
            status, _, payload, _ = self._json("POST", "/api/p2/batch/generate", body)
            self.assertEqual(status, 409)
            self.assertIn("FLOW_SINGLE_FLIGHT_LOCKED", json.dumps(payload))
            temporary_lock.unlink()
            status, _, _, _ = self._json("POST", "/api/p2/batch/generate", body)
        self.assertEqual(status, 202)
        self._wait_idle()
        text = "\n".join(" ".join(x) for x in self.calls)
        self.assertIn("flow_image_runner.py", text)
        self.assertIn("plan", text)
        self.assertIn("--model nano3 --fallback-policy auto", text)
        self.assertIn("run", text)
        self.assertNotIn("--force-local", text)

        # 验证 flow_fallback_policy="nano3" 锁定模型并传 strict
        self._config(image_backend="flow", flow_fallback_policy="nano3")
        self._make_batch("批次04", wave=1)
        self.calls.clear()
        with patch.object(Path, "home", return_value=self.root):
            status, _, _, _ = self._json("POST", "/api/p2/batch/generate", {"batch_id": "批次04", "round": 1})
        self.assertEqual(status, 202)
        self._wait_idle()
        text_n3 = "\n".join(" ".join(x) for x in self.calls)
        self.assertIn("--model nano3 --fallback-policy strict", text_n3)

    def test_p2_qc_run_and_submit_validation_gates(self):
        status, _, body, _ = self._json(
            "POST", "/api/p2/batch/qc/run",
            {"batch_id": "批次01", "round": 1, "qc_backend": "gemini_api"}
        )
        self.assertEqual(status, 400)
        self.assertIn("OFFICIAL_API_FORBIDDEN_IN_P2", json.dumps(body))

        status, _, body, _ = self._json(
            "POST", "/api/p2/batch/qc/run",
            {"batch_id": "批次01", "round": 1, "qc_backend": "gemini_relay"}
        )
        self.assertEqual(status, 400)
        self.assertIn("INVALID_QC_BACKEND", json.dumps(body))

        # Missing / {} / corrupt JSON / legacy relay configs must all dispatch openai_api + gpt-6.3-astra
        for raw_cfg, payload in (
            (None, {"batch_id": "批次01", "round": 1}),
            ("{}", {"batch_id": "批次01", "round": 1}),
            ("{corrupt-json", {"batch_id": "批次01", "round": 1}),
            (
                json.dumps({"qc_backend": "gemini_relay", "qc_model": "gemini-4-neon"}),
                {"batch_id": "批次01", "round": 1},
            ),
            (
                json.dumps({"qc_backend": "gemini_relay", "qc_model": "gemini-4-neon"}),
                {"batch_id": "批次01", "round": 1, "qc_backend": "openai_api"},
            ),
        ):
            if raw_cfg is None:
                self.p2.config_path.unlink(missing_ok=True)
            else:
                self.p2.config_path.parent.mkdir(parents=True, exist_ok=True)
                self.p2.config_path.write_text(raw_cfg, encoding="utf-8")
            self.calls.clear()
            status, _, _, _ = self._json("POST", "/api/p2/batch/qc/run", payload)
            self.assertEqual(status, 202)
            self._wait_idle()
            self.assertTrue(self.calls)
            cmd = self.calls[-1]
            self.assertIn("run-p2-qc", cmd)
            self.assertEqual(cmd[cmd.index("--qc-backend") + 1], "openai_api")
            self.assertEqual(cmd[cmd.index("--qc-model") + 1], "gpt-6.3-astra")
            self.assertNotIn("gemini_relay", cmd)
            self.assertNotIn("gemini-4-neon", cmd)

        status, _, body, _ = self._json(
            "POST", "/api/p2/batch/qc/submit",
            {
                "batch_id": "批次01",
                "inspector_agent": "desktop_assist",
                "units": [{"unit_id": "unit_01", "verdict": "PASS", "reason": "太短"}],
            }
        )
        self.assertEqual(status, 400)
        self.assertIn("REVIEW_REASON_TOO_SHORT", json.dumps(body))

        (self.batch_dir / "p2_backend.json").write_text(
            json.dumps({"backend": "flow", "author_agent": "google_flow"}),
            encoding="utf-8",
        )
        status, _, body, _ = self._json(
            "POST", "/api/p2/batch/qc/submit",
            {
                "batch_id": "批次01",
                "inspector_agent": "google_flow",
                "units": [
                    {
                        "unit_id": "unit_01",
                        "verdict": "PASS",
                        "reason": "这是一个足够长的独立复核理由说明文本",
                    }
                ],
            }
        )
        self.assertEqual(status, 400)
        self.assertIn("INDEPENDENT_INSPECTOR_REQUIRED", json.dumps(body))

    def test_p2_audio_range_and_path_traversal_protection(self):
        wav_path = self.delivery_dir / "声线" / "角色01_说话_声线参考.wav"
        with wave.open(str(wav_path), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(48000)
            out.writeframes(b"\0\0" * 4800)

        rel = urllib.parse.quote(str(wav_path))
        status, headers, data = self._request("GET", "/api/p2/audio?path=" + rel)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "audio/wav")
        self.assertEqual(headers.get("accept-ranges"), "bytes")
        self.assertGreater(len(data), 16)

        status, _, data = self._request(
            "GET", "/api/p2/audio?path=" + rel,
            headers={"Range": "bytes=0-15"}
        )
        self.assertEqual(status, 206)
        self.assertEqual(len(data), 16)

        for bad in ("../outside.wav", "foo.txt", "foo.json"):
            status, _, _ = self._request(
                "GET", "/api/p2/audio?path=" + urllib.parse.quote(bad)
            )
            self.assertEqual(status, 403)

    def test_p2_batch_detail_and_traversal_block(self):
        status, _, body, _ = self._json(
            "GET", "/api/p2/batch?id=" + urllib.parse.quote("批次01")
        )
        self.assertEqual(status, 200)
        self.assertIsInstance(body.get("units"), list)
        self.assertGreaterEqual(len(body["units"]), 1)

        status, _, _, _ = self._json(
            "GET", "/api/p2/batch?id=" + urllib.parse.quote("../outside")
        )
        self.assertIn(status, (400, 403))

    def test_p2_cli_actions_use_exact_flags_and_no_local_voice(self):
        status, _, body, _ = self._json(
            "POST", "/api/p2/voice/build", {"provider": "local"}
        )
        self.assertEqual(status, 400)
        self.assertIn("REMOTE_VOICE_PROVIDER_REQUIRED", json.dumps(body))

        self.calls.clear()
        actions = (
            ("/api/p2/voice/build", {"provider": "colab"}),
            ("/api/p2/stage-a/prototype-sheet", {}),
            ("/api/p2/batch/extract-fallback", {"batch_id": "批次01"}),
            ("/api/p2/organize", {}),
        )
        for path, payload in actions:
            status, _, _, _ = self._json("POST", path, payload)
            self.assertEqual(status, 202, f"Expected 202 for {path}")
            self._wait_idle()

        text = "\n".join(" ".join(x) for x in self.calls)
        self.assertIn("batch_ops.py", text)
        self.assertIn("build-voice-colab", text)
        self.assertIn("--project-root", text)
        self.assertIn(str(self.root), text)
        self.assertIn("--stage voice-ref", text)
        self.assertIn("--gpu L4", text)
        self.assertIn("prototype-sheet", text)
        self.assertIn("--stage wave1", text)
        self.assertIn("ext_bridge.py", text)
        self.assertIn("extract-fallback", text)
        self.assertIn("organize", text)
        self.assertIn("phase-status", text)
        self.assertIn("--ep-dir", text)

    def test_p2_voice_manifest_discovery_field_alignment_and_human_review(self):
        import hashlib, wave

        voice_dir = self.root / "声线参考"
        voice_dir.mkdir(parents=True, exist_ok=True)
        wav_path = voice_dir / "谢晋元_心声_声线参考.wav"
        with wave.open(str(wav_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(b"\x00\x00" * (48000 * 2))
        sha_v1 = hashlib.sha256(wav_path.read_bytes()).hexdigest()

        # Project-level manifest in 中间文件/索引与制作记录/声线母本批准清单.json (real batch_ops output)
        rec_dir = self.root / "中间文件" / "索引与制作记录"
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "声线母本批准清单.json").write_text(
            json.dumps(
                {
                    "schema_version": "4.2",
                    "status": "VOICE_REF_APPROVED",
                    "episode": "第01集",
                    "items": [
                        {
                            "role_id": "C01",
                            "character": "谢晋元",
                            "voice_mode": "心声",
                            "file_name": wav_path.name,
                            "path": str(wav_path),
                            "sample_rate": 48000,
                            "duration_sec": 2.0,
                            "approved_sha256": sha_v1,
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        st, _, state, _ = self._json("GET", "/api/p2/state")
        self.assertEqual(st, 200)
        voice = state["voice"]
        self.assertTrue(voice["manifest_exists"])
        self.assertTrue(voice["approved"])
        self.assertEqual(voice["manifest_episode"], "第01集")
        item = next(it for it in voice["items"] if it["name"] == wav_path.name)
        self.assertTrue(item["audit_passed"])
        self.assertTrue(item["passed"])
        self.assertEqual(item["char_id"], "C01")
        self.assertEqual(item["kind"], "心声")
        self.assertEqual(item["sha256_short"], sha_v1[:12])
        self.assertEqual(item["human_status"], "pending")

        # Human approves single voice
        st, _, rev_resp, _ = self._json(
            "POST", "/api/p2/voice/review", {"name": wav_path.name, "decision": "approved"}
        )
        self.assertEqual(st, 200)
        self.assertTrue(rev_resp["ok"])
        item2 = next(it for it in rev_resp["voice"]["items"] if it["name"] == wav_path.name)
        self.assertEqual(item2["human_status"], "approved")
        self.assertEqual(rev_resp["voice"]["human_approved_count"], 1)

        # Regenerating wav changes SHA-256 -> both audit_passed and human approval auto-invalidate!
        with wave.open(str(wav_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(b"\x01\x00" * (48000 * 2))
        st, _, state2, _ = self._json("GET", "/api/p2/state")
        self.assertEqual(st, 200)
        item3 = next(it for it in state2["voice"]["items"] if it["name"] == wav_path.name)
        self.assertFalse(item3["audit_passed"])
        self.assertEqual(item3["human_status"], "pending")

        # approve-and-audit runs real voice-audit CLI
        self.calls.clear()
        st, _, _, _ = self._json("POST", "/api/p2/voice/approve-and-audit", {})
        self.assertEqual(st, 202)
        self._wait_idle()
        self.assertIn("voice-audit", "\n".join(" ".join(x) for x in self.calls))


if __name__ == "__main__":
    unittest.main()
