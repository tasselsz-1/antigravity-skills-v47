"""Comprehensive unit & ASGI integration tests for tools/supervisor_mcp."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image
from starlette.testclient import TestClient

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TOOLS_DIR = _REPO_ROOT / "tools"
for _p in (str(_REPO_ROOT), str(_TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from supervisor_mcp.config import SupervisorConfig, ensure_safe_path, redact_secrets  # noqa: E402
from supervisor_mcp.gpt_runner import GptCallError, run_gpt_request, run_gpt_vision_batch  # noqa: E402
from supervisor_mcp.inspectors import inspect_job_health  # noqa: E402
from supervisor_mcp.review_gate import confirm_vision_probe, create_vision_probe, submit_review_decision  # noqa: E402
from supervisor_mcp.server import build_app  # noqa: E402
from supervisor_mcp.steps import LOCAL_STEP_REGISTRY, validate_command_args  # noqa: E402
from supervisor_mcp.storage import SupervisorStore  # noqa: E402
from supervisor_mcp import client as sup_client  # noqa: E402


class _FakeStreamResponse:
    def __init__(self, status_code: int, lines: list[str], headers: dict[str, str] | None = None, body: bytes = b"") -> None:
        self.status_code = status_code
        self._lines = lines
        self.headers = headers or {"content-type": "text/event-stream"}
        self._body = body

    def __enter__(self) -> "_FakeStreamResponse":
        return self

    def __exit__(self, *_args) -> bool:
        return False

    def iter_lines(self):
        return iter(self._lines)

    def read(self) -> bytes:
        return self._body


class _FakeHttpxClient:
    def __init__(self, handler) -> None:
        self._handler = handler

    def __enter__(self) -> "_FakeHttpxClient":
        return self

    def __exit__(self, *_args) -> bool:
        return False

    def stream(self, method: str, url: str, *, headers=None, json=None):
        return self._handler(method, url, headers or {}, json or {})


def _mcp_rpc(client: TestClient, token: str, method: str, params: dict | None = None, req_id: int = 1) -> dict:
    resp = client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
    )
    assert resp.status_code == 200, f"MCP HTTP {resp.status_code}: {resp.text}"
    return resp.json()


class SupervisorMCPTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name).resolve()
        self.db_path = self.tmp_root / "supervisor.db"
        self.work_dir = self.tmp_root / "work_case"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.cfg = SupervisorConfig(
            public_base_url="https://test-supervisor.ngrok-free.dev",
            admin_password="test_admin_password_99",
            agy_ingest_key="test_ingest_key_88",
            static_client_id="",
            static_client_secret="",
            db_path=self.db_path,
            listen_host="127.0.0.1",
            listen_port=8000,
            workspace_root=_REPO_ROOT,
            allowed_roots=(_REPO_ROOT, self.tmp_root),
            oauth_access_token_ttl=3600 * 24 * 30,
            max_auto_retries=2,
            max_image_long_edge=1200,
            max_image_bytes=600_000,
            default_review_mode="web_vision_first",
            api_step_registry={"demo_echo": {"method": "POST", "url": "https://httpbin.org/post", "timeout": 10.0, "auth_env": ""}},
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _obtain_oauth_token(self, client: TestClient) -> tuple[str, str]:
        reg = client.post(
            "/oauth/register",
            json={"redirect_uris": ["https://gemini.google.com/oauth/callback"]},
        )
        self.assertEqual(reg.status_code, 201)
        cid = reg.json()["client_id"]

        verifier = "verifier_abcdefghijklmnopqrstuvwxyz_1234567890"
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")

        auth = client.post(
            "/oauth/authorize",
            data={
                "password": self.cfg.admin_password,
                "client_id": cid,
                "redirect_uri": "https://gemini.google.com/oauth/callback",
                "state": "xyz",
                "code_challenge": challenge,
            },
            follow_redirects=False,
        )
        self.assertEqual(auth.status_code, 302)
        loc = auth.headers["location"]
        code = loc.split("code=")[1].split("&")[0]

        tok = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": "https://gemini.google.com/oauth/callback",
            },
        )
        self.assertEqual(tok.status_code, 200)
        body = tok.json()
        self.assertEqual(body["expires_in"], 3600 * 24 * 30)
        return body["access_token"], body["refresh_token"]

    def test_01_legacy_db_migration_preserves_oauth_tokens(self) -> None:
        # Simulate legacy v1 supervisor.db schema before migration
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE oauth_clients (client_id TEXT PRIMARY KEY, client_secret TEXT, redirect_uris TEXT NOT NULL, created_at REAL NOT NULL);
                CREATE TABLE oauth_codes (code TEXT PRIMARY KEY, client_id TEXT NOT NULL, redirect_uri TEXT NOT NULL, code_challenge TEXT NOT NULL, expires_at REAL NOT NULL);
                CREATE TABLE oauth_tokens (access_token TEXT PRIMARY KEY, refresh_token TEXT UNIQUE, client_id TEXT NOT NULL, expires_at REAL NOT NULL);
                CREATE TABLE jobs (job_id TEXT PRIMARY KEY, title TEXT NOT NULL, stage TEXT NOT NULL DEFAULT 'PENDING', needs_human_qc INTEGER NOT NULL DEFAULT 0, payload_json TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE step_runs (run_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, step_name TEXT NOT NULL, status TEXT NOT NULL, request_json TEXT NOT NULL, response_json TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL);
                """
            )
            conn.execute(
                "INSERT INTO oauth_tokens VALUES ('legacy_tok', 'legacy_rt', 'cli_old', ?)",
                (time.time() + 99999,),
            )
            conn.execute(
                "INSERT INTO jobs VALUES ('old_job', 'Old Job', 'PENDING', 0, '{\"a\":1}', '', 1.0, 1.0)"
            )
            conn.commit()
        finally:
            conn.close()

        store = SupervisorStore(self.db_path)
        store.init_db()

        with store.connect() as conn:
            tok = conn.execute("SELECT access_token FROM oauth_tokens WHERE access_token = 'legacy_tok'").fetchone()
            self.assertIsNotNone(tok)
        old_job = store.get_job("old_job")
        self.assertIsNotNone(old_job)
        self.assertEqual(old_job["job_type"], "generic")
        self.assertEqual(old_job["review_mode"], "web_vision_first")

    def test_02_oauth_mcp_vision_probe_and_image_content(self) -> None:
        app = build_app(self.cfg)
        # Prepare a sample review image
        sample_img = self.work_dir / "board_01.png"
        Image.new("RGB", (1800, 900), (120, 40, 200)).save(sample_img, format="PNG")

        with TestClient(app) as client:
            # 1. Health & unauthorized /mcp
            h = client.get("/health")
            self.assertEqual(h.status_code, 200)
            self.assertEqual(h.json()["status"], "ok")
            unauth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            self.assertEqual(unauth.status_code, 401)

            # 2. OAuth flow + refresh
            token, rt = self._obtain_oauth_token(client)
            ref = client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": rt})
            self.assertEqual(ref.status_code, 200)
            token = ref.json()["access_token"]

            # 3. tools/list contains legacy + new tools
            tools_res = _mcp_rpc(client, token, "tools/list", req_id=1)
            tool_names = {t["name"] for t in tools_res["result"]["tools"]}
            for expected in (
                "create_job",
                "list_workspace_files",
                "get_api_channel_status",
                "submit_gpt_task",
                "submit_gpt_vision_batch",
                "get_pending_jobs",
                "get_job_detail",
                "submit_api_step",
                "get_step_status",
                "update_job_stage",
                "inspect_job_health",
                "submit_local_step",
                "vision_probe",
                "confirm_vision_probe",
                "fetch_review_images",
                "submit_review_decision",
            ):
                self.assertIn(expected, tool_names)

            # 4. vision_probe returns true MCP ImageContent (type=image + valid PNG base64)
            probe_res = _mcp_rpc(client, token, "tools/call", {"name": "vision_probe", "arguments": {}}, req_id=2)
            blocks = probe_res["result"]["content"]
            img_blocks = [b for b in blocks if b.get("type") == "image"]
            self.assertEqual(len(img_blocks), 1, f"Expected 1 MCP image block, got: {blocks}")
            self.assertEqual(img_blocks[0]["mimeType"], "image/png")
            raw_png = base64.b64decode(img_blocks[0]["data"])
            with Image.open(io.BytesIO(raw_png)) as im:
                self.assertEqual(im.size, (560, 240))

            # 5. Confirm probe matches expected code in DB
            store = SupervisorStore(self.db_path)
            expected_code = store.get_meta("vision_probe_pending")["expected_code"]
            conf_res = _mcp_rpc(
                client,
                token,
                "tools/call",
                {"name": "confirm_vision_probe", "arguments": {"observed_code": expected_code, "observed_shapes": "blue circle and orange square"}},
                req_id=3,
            )
            conf_text = conf_res["result"]["content"][0]["text"]
            self.assertIn('"supported"', conf_text)

            # 6. Create job via AGY HTTP API & fetch_review_images returns resized ImageContent
            create = client.post(
                "/api/jobs",
                headers={"X-AGY-Key": self.cfg.agy_ingest_key},
                json={
                    "job_id": "hist_ep01_test",
                    "title": "EP01 9:16 首尾帧审图",
                    "job_type": "historical_9x16",
                    "work_dir": str(self.work_dir),
                    "require_review_gate": True,
                },
            )
            self.assertEqual(create.status_code, 201)

            img_res = _mcp_rpc(
                client,
                token,
                "tools/call",
                {"name": "fetch_review_images", "arguments": {"job_id": "hist_ep01_test", "image_paths": [str(sample_img)]}},
                req_id=4,
            )
            img_blocks2 = [b for b in img_res["result"]["content"] if b.get("type") == "image"]
            self.assertEqual(len(img_blocks2), 1)
            raw_sent = base64.b64decode(img_blocks2[0]["data"])
            with Image.open(io.BytesIO(raw_sent)) as im2:
                self.assertLessEqual(max(im2.size), self.cfg.max_image_long_edge)

            # 7. If probe marked unsupported, fetch_review_images switches to API_VISION_FALLBACK
            _mcp_rpc(
                client,
                token,
                "tools/call",
                {"name": "confirm_vision_probe", "arguments": {"can_see_image": False}},
                req_id=5,
            )
            fb_res = _mcp_rpc(
                client,
                token,
                "tools/call",
                {"name": "fetch_review_images", "arguments": {"job_id": "hist_ep01_test", "image_paths": [str(sample_img)]}},
                req_id=6,
            )
            self.assertIn("API_VISION_FALLBACK", fb_res["result"]["content"][0]["text"])

    def test_03_hard_review_gate_blocks_lenient_passes(self) -> None:
        store = SupervisorStore(self.db_path)
        store.init_db()
        store.upsert_job(
            job_id="gate_job_1",
            title="历史片首尾帧门禁测试",
            payload={},
            job_type="historical_9x16",
            work_dir=str(self.work_dir),
            require_review_gate=True,
        )

        # Direct update to DONE without passing review must be blocked
        blocked = store.update_job_stage(job_id="gate_job_1", next_stage="DONE", summary="想直接放行")
        self.assertIn("REVIEW_GATE_REQUIRED", blocked["error"])

        # Lenient verdict with score <= 3 must be overridden by enforce_qc_gate
        soft_pass = submit_review_decision(
            store,
            self.cfg,
            job_id="gate_job_1",
            review_type="historical_keyframe",
            shot_id="shot_87",
            verdict={
                "shot_id": "shot_87",
                "overall_pass": True,
                "verdict": "PASS",
                "scores": {"identity": 3, "lighting": 4, "framing": 5},
                "defects": [{"severity": "P0_BLOCK", "target_frame": "first_frame", "desc": "人物贴纸平光"}],
            },
        )
        self.assertFalse(soft_pass["passed"])
        self.assertTrue(soft_pass["gate_overridden"])
        self.assertEqual(store.get_job("gate_job_1")["stage"], "NEEDS_FIX")
        self.assertTrue(Path(soft_pass["artifact_path"]).is_file())

        # Strict passing verdict passes gate and promotes job to DONE
        strict_pass = submit_review_decision(
            store,
            self.cfg,
            job_id="gate_job_1",
            review_type="historical_keyframe",
            shot_id="shot_87",
            verdict={
                "shot_id": "shot_87",
                "overall_pass": True,
                "verdict": "PASS",
                "scores": {"identity": 5, "lighting": 4, "framing": 5},
                "defects": [],
                "summary": "历史人物骨相与暗场顶光完全一致，首尾衔接自然无穿帮。",
            },
        )
        self.assertTrue(strict_pass["passed"])
        self.assertFalse(strict_pass["gate_overridden"])
        self.assertEqual(store.get_job("gate_job_1")["stage"], "DONE")

    def test_04_p1_audit_and_codex_delivery_anti_rubberstamp(self) -> None:
        store = SupervisorStore(self.db_path)
        store.init_db()
        store.upsert_job(job_id="p1_job", title="P1盲审", payload={}, job_type="ext_collab", episode_dir=str(self.work_dir), require_review_gate=True)

        # Repetitive boilerplate notes must fail
        rep = submit_review_decision(
            store,
            self.cfg,
            job_id="p1_job",
            review_type="p1_audit",
            verdict={
                "overall_pass": True,
                "units": {
                    f"u{i}": {"status": "PASS", "notes": "画面完全正常没有任何问题通过审核"}
                    for i in range(5)
                },
            },
        )
        self.assertFalse(rep["passed"])
        self.assertTrue(any("撞词" in e for e in rep["gate_errors"]))

        # Codex delivery with blocking issue must be overridden to fail
        store.upsert_job(job_id="cdx_job", title="Codex验收", payload={}, job_type="codex_sol", work_dir=str(self.work_dir), require_review_gate=True)
        cdx_fail = submit_review_decision(
            store,
            self.cfg,
            job_id="cdx_job",
            review_type="codex_delivery",
            verdict={
                "overall_pass": True,
                "summary": "代码已修改完毕，但单元测试有一项未通过需要修一下。",
                "checks": [{"name": "unittest", "required": True, "passed": False}],
                "blocking_issues": ["test_auth 失败"],
            },
        )
        self.assertFalse(cdx_fail["passed"])
        self.assertTrue(cdx_fail["gate_overridden"])

    def test_05_inspectors_across_three_domains(self) -> None:
        # 1. historical_9x16
        hist_dir = self.tmp_root / "hist_run_dir"
        (hist_dir / "l3_production").mkdir(parents=True)
        (hist_dir / "qc_frames").mkdir(parents=True)
        (hist_dir / "shots_manifest.json").write_text(json.dumps({"shots": [{"shot_id": "s1"}, {"shot_id": "s2"}]}), encoding="utf-8")
        (hist_dir / "l3_production" / "production_sheet.csv").write_text("shot_id\ns1\n", encoding="utf-8")
        (hist_dir / "qc_frames" / "s1_kf_qc.json").write_text(json.dumps({"shot_id": "s1", "overall_pass": False}), encoding="utf-8")
        h_res = inspect_job_health({"job_id": "h1", "job_type": "historical_9x16", "work_dir": str(hist_dir), "stage": "IN_PROGRESS", "payload": {}}, self.cfg)
        self.assertEqual(h_res["inspection"]["health"], "GATE_FAILED")
        self.assertEqual(h_res["inspection"]["keyframe_qc"]["failed"], 1)

        # 2. libtv credits hard stop
        libtv_dir = self.tmp_root / "libtv_dir"
        libtv_dir.mkdir()
        (libtv_dir / ".libtv_runner_ledger.jsonl").write_text(
            json.dumps({"segment_id": "seg01", "status": "completed"}) + "\n"
            + json.dumps({"segment_id": "seg02", "status": "failed", "error_code": "1200000136", "cli_code": 2}) + "\n",
            encoding="utf-8",
        )
        l_res = inspect_job_health({"job_id": "l1", "job_type": "libtv", "work_dir": str(libtv_dir), "stage": "IN_PROGRESS", "payload": {}}, self.cfg)
        self.assertEqual(l_res["inspection"]["health"], "ERROR")
        self.assertTrue(l_res["inspection"]["credits_blocked"])

        # 3. codex_sol finished receipt
        cdx_dir = self.tmp_root / "sol_run_demo"
        cdx_dir.mkdir()
        (cdx_dir / "receipt.json").write_text(json.dumps({"job_id": "sol_run_demo", "status": "completed", "ok": True, "exit_code": 0}), encoding="utf-8")
        (cdx_dir / "last_message.txt").write_text("全部单测通过。", encoding="utf-8")
        c_res = inspect_job_health({"job_id": "c1", "job_type": "codex_sol", "work_dir": str(cdx_dir), "stage": "IN_PROGRESS", "payload": {}}, self.cfg)
        self.assertEqual(c_res["inspection"]["health"], "READY_FOR_REVIEW")
        self.assertTrue(c_res["inspection"]["ok"])

    def test_06_security_guardrails_and_local_step_execution(self) -> None:
        # Path traversal & readonly pilot_test write protection
        with self.assertRaises(ValueError):
            ensure_safe_path(r"C:\Windows\System32\cmd.exe", self.cfg)
        with self.assertRaises(ValueError):
            ensure_safe_path(_REPO_ROOT / "pilot_test" / "evil.json", self.cfg, for_write=True)
        with self.assertRaises(ValueError):
            validate_command_args(["python", "script.py", "--force-local"])

        # Secret redaction
        self.assertNotIn("sk-abcdef1234567890", redact_secrets("key=sk-abcdef1234567890 Bearer tok_1234567890"))

        # Async local step execution via MCP (git_diff_stat)
        app = build_app(self.cfg)
        with TestClient(app) as client:
            token, _ = self._obtain_oauth_token(client)
            client.post(
                "/api/jobs",
                headers={"X-AGY-Key": self.cfg.agy_ingest_key},
                json={"job_id": "local_step_job", "title": "本地步骤验证", "job_type": "codex_sol"},
            )
            sub = _mcp_rpc(
                client,
                token,
                "tools/call",
                {"name": "submit_local_step", "arguments": {"job_id": "local_step_job", "step_name": "git_diff_stat"}},
                req_id=10,
            )
            sub_data = json.loads(sub["result"]["content"][0]["text"])
            self.assertIn("run_id", sub_data)
            run_id = sub_data["run_id"]

            # Poll briefly until background subprocess completes
            final_status = None
            for _ in range(30):
                st = _mcp_rpc(
                    client,
                    token,
                    "tools/call",
                    {"name": "get_step_status", "arguments": {"run_id": run_id}},
                    req_id=11,
                )
                st_data = json.loads(st["result"]["content"][0]["text"])
                if st_data.get("status") in {"SUCCEEDED", "FAILED"}:
                    final_status = st_data
                    break
                time.sleep(0.1)
            self.assertIsNotNone(final_status)
            self.assertEqual(final_status["status"], "SUCCEEDED")

    def test_07_client_payload_file_loader_and_vision_probe_helper(self) -> None:
        pf = self.tmp_root / "task.json"
        pf.write_text(json.dumps({"episode": "ep01", "step": "hist_qc_batch"}), encoding="utf-8")
        loaded = sup_client._load_payload(None, str(pf))
        self.assertEqual(loaded["episode"], "ep01")

        store = SupervisorStore(self.db_path)
        store.init_db()
        blocks = create_vision_probe(store)
        self.assertEqual(len(blocks), 2)
        wrong = confirm_vision_probe(store, observed_code="0000")
        self.assertEqual(wrong["web_vision_capability"], "unsupported")

    def test_08_web_direct_dispatch_file_browser_and_no_gflow(self) -> None:
        # Confirm gflow steps are completely removed from Supervisor MCP
        for removed in ("flow_image_status", "flow_image_qc_prep", "flow_video_status"):
            self.assertNotIn(removed, LOCAL_STEP_REGISTRY)

        sample_img = self.work_dir / "shot_01_first.png"
        Image.new("RGB", (320, 180), (40, 120, 200)).save(sample_img, format="PNG")
        sample_txt = self.work_dir / "notes.md"
        sample_txt.write_text("# 审图备忘\n测试文本", encoding="utf-8")

        app = build_app(self.cfg)
        with TestClient(app) as client:
            token, _ = self._obtain_oauth_token(client)

            # 1. Capabilities confirm direct web dispatch & local-only gflow
            cap = _mcp_rpc(client, token, "tools/call", {"name": "get_supervisor_capabilities", "arguments": {}}, req_id=20)
            cap_data = json.loads(cap["result"]["content"][0]["text"])
            self.assertTrue(cap_data["direct_web_dispatch"])
            self.assertTrue(cap_data["gflow_managed_locally"])
            self.assertEqual(cap_data["gpt_channels"]["primary"]["backend"], "openai_api")
            self.assertEqual(cap_data["gpt_channels"]["backup"]["backend"], "secondary_api")

            # 2. Directory browser (images_only=True)
            ls_res = _mcp_rpc(
                client,
                token,
                "tools/call",
                {"name": "list_workspace_files", "arguments": {"directory": str(self.work_dir), "images_only": True}},
                req_id=21,
            )
            ls_data = json.loads(ls_res["result"]["content"][0]["text"])
            self.assertEqual(len(ls_data["files"]), 1)
            self.assertEqual(ls_data["files"][0]["name"], "shot_01_first.png")

            # 3. API channel status (zero-network, zero key exposure)
            st_res = _mcp_rpc(client, token, "tools/call", {"name": "get_api_channel_status", "arguments": {}}, req_id=22)
            st_text = st_res["result"]["content"][0]["text"]
            st_data = json.loads(st_text)
            self.assertIn("primary_openai", st_data)
            self.assertIn("backup_secondary_api", st_data)
            self.assertTrue(st_data["deprecated_gemini_relay_disabled"])

            # 4. Direct create_job from Gemini Web (auto job_id)
            cj = _mcp_rpc(
                client,
                token,
                "tools/call",
                {
                    "name": "create_job",
                    "arguments": {
                        "title": "网页端直接发包审图",
                        "job_type": "vision_audit",
                        "work_dir": str(self.work_dir),
                        "require_review_gate": True,
                    },
                },
                req_id=23,
            )
            cj_data = json.loads(cj["result"]["content"][0]["text"])
            self.assertTrue(cj_data["job_id"].startswith("web_vision_audit_"))
            self.assertTrue(cj_data["require_review_gate"])

            # 5. submit_local_step with empty job_id auto-creates a tracking job
            auto_step = _mcp_rpc(
                client,
                token,
                "tools/call",
                {"name": "submit_local_step", "arguments": {"step_name": "git_diff_stat"}},
                req_id=24,
            )
            auto_data = json.loads(auto_step["result"]["content"][0]["text"])
            self.assertTrue(auto_data["job_id"].startswith("web_git_diff_stat_"))
            self.assertIn("run_id", auto_data)
            for _ in range(30):
                poll = _mcp_rpc(
                    client,
                    token,
                    "tools/call",
                    {"name": "get_step_status", "arguments": {"run_id": auto_data["run_id"]}},
                    req_id=25,
                )
                pdata = json.loads(poll["result"]["content"][0]["text"])
                if pdata.get("status") in {"SUCCEEDED", "FAILED"}:
                    self.assertEqual(pdata["status"], "SUCCEEDED")
                    break
                time.sleep(0.1)

    def test_09_gpt_runner_primary_vision_and_output_file(self) -> None:
        img_path = self.work_dir / "kf_check.png"
        Image.new("RGB", (640, 360), (20, 80, 140)).save(img_path, format="PNG")
        out_json = self.work_dir / "gpt_audit_out.json"

        captured: dict = {}

        def _fake_openai(_method: str, url: str, _headers: dict, payload: dict):
            captured["url"] = url
            captured["payload"] = payload
            sse_lines = [
                'data: {"choices":[{"index":0,"delta":{"content":"```json\\n{\\"overall_pass\\": true, \\"reason\\": \\"清晰无水印无穿帮\\"}\\n```"}}]}',
                'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":120,"completion_tokens":30,"total_tokens":150}}',
                "data: [DONE]",
            ]
            return _FakeStreamResponse(200, sse_lines)

        res = run_gpt_request(
            self.cfg,
            prompt="严格审查这张图是否有水印或穿帮，输出 JSON。",
            system_prompt="你是视频复刻视觉终审官。",
            image_paths=[str(img_path)],
            expect_json=True,
            out_path=str(out_json),
            backend="auto",
            openai_client_factory=lambda timeout=60: _FakeHttpxClient(_fake_openai),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["backend_used"], "openai_api")
        self.assertFalse(res["fallback_used"])
        self.assertEqual(res["image_count"], 1)
        self.assertTrue(res["parsed_json"]["overall_pass"])
        self.assertEqual(res["usage"]["total_tokens"], 150)
        self.assertTrue(out_json.is_file())
        self.assertTrue(json.loads(out_json.read_text(encoding="utf-8"))["overall_pass"])
        self.assertTrue(captured["url"].endswith("/chat/completions"))
        user_msg = captured["payload"]["messages"][-1]["content"]
        self.assertEqual(user_msg[1]["type"], "image_url")
        self.assertTrue(user_msg[1]["image_url"]["url"].startswith("data:image/png;base64,"))

        # Must refuse writing output into readonly pilot_test
        with self.assertRaises(ValueError):
            run_gpt_request(
                self.cfg,
                prompt="test",
                out_path=str(_REPO_ROOT / "pilot_test" / "forbidden.json"),
                openai_client_factory=lambda timeout=60: _FakeHttpxClient(_fake_openai),
            )

    def test_10_gpt_runner_secondary_api_backup_and_peak_hour_block(self) -> None:
        img_path = self.work_dir / "kf_fallback.png"
        Image.new("RGB", (640, 360), (200, 90, 30)).save(img_path, format="PNG")

        def _failing_openai(_method: str, _url: str, _headers: dict, _payload: dict):
            return _FakeStreamResponse(503, [], headers={"content-type": "application/json"}, body=b"upstream busy")

        # Case A: Non-peak healthy SecondaryAPI fallback succeeds via /responses SSE
        captured_secondary_api: dict = {}

        def _ok_secondary_api(_method: str, url: str, _headers: dict, payload: dict):
            captured_secondary_api["url"] = url
            captured_secondary_api["payload"] = payload
            sse_lines = [
                'data: {"type":"response.output_text.delta","delta":"{\\"overall_pass\\": false, \\"defect\\": \\"画面右上角水印\\"}"}',
                'data: {"type":"response.completed","response":{"usage":{"input_tokens":80,"output_tokens":20,"total_tokens":100}}}',
                "data: [DONE]",
            ]
            return _FakeStreamResponse(200, sse_lines)

        class _HealthyOmniGuard:
            def __init__(self) -> None:
                self.recorded = []

            def select_route(self, **_kw):
                return SimpleNamespace(use_secondary_api=True, reason="secondary_api_healthy")

            def record_live_latency(self, ttfb_ms: float, status_code: int | None, **_kw):
                self.recorded.append((ttfb_ms, status_code))

        healthy_guard = _HealthyOmniGuard()
        fb_res = run_gpt_request(
            self.cfg,
            prompt="审核首尾帧并输出 JSON",
            image_paths=[str(img_path)],
            expect_json=True,
            backend="auto",
            openai_client_factory=lambda timeout=60: _FakeHttpxClient(_failing_openai),
            secondary_api_client_factory=lambda timeout=60: _FakeHttpxClient(_ok_secondary_api),
            secondary_api_guard=healthy_guard,
        )
        self.assertTrue(fb_res["ok"])
        self.assertEqual(fb_res["backend_used"], "secondary_api")
        self.assertTrue(fb_res["fallback_used"])
        self.assertEqual(fb_res["model"], "gpt-6.1-sol")
        self.assertFalse(fb_res["parsed_json"]["overall_pass"])
        self.assertTrue(captured_secondary_api["url"].endswith("/responses"))
        self.assertEqual(captured_secondary_api["payload"]["input"][-1]["content"][1]["type"], "input_image")
        self.assertEqual(len(healthy_guard.recorded), 1)

        # Case B: Beijing peak hours (configurable_peak_window) MUST block SecondaryAPI with ZERO network call
        secondary_api_called = False

        def _must_not_call_secondary_api(**_kw):
            nonlocal secondary_api_called
            secondary_api_called = True
            raise AssertionError("Peak hours must never open SecondaryAPI HTTP client")

        class _PeakBlockedOmniGuard:
            def select_route(self, **_kw):
                return SimpleNamespace(use_secondary_api=False, reason="peak_hours_blocked (configurable_peak_window Asia/Shanghai)")

        with self.assertRaises(GptCallError) as ctx:
            run_gpt_request(
                self.cfg,
                prompt="审核首尾帧",
                backend="auto",
                openai_client_factory=lambda timeout=60: _FakeHttpxClient(_failing_openai),
                secondary_api_client_factory=_must_not_call_secondary_api,
                secondary_api_guard=_PeakBlockedOmniGuard(),
            )
        self.assertFalse(secondary_api_called)
        self.assertIn("peak_hours_blocked", str(ctx.exception))

    def test_11_gpt_vision_batch_resume_and_mcp_submit_gpt_task(self) -> None:
        img1 = self.work_dir / "s01.png"
        img2 = self.work_dir / "s02.png"
        Image.new("RGB", (200, 200), (10, 100, 200)).save(img1, format="PNG")
        Image.new("RGB", (200, 200), (200, 100, 10)).save(img2, format="PNG")
        jsonl_path = self.work_dir / "batch_qc.jsonl"

        # Seed s01 as already succeeded to verify JSONL resume-skip
        jsonl_path.write_text(
            json.dumps({"item_id": "s01", "ok": True, "backend_used": "openai_api", "parsed_json": {"pass": True}}) + "\n",
            encoding="utf-8",
        )
        call_count = 0

        def _fake_batch_openai(_method: str, _url: str, _headers: dict, _payload: dict):
            nonlocal call_count
            call_count += 1
            return _FakeStreamResponse(
                200,
                [
                    'data: {"choices":[{"index":0,"delta":{"content":"{\\"pass\\": true, \\"shot\\": \\"s02\\"}"}}]}',
                    'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}',
                    "data: [DONE]",
                ],
            )

        batch_res = run_gpt_vision_batch(
            self.cfg,
            items=[
                {"item_id": "s01", "image_paths": [str(img1)], "prompt": "审核 s01"},
                {"item_id": "s02", "image_paths": [str(img2)], "prompt": "审核 s02"},
            ],
            out_jsonl=str(jsonl_path),
            max_concurrency=2,
            openai_client_factory=lambda timeout=60: _FakeHttpxClient(_fake_batch_openai),
        )
        self.assertTrue(batch_res["ok"])
        self.assertEqual(batch_res["resumed_skipped"], 1)
        self.assertEqual(call_count, 1)
        self.assertEqual(batch_res["succeeded"], 2)

        # End-to-end MCP tools/call for submit_gpt_task with inline completion
        fake_result = {
            "ok": True,
            "backend_used": "openai_api",
            "fallback_used": False,
            "model": "gpt-6.3-astra",
            "duration_ms": 120,
            "image_count": 1,
            "text": '{"overall_pass": true}',
            "parsed_json": {"overall_pass": True},
        }
        app = build_app(self.cfg)
        with mock.patch("supervisor_mcp.steps.run_gpt_request", return_value=fake_result):
            with TestClient(app) as client:
                token, _ = self._obtain_oauth_token(client)
                resp = _mcp_rpc(
                    client,
                    token,
                    "tools/call",
                    {
                        "name": "submit_gpt_task",
                        "arguments": {
                            "prompt": "审查 s01 首帧",
                            "image_paths": [str(img1)],
                            "expect_json": True,
                            "wait_sec": 5.0,
                        },
                    },
                    req_id=30,
                )
                data = json.loads(resp["result"]["content"][0]["text"])
                self.assertTrue(data["completed_inline"])
                self.assertEqual(data["status"], "SUCCEEDED")
                self.assertTrue(data["job_id"].startswith("web_vision_"))
                self.assertEqual(data["result"]["backend_used"], "openai_api")

    def test_12_hist_qc_builders_match_ab_split_cli(self) -> None:
        from supervisor_mcp.steps import LOCAL_STEP_REGISTRY

        batch_json = self.work_dir / "batch_qc.json"
        batch_json.write_text('{"items": []}', encoding="utf-8")
        out_dir = self.work_dir / "qc_out"
        argv, _cwd = LOCAL_STEP_REGISTRY["hist_qc_batch"]["builder"](
            {
                "batch_json": str(batch_json),
                "out_dir": str(out_dir),
                "profile": "historical_9x16",
                "l4_0_only": True,
                "qc_workers": 2,
                "episode": "第02集",
            },
            self.cfg,
        )
        self.assertIn("hist-qc-batch", argv)
        self.assertIn("--batch-json", argv)
        self.assertIn("--out-dir", argv)
        self.assertIn("--l4-0-only", argv)
        self.assertNotIn("--work-dir", argv)

    def test_13_stateless_get_mcp_returns_405_immediately(self) -> None:
        app = build_app(self.cfg)
        with TestClient(app) as client:
            token, _ = self._obtain_oauth_token(client)
            resp = client.get(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "text/event-stream",
                },
            )
            self.assertEqual(resp.status_code, 405)
            self.assertIn("POST", resp.headers.get("allow", ""))

    def test_14_gpt63_astra_default_and_max_effort_responses_sse_retry(self) -> None:
        from supervisor_mcp.gpt_runner import (
            DEFAULT_OPENAI_MODEL,
            run_gpt_request,
            run_gpt_vision_batch,
        )

        self.assertEqual(DEFAULT_OPENAI_MODEL, "gpt-6.3-astra")
        self.assertEqual(self.cfg.default_gpt_model, "gpt-6.3-astra")

        seen_calls: list[dict[str, Any]] = []

        def _fake_max_openai(method: str, url: str, headers: dict, json_body: dict) -> _FakeStreamResponse:
            seen_calls.append({"url": url, "body": json_body})
            if len(seen_calls) == 1:
                # First attempt hits upstream gateway_queue_full on /responses SSE
                return _FakeStreamResponse(
                    200,
                    lines=[
                        'data: {"type":"response.failed","response":{"error":{"code":"gateway_queue_full","message":"overloaded"}}}',
                        "",
                    ],
                    headers={"content-type": "text/event-stream"},
                )
            return _FakeStreamResponse(
                200,
                lines=[
                    'data: {"type":"response.output_text.delta","delta":"{\\"verdict\\": \\"PASS\\"}"}',
                    "",
                    'data: {"type":"response.completed","response":{"usage":{"input_tokens":120,"output_tokens":340,"total_tokens":460}}}',
                    "",
                ],
                headers={"content-type": "text/event-stream"},
            )

        res = run_gpt_request(
            self.cfg,
            prompt="核查跨板连贯性",
            model="gpt-6.3-astra-max",
            backend="openai_api",
            expect_json=True,
            openai_client_factory=lambda timeout=480: _FakeHttpxClient(_fake_max_openai),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["model"], "gpt-6.3-astra")
        self.assertEqual(res["reasoning_effort"], "max")
        self.assertEqual(res["parsed_json"], {"verdict": "PASS"})
        self.assertEqual(len(seen_calls), 2)
        self.assertTrue(seen_calls[0]["url"].endswith("/responses"))
        self.assertEqual(seen_calls[0]["body"]["reasoning"], {"effort": "max"})
        self.assertTrue(seen_calls[0]["body"]["stream"])
        self.assertEqual(res["usage"]["total_tokens"], 460)

        # Batch mode caps max effort concurrency at <= 3 (ADR-0010)
        batch_res = run_gpt_vision_batch(
            self.cfg,
            items=[{"item_id": "p1", "prompt": "检查1"}],
            model="gpt-6.3-astra",
            reasoning_effort="max",
            backend="openai_api",
            max_concurrency=5,
            expect_json=True,
            openai_client_factory=lambda timeout=480: _FakeHttpxClient(
                lambda m, u, h, b: _FakeStreamResponse(
                    200,
                    lines=[
                        'data: {"type":"response.output_text.delta","delta":"{\\"ok\\": true}"}',
                        "",
                        'data: {"type":"response.completed","response":{"usage":{"input_tokens":10,"output_tokens":20,"total_tokens":30}}}',
                        "",
                    ],
                    headers={"content-type": "text/event-stream"},
                )
            ),
        )
        self.assertTrue(batch_res["ok"])
        self.assertLessEqual(batch_res["max_concurrency"], 3)


if __name__ == "__main__":
    unittest.main()
