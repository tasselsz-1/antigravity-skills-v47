from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[3]
TOOLS = ROOT / "tools"
for entry in (str(ROOT), str(TOOLS)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from tools.ext_collab.common import resolve_episode_paths, write_json_atomic
from tools.ext_collab.p2_autopilot import CONSERVATIVE_V21_FLAGS, P2Autopilot
from tools.ext_collab.p2_flow_daemon_mgr import FlowDaemonManager


def _make_img(path: Path, color=(80, 90, 100)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 96), color).save(path)
    return path


def _qc_payload(uid: str, *, verdict="PASS", pick=2, remedy_keep=None):
    return {
        "unit_id": uid,
        "verdict": verdict,
        "recommended_index": pick,
        "overall_score": 28 if verdict == "PASS" else 20,
        "summary_reason": "测试结论理由足够完整清晰",
        "candidates": [
            {"index": i, "score": 28 if i == pick else 21, "pros": ["构图稳定"], "cons": [],
             "reason": f"候选 #{i} 测试评估理由完整无缺"}
            for i in range(1, 5)
        ],
        "remedy_plan": (
            {"keep_base_index": remedy_keep, "mode": "局部修改", "prompt_patch_en": "Fix left hand detail cleanly."}
            if verdict == "REMEDY" else None
        ),
    }


class FakePopen:
    def __init__(self, *, pid=4242, exit_code=None):
        self.pid = pid
        self.returncode = exit_code
        self.terminated = False
        self.stdout = io.BytesIO(json.dumps({
            "ok": True, "healthy": True, "profile": "p1", "foreground": True, "pid": 555,
            "chrome_launch_id": "launch-1", "state_file": "mock-state",
        }).encode())

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout=None):
        self.returncode = 0 if self.returncode is None else self.returncode
        return self.returncode

    def kill(self):
        self.terminated = True
        self.returncode = -9


class FlowDaemonManagerEnsureTests(unittest.TestCase):
    def test_reuses_external_and_managed_daemon_without_cold_launch(self):
        popen = Mock()
        status_runner = Mock(return_value=SimpleNamespace(returncode=0, stdout='{"ok":true,"alive":true,"healthy":true,"profile":"p1","pid":555,"chrome_launch_id":"launch-1"}'))
        mgr = FlowDaemonManager(
            state_reader=lambda **_: {"p1": {"status": "healthy", "next_ready_sec": 0}},
            popen_factory=popen,
            status_runner=status_runner,
        )
        res = mgr.ensure_daemon("p1")
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "REUSED_EXTERNAL")
        popen.assert_not_called()

    def test_rechecks_ledger_before_reusing_live_daemon(self):
        probe = Mock()
        mgr = FlowDaemonManager(state_reader=lambda **_: {"A": {"status": "cooldown"}},
                                status_runner=probe, popen_factory=Mock())
        mgr._managed["A"] = (FakePopen(), {}, None)
        self.assertEqual(mgr.ensure_daemon("A")["status"], "COOLDOWN")
        probe.assert_not_called()
        mgr.popen_factory.assert_not_called()

    def test_failed_owned_stop_keeps_handle_and_reports_failure(self):
        proc = FakePopen()
        stop = Mock(return_value=SimpleNamespace(returncode=1, stdout=b"{}"))
        mgr = FlowDaemonManager(stop_runner=stop)
        mgr._managed["A"] = (proc, {"profile":"A", "foreground":True, "pid":555,
                                    "chrome_launch_id":"instance", "state_file":"mock"}, None)
        self.assertEqual(mgr.stop_all()[0]["status"], "STOP_FAILED")
        self.assertIn("A", mgr._managed)
        self.assertFalse(proc.terminated)

    def test_probe_failure_never_launches_or_discards_gate_code(self):
        for code in (42, 43, 44, 45, 46, 47, 48):
            with self.subTest(code=code):
                launch = Mock()
                mgr = FlowDaemonManager(state_reader=lambda **_: {"A": {"status": "healthy"}},
                    popen_factory=launch, status_runner=Mock(return_value=SimpleNamespace(returncode=code)))
                result = mgr.ensure_daemon("A")
                self.assertEqual(result["exit_code"], code)
                self.assertFalse(result["ok"])
                launch.assert_not_called()

    def test_blocks_restricted_or_cooldown_profile_without_launching(self):
        popen = Mock()
        dead = Mock(return_value=SimpleNamespace(returncode=1, stdout="{}"))
        mgr_blocked = FlowDaemonManager(
            state_reader=lambda **_: {"p2": {"status": "breaker_open", "breaker_open": True}},
            popen_factory=popen, status_runner=dead,
        )
        r1 = mgr_blocked.ensure_daemon("p2")
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["status"], "BLOCKED")

        mgr_cool = FlowDaemonManager(
            state_reader=lambda **_: {"p1": {"status": "cooldown", "next_ready_sec": 120.0,
                                             "next_chrome_launch_wait_sec": 120.0}},
            popen_factory=popen, status_runner=dead,
        )
        r2 = mgr_cool.ensure_daemon("p1")
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["status"], "COOLDOWN")
        self.assertEqual(r2["wait_sec"], 120.0)
        popen.assert_not_called()

    def test_starts_managed_daemon_serve_reuses_and_stops_cleanly(self):
        proc = FakePopen(pid=9901)
        calls = {"status": 0}

        def status_runner(cmd, **kw):
            calls["status"] += 1
            return SimpleNamespace(returncode=0, stdout='{"ok":true,"alive":true,"healthy":true,"profile":"p1","pid":555,"chrome_launch_id":"launch-1"}' if calls["status"] >= 2 else '{"ok":true,"alive":false,"healthy":false,"profile":"p1"}')

        popen = Mock(return_value=proc)
        stop_runner = Mock(return_value=SimpleNamespace(returncode=0, stdout='{"stopped": true}'))
        mgr = FlowDaemonManager(
            state_reader=lambda **_: {"p1": {"status": "healthy", "next_ready_sec": 0}},
            popen_factory=popen, status_runner=status_runner, stop_runner=stop_runner,
        )
        r1 = mgr.ensure_daemon("p1", browser_engine="playwright", idle_timeout_sec=1500, poll_interval_sec=0.01)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["status"], "STARTED")
        cmd = popen.call_args.args[0]
        self.assertIn("daemon", cmd)
        self.assertIn("serve", cmd)
        self.assertIn("--profile", cmd)
        self.assertIn("p1", cmd)
        self.assertIn("--browser-engine", cmd)
        self.assertIn("playwright", cmd)

        r2 = mgr.ensure_daemon("p1")
        self.assertEqual(r2["status"], "REUSED_MANAGED")
        self.assertEqual(popen.call_count, 1)

        mgr.stop_all()
        self.assertIsNotNone(proc.poll())
        self.assertIn("stop-owned", stop_runner.call_args.args[0])
        stop_runner.assert_called_once()


