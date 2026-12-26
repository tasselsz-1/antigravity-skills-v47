"""Unit and loopback HTTP contract tests for agent_board, worker_dispatch, and /board routes."""
from __future__ import annotations

import http.client
import json
import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ext_collab.tests._episode_fixture import fixture

from ext_collab import agent_board, worker_dispatch
from ext_collab.common import resolve_episode_paths, write_json_atomic
from ext_collab.ext_desk import Desk, create_desk_server

TOKEN = "board_fixture_0123456789_ABCDEFGHIJKLMNO"


class AgentBoardCoreTests(unittest.TestCase):
    def test_sanitize_redacts_secrets(self):
        raw = "Bearer sk-1234567890abcdef1234567890 AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz1234 token=secret_xyz"
        cleaned = agent_board.sanitize_text(raw)
        self.assertNotIn("sk-1234567890abcdef", cleaned)
        self.assertNotIn("AIzaSyAbCdEfGhIjKlMn", cleaned)
        self.assertNotIn("secret_xyz", cleaned)

    def test_append_fold_by_run_id_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            agent_board.append_board_event(
                worker="gpt_api",
                status="running",
                title="生成后端",
                task="编写 agent_board.py",
                model="gpt-6.3-astra",
                run_id="run_001",
                path=path,
            )
            # Inject a malformed line to verify tolerant reader
            with path.open("a", encoding="utf-8") as fp:
                fp.write("{bad json\n")
            agent_board.append_board_event(
                worker="gpt_api",
                status="done",
                title="生成后端",
                task="编写 agent_board.py",
                model="gpt-6.3-astra",
                output_preview="OK sk-secretkey1234567890abcdef",
                artifacts=["tools/ext_collab/agent_board.py"],
                duration_ms=4200,
                tokens={"prompt": 100, "completion": 200, "total": 300},
                run_id="run_001",
                path=path,
            )
            events = agent_board.read_board_events(path=path, limit=20)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["status"], "done")
            self.assertEqual(events[0]["duration_ms"], 4200)
            self.assertEqual(events[0]["tokens"]["total"], 300)
            self.assertNotIn("sk-secretkey1234567890", events[0]["output_preview"])

            cleared = agent_board.clear_board_events(path=path)
            self.assertTrue(cleared["cleared"])
            self.assertEqual(agent_board.read_board_events(path=path), [])

    def test_worker_dispatch_log_only_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            events_file = Path(tmp) / "board_events.jsonl"
            with patch.dict(os.environ, {"EXT_COLLAB_BOARD_EVENTS_FILE": str(events_file)}):
                rc = worker_dispatch.main([
                    "--log-only",
                    "--worker", "agy_master",
                    "--status", "done",
                    "--title", "验收完成",
                    "--task", "检查看板接口",
                    "--episode", "第02集",
                ])
            self.assertEqual(rc, 0)
            items = agent_board.read_board_events(path=events_file)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["worker"], "agy_master")
            self.assertEqual(items[0]["title"], "验收完成")

    def test_sse_data_decoder(self):
        lines = [
            ": keep-alive",
            "data: {\"a\": 1}",
            "",
            "data: [DONE]",
            "",
        ]
        self.assertEqual(list(worker_dispatch._sse_data(lines)), ['{"a": 1}', "[DONE]"])


class BoardHTTPTests(unittest.TestCase):
    def _request(self, port: int, method: str, path: str, headers: dict | None = None, body: bytes | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def test_board_html_and_api_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths, _, _ = fixture(root / "episode")
            paths.handoff_dir.mkdir(parents=True, exist_ok=True)
            write_json_atomic(paths.handoff_dir / "ext_state.json", {
                "w3": {
                    "expected": ["ms_01", "ms_02", "ms_03"],
                    "completed_ids": ["ms_01", "ms_02"],
                    "pending_ids": ["ms_03"],
                }
            })
            events_file = root / "board_events.jsonl"
            desk = Desk(paths, TOKEN)
            server = create_desk_server(desk, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.dict(os.environ, {"EXT_COLLAB_BOARD_EVENTS_FILE": str(events_file)}):
                    # 1. Locked /board redirects form to /board
                    st, _, raw = self._request(desk.port, "GET", "/board")
                    self.assertEqual(st, 200)
                    self.assertIn('action="/board"', raw.decode("utf-8"))

                    # 2. Unlocked /board serves CSP-compliant board_ui.html
                    st, hdrs, raw = self._request(desk.port, "GET", f"/board?token={TOKEN}")
                    self.assertEqual(st, 200)
                    html = raw.decode("utf-8")
                    self.assertIn("AGY 本地多工兵指挥看板", html)
                    self.assertNotIn("__DESK_NONCE__", html)
                    self.assertNotIn("__DESK_BOOTSTRAP__", html)
                    csp = {k.lower(): v for k, v in hdrs.items()}.get("content-security-policy", "")
                    self.assertIn("script-src 'nonce-", csp)
                    html_no_script = "\n".join(re.split(r"<script\b[^>]*>.*?</script>", html, flags=re.S | re.I))
                    self.assertEqual(re.findall(r'\sstyle\s*=\s*["\']', html_no_script, re.I), [])

                    # 3. /api/board requires X-Desk-Token
                    st, _, _ = self._request(desk.port, "GET", "/api/board")
                    self.assertEqual(st, 403)

                    # 4. /api/board returns valid contract with scenes + 6 workers + guards
                    st, _, raw = self._request(desk.port, "GET", "/api/board", headers={"X-Desk-Token": TOKEN})
                    self.assertEqual(st, 200)
                    snap = json.loads(raw.decode("utf-8"))
                    self.assertTrue(snap["ok"])
                    self.assertTrue(snap["mode"]["openagents_deprecated"])
                    self.assertEqual(snap["episode"]["scenes"], {"total": 3, "completed": 2, "current": "ms_03"})
                    self.assertEqual(len(snap["workers"]), 6)
                    self.assertGreaterEqual(snap["guards"]["primary_api"]["max_concurrency"], 1)
                    self.assertGreaterEqual(snap["guards"]["primary_api"]["hard_max_concurrency"], 1)
                    self.assertGreaterEqual(snap["guards"]["secondary_api"]["max_concurrency"], 1)

                    # 5. POST /api/board/event note & clear
                    payload = json.dumps({
                        "action": "note",
                        "worker": "agy_master",
                        "title": "测试记录",
                        "task": "令牌 sk-abcdef1234567890abcdef 不得泄漏",
                    }).encode("utf-8")
                    st, _, raw = self._request(
                        desk.port,
                        "POST",
                        "/api/board/event",
                        headers={"X-Desk-Token": TOKEN, "Content-Type": "application/json", "Content-Length": str(len(payload))},
                        body=payload,
                    )
                    self.assertEqual(st, 200)
                    res = json.loads(raw.decode("utf-8"))
                    self.assertTrue(res["ok"])
                    self.assertNotIn("sk-abcdef1234567890", res["event"]["task"])

                    clear_payload = json.dumps({"action": "clear"}).encode("utf-8")
                    st, _, raw = self._request(
                        desk.port,
                        "POST",
                        "/api/board/event",
                        headers={"X-Desk-Token": TOKEN, "Content-Type": "application/json", "Content-Length": str(len(clear_payload))},
                        body=clear_payload,
                    )
                    self.assertEqual(st, 200)
                    self.assertTrue(json.loads(raw.decode("utf-8"))["cleared"])
            finally:
                server.shutdown()
                server.server_close()


class GeminiOfficialTelemetryIsolationTests(unittest.TestCase):
    def test_snapshot_telemetry_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            events = Path(directory) / "events.jsonl"
            agent_board.append_board_event(
                worker="gemini_official",
                status="done",
                title="官方视频拆片 · w3.ms_01",
                model="gemini-4-hydrogen",
                stage="w3",
                run_id="run_hy_1",
                duration_ms=4200,
                tokens={
                    "prompt": 10000,
                    "completion": 1000,
                    "input": 10000,
                    "output": 1000,
                    "thought": 2000,
                    "billed_output": 3000,
                    "total": 13000,
                    "cached": 8000,
                    "cache_hit_ratio": 0.8,
                    "thought_ratio": round(2000 / 3000, 4),
                    "thinking_level": "high",
                    "video_processing": "static",
                    "video_fps": 2,
                    "task_id": "w3.ms_01",
                },
                path=events,
            )
            agent_board.append_board_event(
                worker="gemini_official",
                status="done",
                title="官方视频拆片 · w3.ms_02",
                model="gemini-4-neon",
                stage="w3",
                run_id="run_neon_1",
                duration_ms=6100,
                tokens={
                    "prompt": 10000,
                    "completion": 1200,
                    "input": 10000,
                    "output": 1200,
                    "thought": 300,
                    "billed_output": 1500,
                    "total": 11500,
                    "cached": 1000,
                    "cache_hit_ratio": 0.1,
                    "thought_ratio": 0.2,
                    "thinking_level": "high",
                    "video_processing": "static",
                    "video_fps": 4,
                    "task_id": "w3.ms_02",
                },
                path=events,
            )
            snapshot = agent_board.build_board_snapshot(events_path=events)

        telemetry = snapshot["gemini_official_telemetry"]
        self.assertEqual(telemetry["total_runs"], 2)
        buckets = {item["model"]: item for item in telemetry["by_model"]}
        # Per-model buckets MUST NOT mix hydrogen (80% cache, 66.7% thought) with neon (10% cache, 20% thought)
        self.assertAlmostEqual(buckets["gemini-4-hydrogen"]["cache_hit_ratio"], 0.8, places=4)
        self.assertAlmostEqual(buckets["gemini-4-neon"]["cache_hit_ratio"], 0.1, places=4)
        self.assertAlmostEqual(buckets["gemini-4-hydrogen"]["thought_ratio"], round(2000 / 3000, 4), places=4)
        self.assertAlmostEqual(buckets["gemini-4-neon"]["thought_ratio"], 0.2, places=4)

        scenes = {item["task_id"]: item for item in telemetry["recent_scenes"]}
        hy_scene = scenes["w3.ms_01"]
        self.assertAlmostEqual(hy_scene["thought_ratio"], round(2000 / 3000, 4), places=4)
        self.assertAlmostEqual(hy_scene["cache_hit_ratio"], 0.8, places=4)
        self.assertEqual(hy_scene["thinking_level"], "high")
        self.assertIn("medium", hy_scene["tune_hint"])


class BoardProgressWorkerStatusAndDropdownTests(unittest.TestCase):
    def test_live_checkpoint_progress_overrides_stale_ext_state_and_tracks_subparts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths, _, _ = fixture(root / "episode")
            paths.handoff_dir.mkdir(parents=True, exist_ok=True)
            # Stale ext_state.json stuck at 1/2 W3 scenes
            write_json_atomic(paths.handoff_dir / "ext_state.json", {
                "w3": {
                    "expected": ["ms_01", "ms_02"],
                    "completed_ids": ["ms_01"],
                    "pending_ids": ["ms_02"],
                }
            })
            # Live episode_director_bible + checkpoint already completed W3 + p1_validate + p1_audit.stage_a.p01of07
            write_json_atomic(paths.work_dir / "episode_director_bible.json", {
                "micro_scenes": [{"micro_scene_id": "ms_01"}, {"micro_scene_id": "ms_02"}]
            })
            cp_path = paths.handoff_dir / "autopilot" / "checkpoint.json"
            cp_path.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(cp_path, {
                "version": 1,
                "project": str(paths.work_dir),
                "updated_at": "2026-12-04T08:30:00+00:00",
                "steps": {
                    "w2": {"status": "COMPLETE"},
                    "w2_cuts": {"status": "COMPLETE"},
                    "w3.ms_01": {"status": "COMPLETE"},
                    "w3.ms_02": {"status": "COMPLETE"},
                    "p1_validate": {"status": "COMPLETE"},
                    "p1_audit.stage_a.p01of07": {"status": "COMPLETE"},
                },
            })
            events_file = root / "board_events.jsonl"
            desk = Desk(paths, TOKEN)
            snap = agent_board.build_board_snapshot(desk, events_path=events_file)

            self.assertEqual(snap["episode"]["scenes"], {"total": 2, "completed": 2, "current": None})
            prog = snap["episode"]["progress"]
            self.assertEqual(prog["done_stages"], 4)
            self.assertEqual(prog["total_stages"], 8)
            self.assertEqual(prog["current_stage_id"], "p1_audit")
            self.assertEqual(prog["current_stage_label"], "独立盲审")
            self.assertEqual(prog["current_step"], "p1_audit.stage_a.p02of07")
            self.assertIn("stage_a 1/7 块", prog["stage_detail"])
            self.assertGreater(prog["overall_pct"], 50.0)
            self.assertLess(prog["overall_pct"], 60.0)

    def test_worker_cards_prioritize_active_running_and_build_worker_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            events_file = Path(tmp) / "events.jsonl"
            # Run A still running on gpt_api; Run B already done on gpt_api
            agent_board.append_board_event(
                worker="gpt_api",
                status="running",
                title="后端重构进行中",
                task="修改 agent_board.py",
                stage="backend",
                run_id="run_a",
                path=events_file,
            )
            agent_board.append_board_event(
                worker="gpt_api",
                status="done",
                title="较快子任务完成",
                task="检查 lint",
                stage="lint",
                run_id="run_b",
                duration_ms=800,
                path=events_file,
            )
            agent_board.append_board_event(
                worker="gemini_relay",
                status="error",
                title="Gemini 中转审图 · p1_audit.stage_a.p02of07",
                task="附件 3 张",
                stage="p1_audit",
                output_preview="Gemini 中转 API 网络请求失败或超时",
                run_id="run_c",
                duration_ms=5000,
                path=events_file,
            )
            snap = agent_board.build_board_snapshot(events_path=events_file)
            cards = {c["id"]: c for c in snap["workers"]}
            self.assertEqual(cards["gpt_api"]["status"], "running")
            self.assertEqual(cards["gpt_api"]["running_count"], 1)
            self.assertEqual(cards["gpt_api"]["done_count"], 1)
            self.assertEqual(cards["gpt_api"]["runs_count"], 2)
            self.assertEqual(cards["gpt_api"]["last_title"], "后端重构进行中")
            self.assertEqual(cards["gpt_api"]["last_task"], "修改 agent_board.py")
            self.assertEqual(cards["gpt_api"]["last_stage"], "backend")

            self.assertEqual(cards["gemini_relay"]["status"], "error")
            self.assertEqual(cards["gemini_relay"]["error_count"], 1)
            self.assertIn("超时", cards["gemini_relay"]["last_output_preview"])

            summary = snap["worker_summary"]
            self.assertEqual(summary["total"], 6)
            self.assertEqual(summary["running"], 1)
            self.assertEqual(summary["error"], 1)
            self.assertEqual(summary["idle"], 4)
            self.assertEqual(summary["active_workers"], ["gpt_api"])

    def test_adapters_emit_running_and_terminal_board_events(self):
        from ext_collab.adapters.base import AdapterRequest
        from ext_collab.adapters.openai_api_adapter import OpenAIApiAdapter

        class FakeResp:
            def __init__(self, payload: dict):
                self._payload = payload
                self.headers = {"content-type": "application/json"}

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        class FakeClient:
            def __init__(self, payload: dict, fail: bool = False):
                self._payload = payload
                self._fail = fail

            def request(self, *args, **kwargs):
                if self._fail:
                    raise TimeoutError("simulated timeout")
                return FakeResp(self._payload)

            def close(self):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            events_file = Path(tmp) / "events.jsonl"
            with patch.dict(os.environ, {"EXT_COLLAB_BOARD_EVENTS_FILE": str(events_file)}):
                openai_ok = OpenAIApiAdapter(
                    api_key="openai_test_key",
                    stream=False,
                    gateway_retries=0,
                    client_factory=lambda timeout: FakeClient(
                        {"choices": [{"message": {"content": '{"ok": true}'}}]}
                    ),
                    emit_board_events=True,
                )
                req = AdapterRequest(
                    task_id="p1_audit.stage_a.p01of07",
                    stage="p1_audit",
                    prompt_text="audit",
                    attachments=[],
                )
                openai_ok.run(req)

                openai_fail = OpenAIApiAdapter(
                    api_key="openai_test_key",
                    stream=False,
                    gateway_retries=0,
                    client_factory=lambda timeout: FakeClient({}, fail=True),
                    emit_board_events=True,
                )
                with self.assertRaises(Exception):
                    openai_fail.run(
                        AdapterRequest(
                            task_id="p1_audit.ms_01",
                            stage="p1_audit",
                            prompt_text="audit",
                            attachments=[],
                        )
                    )

            raw_lines = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            # Each call wrote running + terminal event with the same run_id
            self.assertEqual(len(raw_lines), 4)
            self.assertEqual([r["status"] for r in raw_lines], ["running", "done", "running", "error"])
            self.assertEqual(raw_lines[0]["run_id"], raw_lines[1]["run_id"])
            self.assertEqual(raw_lines[2]["run_id"], raw_lines[3]["run_id"])

            folded = agent_board.read_board_events(path=events_file)
            self.assertEqual(len(folded), 2)
            self.assertEqual([ev["status"] for ev in folded], ["error", "done"])
            self.assertTrue(all(ev["worker"] == "gpt_api" for ev in folded))

    def test_board_ui_has_progress_worker_summary_dropdown_and_strict_csp(self):
        board_html = (Path(__file__).resolve().parents[1] / "board_ui.html").read_text(encoding="utf-8")
        self.assertIn('id="workerFilterSelect"', board_html)
        self.assertIn('id="overallProgressBar"', board_html)
        self.assertIn('id="workerStatusSummary"', board_html)
        self.assertIn('id="headerProgressPill"', board_html)
        self.assertIn('id="stopDetailDrawer"', board_html)
        self.assertIn('id="stopRetryBtn"', board_html)
        self.assertIn('id="stopEscalateForm"', board_html)
        self.assertNotIn("innerHTML", board_html)
        html_no_script = "\n".join(re.split(r"<script\b[^>]*>.*?</script>", board_html, flags=re.S | re.I))
        self.assertEqual(re.findall(r'\sstyle\s*=\s*["\']', html_no_script, re.I), [])
        self.assertEqual(re.findall(r'\son[a-z]+\s*=\s*["\']', html_no_script, re.I), [])

    def test_stop_detail_clear_stop_and_escalate_to_agy_endpoints(self):
        import urllib.request
        from ext_collab.common import resolve_episode_paths
        from ext_collab.ext_desk import Desk, create_desk_server

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            work_dir = proj / "中间文件" / "在制工作区" / "第02集"
            handoff = work_dir / "_ext_handoff"
            (handoff / "autopilot").mkdir(parents=True)
            (proj / "中间文件" / "原片分析" / "第02集").mkdir(parents=True)
            (handoff / "autopilot" / "checkpoint.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "project": str(work_dir),
                        "updated_at": "2026-12-04T08:55:17+00:00",
                        "last_stop": {
                            "stage": "p1_audit.ms_01.segment_01",
                            "task_id": "p1_audit.ms_01.segment_01",
                            "code": "GENERATION_TIMEOUT",
                            "reason": "Gemini 中转 API 网关响应超时（524）",
                        },
                        "steps": {"w2": {"status": "COMPLETE"}},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            events_file = root / "events.jsonl"
            token = "test_token_escalate_12345678901234567890"
            paths = resolve_episode_paths(episode_dir=str(work_dir))
            desk = Desk(paths, token)
            server = create_desk_server(desk, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            old_env = os.environ.get("EXT_COLLAB_BOARD_EVENTS_FILE")
            os.environ["EXT_COLLAB_BOARD_EVENTS_FILE"] = str(events_file)
            try:
                base = f"http://127.0.0.1:{server.server_port}"

                def call(method: str, path: str, payload: dict | None = None):
                    data = json.dumps(payload).encode("utf-8") if payload is not None else None
                    req = urllib.request.Request(
                        base + path,
                        data=data,
                        method=method,
                        headers={"X-Desk-Token": token, **({"Content-Type": "application/json"} if data else {})},
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))

                st, snap = call("GET", "/api/board")
                self.assertEqual(st, 200)
                ep = snap["episode"]
                self.assertIn("524", ep["last_stop"])
                detail = ep["last_stop_detail"]
                self.assertEqual(detail["code"], "GENERATION_TIMEOUT")
                self.assertIn("524", detail["reason"])
                self.assertTrue(detail["can_retry"])
                self.assertIn("立即重试", detail["actionable_hint"])

                st, esc = call(
                    "POST",
                    "/api/board/escalate",
                    {"source": "board", "message": "请帮我检查524超时并重试"},
                )
                self.assertEqual(st, 200)
                self.assertTrue(esc["ok"])
                self.assertIn("请帮我检查524超时并重试", esc["copy_prompt"])
                inbox = handoff / "autopilot" / "agy_inbox.jsonl"
                self.assertTrue(inbox.is_file())
                self.assertIn("GENERATION_TIMEOUT", inbox.read_text(encoding="utf-8"))
                board_ev = agent_board.read_board_events(path=events_file)
                self.assertEqual(board_ev[0]["worker"], "agy_master")
                self.assertEqual(board_ev[0]["status"], "waiting")

                st, clr = call("POST", "/api/clear-stop", {})
                self.assertEqual(st, 200)
                self.assertTrue(clr["cleared"])
                _, snap2 = call("GET", "/api/board")
                self.assertIsNone(snap2["episode"]["last_stop"])
                # Gate steps are never modified by clearing stop banner.
                cp_after = json.loads((handoff / "autopilot" / "checkpoint.json").read_text(encoding="utf-8"))
                self.assertEqual(cp_after["steps"]["w2"]["status"], "COMPLETE")
            finally:
                server.shutdown()
                server.server_close()
                if old_env is None:
                    os.environ.pop("EXT_COLLAB_BOARD_EVENTS_FILE", None)
                else:
                    os.environ["EXT_COLLAB_BOARD_EVENTS_FILE"] = old_env


if __name__ == "__main__":
    unittest.main()