class P2AutopilotFlowDispatchTests(unittest.TestCase):
    def _build_workspace(self, units_meta):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"GFLOW_DB_PATH": "off", "GFLOW_CLI_HOME": str(root / "gflow")}))
        paths = resolve_episode_paths(project_dir=root, episode="第01集")
        paths.batches_dir.mkdir(parents=True, exist_ok=True)
        paths.handoff_dir.mkdir(parents=True, exist_ok=True)
        batch = paths.batches_dir / "批次01"
        batch.mkdir(parents=True, exist_ok=True)
        ref = _make_img(paths.analysis_dir / "ref_clean_frames" / "seg_01_净参考.jpg", (40, 50, 60))
        jobs = []
        for uid in units_meta:
            udir = batch / uid
            udir.mkdir(parents=True, exist_ok=True)
            pfile = udir / "完整提示词.txt"
            pfile.write_text("9:16 vertical cinematic frame, clean live-action.", encoding="utf-8")
            jobs.append({
                "unit": uid, "unit_id": uid, "batch_id": "批次01", "wave": 3,
                "output_dir": str(udir), "prompt_file": str(pfile),
                "source_frame": str(ref), "ref_images": [str(ref)],
                "aspect_ratio": "9:16",
            })
        write_json_atomic(batch / "jobs.json", jobs)
        return paths, batch

    def _fake_save_batch_runner(self, batch: Path):
        def runner(command, *args):
            if command == "save-unit":
                idx_u = args.index("--unit")
                uid = args[idx_u + 1]
                idx_p = args.index("--tool-png")
                src = Path(args[idx_p + 1])
                idx_j = args.index("--jobs-file")
                jobs = json.loads(Path(args[idx_j + 1]).read_text(encoding="utf-8"))
                job = next(j for j in jobs if (j.get("unit") or j.get("unit_id")) == uid)
                attempt = job.get("attempt", "初始")
                out_dir = Path(job["output_dir"])
                out_dir.mkdir(parents=True, exist_ok=True)
                target = out_dir / (f"{attempt}.png")
                target.write_bytes(src.read_bytes())
                from tools.ext_collab.common import sha256_file
                write_json_atomic(out_dir / "result.json", {
                    "status": "OK", "attempt": attempt, "png": str(target),
                    "png_sha256": sha256_file(target),
                })
            elif command == "remedy-prep":
                idx_r = args.index("--review-json")
                rev = json.loads(Path(args[idx_r + 1]).read_text(encoding="utf-8"))
                uid = next(iter(rev["remedies"]))
                remedy_out = batch / uid / "补救"
                remedy_out.mkdir(parents=True, exist_ok=True)
                write_json_atomic(batch / "remedy_jobs.json", [{
                    "unit": uid, "unit_id": uid, "attempt": "补救", "output_dir": str(remedy_out),
                }])
            elif command == "contact":
                _make_img(batch / "源与初图接触表.jpg", (120, 120, 120))
        return runner

    def test_auto_generate_end_to_end_and_project_id_propagation(self):
        paths, batch = self._build_workspace(["segment_01_镜头01_首帧", "segment_02_镜头01_首帧"])
        daemon_mgr = Mock()
        daemon_mgr.ensure_daemon.return_value = {"ok": True, "status": "STARTED", "profile": "p1", "pid": 123}
        daemon_mgr.stop_all.return_value = None
        seen_cmds = []

        def fake_flow(plan_cmd, run_cmd, *, profile, unit_id, work_dir):
            seen_cmds.append((unit_id, list(plan_cmd), list(run_cmd)))
            udir = batch / unit_id
            cands = []
            for idx in range(1, 5):
                p = _make_img(udir / f".flow_raw_初始_{idx}.jpg", (30 * idx, 40, 50))
                cands.append({"index": idx, "local_path": str(p), "media_id": f"mid-{unit_id}-{idx}"})
            state_p = work_dir / "flow_image_state.json"
            doc = json.loads(state_p.read_text(encoding="utf-8")) if state_p.is_file() else {"jobs": {}}
            doc.update({"flow_profile": profile, "flow_project_id": "proj-minted-01", "flow_project_tiles": 12})
            doc["jobs"][unit_id] = {"status": "DONE", "profile": profile, "project_id": "proj-minted-01", "candidates": cands}
            write_json_atomic(state_p, doc)
            return {"stage": "run", "returncode": 0, "stdout": "", "stderr": ""}

        qc = Mock()
        qc.review.side_effect = lambda uid, **kw: _qc_payload(uid, verdict="PASS", pick=2)
        pilot = P2Autopilot(
            paths, daemon_manager=daemon_mgr, notifier=Mock(), qc_adapter=qc,
            batch_runner=self._fake_save_batch_runner(batch), flow_executor=fake_flow,
            account_reader=lambda: {"p1": {"status": "healthy", "next_ready_sec": 0}},
        )
        pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
        # Tick 1 generates seg01 & seg02? Per-profile sequential: tick1 -> seg01 gen; tick2 -> seg01 QC + seg02 gen; tick3 -> seg02 QC
        for _ in range(5):
            pilot.tick()

        self.assertEqual(len(seen_cmds), 2)
        _, _, run1 = seen_cmds[0]
        _, _, run2 = seen_cmds[1]
        self.assertIn("--session-mode", run1)
        self.assertIn("daemon", run1)
        self.assertIn("--browser-engine", run1)
        self.assertIn("playwright", run1)
        for flag in CONSERVATIVE_V21_FLAGS:
            self.assertIn(flag, run1)
        # Second unit in the same slice must inherit minted --project ID!
        self.assertIn("--project-id", run2)
        self.assertIn("proj-minted-01", run2)

        st = pilot.state()
        self.assertEqual([u["status"] for u in st["units"]], ["SAVED", "SAVED"])
        ledger = pilot.ledger_state()["units"]
        self.assertEqual(ledger["segment_01_镜头01_首帧"]["selected_media_id"], "mid-segment_01_镜头01_首帧-2")
        self.assertEqual(ledger["segment_02_镜头01_首帧"]["flow_project_id"], "proj-minted-01")

    def test_remedy_auto_dispatches_once_then_escalates_to_human_review(self):
        paths, batch = self._build_workspace(["segment_01_镜头01_首帧"])
        daemon_mgr = Mock()
        daemon_mgr.ensure_daemon.return_value = {"ok": True, "status": "REUSED_MANAGED", "profile": "p1"}
        daemon_mgr.stop_all.return_value = None
        run_history = []

        def fake_flow(plan_cmd, run_cmd, *, profile, unit_id, work_dir):
            run_history.append((list(plan_cmd), list(run_cmd), work_dir))
            is_remedy = "remedy" in work_dir.name
            out_dir = (batch / unit_id / "补救" / "round_0001") if is_remedy else (batch / unit_id)
            prefix = ".flow_raw_补救" if is_remedy else ".flow_raw_初始"
            cands = []
            for idx in range(1, 5):
                p = _make_img(out_dir / f"{prefix}_{idx}.jpg", (20 * idx + (90 if is_remedy else 0), 30, 40))
                cands.append({"index": idx, "local_path": str(p), "media_id": f"mid-{int(is_remedy)}-{idx}"})
            write_json_atomic(work_dir / "flow_image_state.json", {
                "flow_profile": profile, "flow_project_id": "proj-keep-1", "flow_project_tiles": 16,
                "jobs": {unit_id: {"status": "DONE", "profile": profile, "project_id": "proj-keep-1", "candidates": cands}},
            })
            return {"stage": "run", "returncode": 0, "stdout": "", "stderr": ""}

        qc = Mock()
        qc.review.side_effect = [
            _qc_payload("segment_01_镜头01_首帧", verdict="REMEDY", pick=2, remedy_keep=2),
            _qc_payload("segment_01_镜头01_首帧", verdict="REMEDY", pick=3, remedy_keep=3),
        ]
        notifier = Mock()
        pilot = P2Autopilot(
            paths, daemon_manager=daemon_mgr, notifier=notifier, qc_adapter=qc,
            batch_runner=self._fake_save_batch_runner(batch), flow_executor=fake_flow,
            account_reader=lambda: {"p1": {"status": "healthy", "next_ready_sec": 0}},
        )
        pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
        for _ in range(6):
            pilot.tick()

        self.assertEqual(len(run_history), 2)
        # Remedy round must pass --project proj-keep-1 for same-project reuse
        self.assertIn("--project-id", run_history[1][1])
        self.assertIn("proj-keep-1", run_history[1][1])
        row = pilot.state()["units"][0]
        self.assertEqual(row["status"], "NEEDS_USER_REVIEW")
        notifier.notify_review.assert_called_once()

    def test_exit_43_stops_only_affected_account_zero_retry_zero_failover(self):
        paths, batch = self._build_workspace(["segment_01_镜头01_首帧", "segment_02_镜头01_首帧"])
        daemon_mgr = Mock()
        daemon_mgr.ensure_daemon.return_value = {"ok": True, "status": "REUSED_MANAGED"}
        daemon_mgr.stop_daemon.return_value = {"status": "STOPPED", "stopped": True}
        daemon_mgr.stop_all.return_value = None
        called_profiles = []

        def fake_flow(plan_cmd, run_cmd, *, profile, unit_id, work_dir):
            called_profiles.append((profile, unit_id))
            if profile == "A":
                return {"stage": "run", "returncode": 43, "stdout": "", "stderr": "403 WAF"}
            udir = batch / unit_id
            cands = []
            for idx in range(1, 5):
                p = _make_img(udir / f".flow_raw_初始_{idx}.jpg", (50 * idx, 20, 30))
                cands.append({"index": idx, "local_path": str(p), "media_id": f"mid-B-{idx}"})
            write_json_atomic(work_dir / "flow_image_state.json", {
                "flow_profile": profile, "flow_project_id": "proj-B", "flow_project_tiles": 8,
                "jobs": {unit_id: {"status": "DONE", "profile": profile, "project_id": "proj-B", "candidates": cands}},
            })
            return {"stage": "run", "returncode": 0, "stdout": "", "stderr": ""}

        qc = Mock()
        qc.review.side_effect = lambda uid, **kw: _qc_payload(uid, verdict="PASS", pick=1)
        notifier = Mock()
        pilot = P2Autopilot(
            paths, daemon_manager=daemon_mgr, notifier=notifier, qc_adapter=qc,
            batch_runner=self._fake_save_batch_runner(batch), flow_executor=fake_flow,
            account_reader=lambda: {"A": {"status": "healthy"}, "B": {"status": "healthy"}},
        )
        pilot.ingest(
            source_path=str(paths.work_dir), auto_generate=True,
            account_assignments={
                "A": [{"units": ["segment_01_镜头01_首帧"]}],
                "B": [{"units": ["segment_02_镜头01_首帧"]}],
            },
        )
        for _ in range(4):
            pilot.tick()

        # A was called once (zero retry!), NEVER failed over to B; B finished its own pre-assigned unit cleanly
        self.assertEqual(called_profiles, [("A", "segment_01_镜头01_首帧"), ("B", "segment_02_镜头01_首帧")])
        daemon_mgr.stop_daemon.assert_called_once_with("A", force=True)
        units = {u["unit_id"]: u for u in pilot.state()["units"]}
        self.assertEqual(units["segment_01_镜头01_首帧"]["status"], "STOPPED")
        self.assertEqual(units["segment_02_镜头01_首帧"]["status"], "SAVED")
        # resume_account must refuse to clear a breaker local_stop!
        with self.assertRaises(RuntimeError):
            pilot.control({"action": "resume_account", "profile": "A"})

    def test_exit_42_and_cooldown_pause_account_until_explicit_resume(self):
        paths, batch = self._build_workspace(["segment_01_镜头01_首帧"])
        daemon_mgr = Mock()
        daemon_mgr.ensure_daemon.side_effect = [
            {"ok": False, "status": "COOLDOWN", "profile": "A", "wait_sec": 90.0, "reason": "日启冷却"},
            {"ok": True, "status": "STARTED", "profile": "A", "pid": 777},
        ]
        daemon_mgr.stop_all.return_value = None
        flow_calls = []

        def fake_flow(plan_cmd, run_cmd, *, profile, unit_id, work_dir):
            flow_calls.append(unit_id)
            return {"stage": "run", "returncode": 42, "stdout": "", "stderr": "cap"}

        notifier = Mock()
        pilot = P2Autopilot(
            paths, daemon_manager=daemon_mgr, notifier=notifier, qc_adapter=Mock(),
            batch_runner=self._fake_save_batch_runner(batch), flow_executor=fake_flow,
            account_reader=lambda: {"A": {"status": "healthy"}},
        )
        pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
        pilot.tick()
        self.assertEqual(flow_calls, [])
        self.assertIn("local_pause", pilot.state()["flow_accounts"]["A"])
        # Next tick must NOT auto-retry while paused
        pilot.tick()
        self.assertEqual(flow_calls, [])
        # Explicit human resume allows dispatch; exit 42 pauses again with zero auto-retry
        pilot.control({"action": "resume_account", "profile": "A"})
        self.assertNotIn("local_pause", pilot.state()["flow_accounts"]["A"])
        pilot.tick()
        self.assertEqual(flow_calls, ["segment_01_镜头01_首帧"])
        self.assertEqual(pilot.state()["flow_accounts"]["A"]["local_pause"]["exit_code"], 42)
        pilot.tick()
        self.assertEqual(len(flow_calls), 1)

    def test_shared_account_excludes_other_desk_and_preserves_46_until_manual_resume(self):
        first_paths, _ = self._build_workspace(["A1"])
        other_paths, _ = self._build_workspace(["A2"])
        entered, release = threading.Event(), threading.Event()
        def quota(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise AssertionError("test synchronization timeout")
            return {"returncode": 46}
        options = dict(daemon_manager=Mock(), account_reader=lambda: {"P":{"status":"healthy"}}, notifier=Mock())
        first = P2Autopilot(first_paths, flow_executor=quota, **options)
        execute = Mock(return_value={"returncode": 46})
        other = P2Autopilot(other_paths, flow_executor=execute, **options)
        for pilot in (first, other):
            pilot.ingest(source_path=str(pilot.paths.work_dir), auto_generate=True)
        worker = threading.Thread(target=first.tick)
        worker.start()
        try:
            self.assertTrue(entered.wait(10))
            other.tick()
            execute.assert_not_called()
        finally:
            release.set()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        other.tick()
        execute.assert_not_called()
        self.assertTrue(other.state()["flow_accounts"]["P"]["foreign_pause"])
        first.control({"action":"resume_account", "profile":"P"})
        other.tick()
        execute.assert_called_once()

    def test_interrupted_generation_reconciles_without_replay(self):
        paths, _ = self._build_workspace(["A1"])
        pilot = P2Autopilot(paths, account_reader=lambda: {"P":{"status":"healthy"}},
                            flow_executor=Mock(), daemon_manager=Mock(), notifier=Mock())
        pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
        with pilot._edit() as data:
            data["units"]["A1"].update(status="GENERATING", owner_pid=-1)
        pilot._recover()
        pilot.control({"action": "resume"})
        pilot.tick()
        self.assertEqual(pilot.state()["units"][0]["interrupted_stage"], "GENERATING")
        self.assertEqual(pilot.state()["flow_accounts"]["P"]["local_stop"]["exit_code"], 44)
        pilot.flow_executor.assert_not_called()

    def test_existing_finalization_or_nonflow_backend_prevents_launch(self):
        for filename, receipt in (("finalize_receipt.json", {"ok": True}),
                                  ("p2_backend.json", {"backend_used": "codex"})):
            with self.subTest(filename=filename):
                paths, batch = self._build_workspace(["A1"])
                pilot = P2Autopilot(paths, account_reader=lambda: {"P":{"status":"healthy"}},
                                    flow_executor=Mock(), daemon_manager=Mock(), notifier=Mock())
                pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
                write_json_atomic(batch / filename, receipt)
                pilot.tick()
                pilot.flow_executor.assert_not_called()
                pilot.daemon_manager.ensure_daemon.assert_not_called()

    def test_http_dispatch_fields_require_auth_and_strict_types(self):
        from tools.ext_collab.tests.test_p2_autopilot_http import P2AutopilotHTTPTest

        server = P2AutopilotHTTPTest()
        self.addCleanup(server.doCleanups)
        server.setUp()
        for invalid in (None, "true", 1, []):
            status, _ = server.request("autopilot/ingest", {"source_path":str(server.source), "auto_generate":invalid})
            self.assertEqual(status, 400)
        status, _ = server.request("autopilot/control", {"action":"resume_account", "profile":"P"}, auth=False)
        self.assertEqual(status, 403)
        server.pilot.control.assert_not_called()
        server.pilot.ingest.assert_not_called()
        status, _ = server.request("autopilot/ingest", {"source_path":str(server.source), "auto_generate":True})
        self.assertEqual(status, 202)
        server.pilot.ingest.assert_called_once_with(source_path=server.source, auto_generate=True)

    def test_foreign_work_dir_and_refs_fail_before_daemon_start(self):
        for field in ("flow_work_dir", "refs"):
            with self.subTest(field=field):
                paths, _ = self._build_workspace(["A1"])
                mgr = Mock()
                pilot = P2Autopilot(paths, account_reader=lambda: {"P":{"status":"healthy"}},
                                    flow_executor=Mock(), daemon_manager=mgr, notifier=Mock())
                pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
                with pilot._edit() as data:
                    outside = str(paths.project_dir.parent / "outside")
                    data["units"]["A1"][field] = [outside] if field == "refs" else outside
                pilot.tick()
                mgr.ensure_daemon.assert_not_called()
                self.assertEqual(pilot.state()["units"][0]["status"], "STOPPED")

    def test_all_hard_exits_block_siblings_and_alert_exactly_once(self):
        for code in (43, 44, 45, 47, 48):
            with self.subTest(code=code):
                paths, _ = self._build_workspace(["A1", "A2"])
                execute = Mock(return_value={"returncode": code})
                manager, notifier = Mock(), Mock()
                manager.stop_daemon.return_value = {"status":"STOPPED"}
                pilot = P2Autopilot(paths, account_reader=lambda: {"P":{"status":"healthy"}},
                                    flow_executor=execute, daemon_manager=manager, notifier=notifier)
                pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
                pilot.tick()
                pilot.tick()
                self.assertEqual([r["status"] for r in pilot.state()["units"]], ["STOPPED", "STOPPED"])
                self.assertEqual(pilot.state()["accounts"]["P"]["local_stop"]["exit_code"], code)
                execute.assert_called_once()
                manager.stop_daemon.assert_called_once_with("P", force=True)
                notifier.notify.assert_called_once()

    def test_one_confirmation_releases_unchanged_quota_receipt(self):
        paths, _ = self._build_workspace(["A1"])
        def quota(plan, run, *, unit_id, profile, work_dir):
            write_json_atomic(work_dir / "flow_image_state.json", {"flow_profile": profile,
                "jobs": {unit_id: {"profile": profile, "status": "QUOTA_DEFERRED"}}})
            return {"returncode": 46}
        execute = Mock(side_effect=quota)
        pilot = P2Autopilot(paths, account_reader=lambda: {"P":{"status":"healthy"}},
                            flow_executor=execute, daemon_manager=Mock(), notifier=Mock())
        pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
        pilot.tick()
        pilot.control({"action":"resume_account","profile":"P"})
        pilot.tick()
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(pilot.state()["accounts"]["P"]["local_pause"]["exit_code"], 46)
        self.assertEqual(pilot.state()["units"][0]["status"], "WAITING_CANDIDATES")
        pilot.tick()
        self.assertEqual(execute.call_count, 2)

    def test_switch_off_during_plan_cancels_run(self):
        paths, _ = self._build_workspace(["A1"])
        pilot = P2Autopilot(paths, account_reader=lambda: {"P":{"status":"healthy"}},
                            daemon_manager=Mock(), notifier=Mock())
        pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
        def turn_off(cmd, **kwargs):
            self.assertIn("plan", cmd)
            pilot.control({"action":"config","auto_generate":False})
            return SimpleNamespace(returncode=0)
        with patch("tools.ext_collab.p2_autopilot.subprocess.run", side_effect=turn_off) as run:
            pilot.tick()
        run.assert_called_once()
        self.assertEqual(pilot.state()["units"][0]["status"], "WAITING_CANDIDATES")

    def test_preexisting_root_in_flight_and_quota_receipts_never_generate(self):
        for code in (None, 42, 46):
            with self.subTest(code=code):
                paths, batch = self._build_workspace(["A1", "A2"])
                pilot = P2Autopilot(paths, account_reader=lambda: {"P":{"status":"healthy"}},
                                    flow_executor=Mock(return_value={"returncode": 42}),
                                    daemon_manager=Mock(), notifier=Mock())
                pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
                entry = {"profile":"P", "status":"IN_FLIGHT_UNCERTAIN" if code is None else "FAILED"}
                if code:
                    entry["exit_code"] = code
                write_json_atomic(batch / "flow_image_state.json", {"jobs":{"A1":entry, "A2": entry}})
                for _ in range(2):
                    pilot.tick()
                pilot.flow_executor.assert_not_called()
                if code:
                    self.assertEqual(pilot.state()["flow_accounts"]["P"]["local_pause"]["exit_code"], code)

    def test_real_offline_plan_accepts_first_and_remedy_jobs(self):
        uid = "segment_01_镜头01_首帧"
        paths, batch = self._build_workspace([uid])
        pilot = P2Autopilot(paths, account_reader=lambda: {"A": {"status": "healthy"}})
        pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
        row = pilot.state()["units"][0]
        row["flow_project_id"] = "project-test"
        for revision in (0, 1):
            with self.subTest(revision=revision):
                row["remedy_count"] = revision
                if revision:
                    row["redraw_request"] = {"state_dir": str(batch / "remedy-work"),
                        "candidate_dir": str(batch / uid / "补救"), "prompt_path": row["prompt_path"],
                        "reference_paths": row["refs"]}
                work, plan, run = pilot._prepare_flow_commands(row, {})
                for cmd in (plan, run):
                    self.assertEqual(cmd[cmd.index("--project-id") + 1], "project-test")
                result = subprocess.run(plan, capture_output=True, encoding="utf-8", errors="replace")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                job, = json.loads((work / "flow_image_plan.json").read_text(encoding="utf8"))["jobs"]
                self.assertEqual((job["job_id"], job["count"], job["aspect"]), (uid, 4, "9:16"))
                self.assertEqual(job["refs"], row["refs"])
                self.assertEqual(Path(job["out_file"]).parent, batch / uid / "补救" if revision else batch / uid)

    def test_existing_foreign_batch_plan_is_preserved(self):
        paths, _ = self._build_workspace(["A1"])
        pilot = P2Autopilot(paths, account_reader=lambda: {"P":{"status":"healthy"}},
                            notifier=Mock(), daemon_manager=Mock())
        pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
        work, plan, run = pilot._prepare_flow_commands(pilot.state()["units"][0], {})
        target = work / "flow_image_plan.json"
        write_json_atomic(target, {"ok":True, "jobs":[{"job_id":"other"}]})
        before = target.read_bytes()
        # The real offline planner must validate the job without replacing the user's plan.
        result = pilot._default_flow_executor(plan, run, profile="P", unit_id="A1", work_dir=work)
        self.assertEqual((result["stage"], result["returncode"]), ("plan", 2))
        self.assertEqual(target.read_bytes(), before)

    def test_missing_receipt_does_not_submit_again_after_restart(self):
        paths, _ = self._build_workspace(["A"])
        execute = Mock(return_value={"stage": "run", "returncode": 0})
        options = dict(daemon_manager=Mock(), account_reader=lambda: {"P": {"status": "healthy"}},
                       flow_executor=execute, notifier=Mock())
        pilot = P2Autopilot(paths, **options)
        pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
        pilot.tick()
        restarted = P2Autopilot(paths, **options)
        restarted.tick()
        restarted.tick()
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(restarted.state()["units"][0]["status"], "STOPPED")

    def test_exit_49_forwards_four_candidates_to_qc(self):
        paths, batch = self._build_workspace(["segment_01_镜头01_首帧"])
        daemon_mgr = Mock()
        daemon_mgr.ensure_daemon.return_value = {"ok": True, "status": "REUSED_MANAGED"}
        daemon_mgr.stop_all.return_value = None

        def fake_flow(plan_cmd, run_cmd, *, profile, unit_id, work_dir):
            udir = batch / unit_id
            cands = []
            for idx in range(1, 5):
                p = _make_img(udir / f".flow_raw_初始_{idx}.jpg", (70 + idx, 70, 70))
                cands.append({"index": idx, "local_path": str(p), "media_id": f"mid-49-{idx}"})
            write_json_atomic(work_dir / "flow_image_state.json", {
                "flow_profile": profile, "flow_project_id": "proj-49", "flow_project_tiles": 8,
                "jobs": {unit_id: {"status": "SAME_IMAGE_SUSPECT", "exit_code": 49,
                                   "profile": profile, "project_id": "proj-49", "candidates": cands}},
            })
            return {"stage": "run", "returncode": 49, "stdout": "", "stderr": ""}

        qc = Mock()
        qc.review.return_value = _qc_payload("segment_01_镜头01_首帧", verdict="PASS", pick=3)
        pilot = P2Autopilot(
            paths, daemon_manager=daemon_mgr, notifier=Mock(), qc_adapter=qc,
            batch_runner=self._fake_save_batch_runner(batch), flow_executor=fake_flow,
            account_reader=lambda: {"A": {"status": "healthy"}},
        )
        pilot.ingest(source_path=str(paths.work_dir), auto_generate=True)
        pilot.tick()
        pilot.tick()
        qc.review.assert_called_once()
        self.assertEqual(pilot.state()["units"][0]["status"], "SAVED")

    def test_multipart_zip_ingest_accepts_auto_generate_bool(self):
        import zipfile
        from http.client import HTTPConnection
        from tools.ext_collab.ext_desk import Desk, create_desk_server

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = resolve_episode_paths(project_dir=root, episode="第01集")
        token = "local_multipart_token_0123456789"
        desk = Desk(paths, token)
        desk.p2.autopilot.account_reader = lambda: {"A": {"status": "healthy"}}
        desk.p2.autopilot.notifier = Mock()
        server = create_desk_server(desk, port=0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

        ref_buf = io.BytesIO()
        Image.new("RGB", (64, 96), (30, 50, 70)).save(ref_buf, format="PNG")
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("jobs.json", json.dumps({
                "batch_id": "批次01", "wave": 1,
                "jobs": [{"unit_id": "segment_01_镜头01_首帧", "prompt": "test prompt",
                          "source_frame": "refs/ref.png", "refs": ["refs/ref.png"]}],
            }))
            zf.writestr("refs/ref.png", ref_buf.getvalue())

        def post_mp(auto_val: str):
            b = "----TestMpBoundary123"
            body = (
                f"--{b}\r\nContent-Disposition: form-data; name=\"auto_generate\"\r\n\r\n{auto_val}\r\n"
                f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"pack.zip\"\r\n"
                f"Content-Type: application/zip\r\n\r\n"
            ).encode("utf-8") + zbuf.getvalue() + f"\r\n--{b}--\r\n".encode("utf-8")
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=15)
            try:
                conn.request("POST", "/api/p2/autopilot/ingest", body, {
                    "Content-Type": f"multipart/form-data; boundary={b}",
                    "X-Desk-Token": token,
                })
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read())
            finally:
                conn.close()

        bad_st, _ = post_mp('"yes"')
        self.assertEqual(bad_st, 400)
        ok_st, payload = post_mp("true")
        self.assertEqual(ok_st, 202, payload)
        self.assertTrue(desk.p2.autopilot.state()["config"]["auto_generate"])

    def test_read_json_retries_windows_transient_permission_error(self):
        from tools.ext_collab import common

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target = root / "state.json"
        target.write_text('{"ok": true}\n', encoding="utf-8")
        real_open = Path.open
        calls = {"n": 0}

        def flaky_open(self_path, *args, **kwargs):
            if self_path == target and calls["n"] < 2:
                calls["n"] += 1
                err = PermissionError("transient lock")
                err.winerror = 5
                raise err
            return real_open(self_path, *args, **kwargs)

        with patch.object(Path, "open", flaky_open):
            doc = common.read_json(target, {})
        self.assertEqual(doc, {"ok": True})
        self.assertEqual(calls["n"], 2)

    def test_p4_stub_preflight_reports_submission_paused_and_shares_daemon_manager(self):
        paths, _ = self._build_workspace(["segment_01_镜头01_首帧"])
        mgr = FlowDaemonManager(state_reader=lambda **_: {
            "A": {"status": "healthy", "next_ready_sec": 0, "cross_modal_cooldown_remaining_sec": 0},
            "B": {"status": "breaker_open", "breaker_open": True},
        })
        pilot = P2Autopilot(paths, daemon_manager=mgr, account_reader=lambda: {})
        self.assertIs(pilot.plugins["video"].daemon_manager, mgr)
        fake_ledger = {
            "units": {
                "segment_01_镜头01_首帧": {
                    "p4_zero_upload_eligible": True,
                    "flow_profile": "A",
                    "flow_project_id": "proj-1",
                }
            }
        }
        with patch("tools.ext_collab.p2_asset_ledger.sync_episode_ledger", return_value=fake_ledger):
            res = pilot.plugins["video"].preflight("segment_01_镜头01_首帧")
        self.assertFalse(res["eligible"])
        self.assertEqual(res["reasons"], ["submission_paused"])


if __name__ == "__main__":
    unittest.main()
