"""Offline planner and cross-modal gate regression tests."""

from concurrent.futures import ThreadPoolExecutor
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tools.ext_collab.p2_autopilot_planner import build_autopilot_plan, load_existing_projects
from tools.ext_collab.p2_flow_daemon_mgr import FlowDaemonManager, normalize_state, read_account_states


class PlannerTest(unittest.TestCase):
    def setUp(self):
        self.accounts = {k: {"status": "healthy"} for k in ("p1", "p2")}
        self.units = [{"unit_id": f"u{i:02d}", "refs": [f"scene{i % 2}"]} for i in range(12)]

    def plan(self, units=None, **kwargs):
        return build_autopilot_plan(
            self.units if units is None else units, account_states=self.accounts,
            existing_states=kwargs.pop("existing_states", []), **kwargs)

    def test_cluster_and_balance_capacity(self):
        projects = self.plan()["projects"]
        self.assertEqual([len(pr["units"]) for pr in projects], [6, 6])
        self.assertEqual({pr["profile"] for pr in projects}, {"p1", "p2"})
        for pr in projects:
            self.assertEqual(len({int(i[1:]) % 2 for i in pr["units"]}), 1)
            self.assertEqual(pr["peak_tiles"], 24)

    def test_existing_project_capacity_includes_snapshots(self):
        existing = [{"profile": "p2", "project_id": "old", "units": ["u00"], "project_tiles_snapshot": 72}]
        projects = self.plan(self.units[:4], existing_states=existing)["projects"]
        old = next(pr for pr in projects if pr["project_id"])
        self.assertEqual(old["units"][0], "u00")
        self.assertEqual(old["peak_tiles"], 80)
        self.assertGreater(len(projects), 1)

    def test_explicit_project_needs_verified_ownership(self):
        assignments = {"p1": [{"project_id": "x", "units": ["u00", "u01"]}]}
        with self.assertRaises(ValueError):
            self.plan(self.units[:2], account_assignments=assignments)
        existing = [{"profile": "p2", "project_id": "x", "project_tiles_snapshot": 4}]
        with self.assertRaises(ValueError):
            self.plan(self.units[:2], existing_states=existing, account_assignments=assignments)
        existing[0]["profile"] = "p1"
        result = self.plan(self.units[:2], existing_states=existing, account_assignments=assignments)
        self.assertEqual(result["projects"][0]["peak_tiles"], 12)

    def test_explicit_slices_cannot_exceed_caps_or_partially_cover_input(self):
        for ids in (["u00"], ["u00", "u00"], [u["unit_id"] for u in self.units[:8]]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.plan(self.units[:8], account_assignments={"p1": [{"units": ids}]})
        with self.assertRaises(ValueError):
            self.plan(max_tiles=81)
        with self.assertRaises(ValueError):
            self.plan(self.units[:1], hard_max_segs=8)

    def test_tile_limit_with_multiple_frames_of_one_segment(self):
        units = [{"unit_id": f"f{i}", "segment_id": "s", "estimated_tiles": 12} for i in range(8)]
        self.assertEqual([p["peak_tiles"] for p in self.plan(units)["projects"]], [72, 24])

    def test_breaker_freezes_submissions_without_reassigning(self):
        self.accounts["p2"]["breaker_requires_manual_reset"] = True
        result = self.plan()
        self.assertTrue(result["submission_paused"])
        self.assertEqual(result["projects"], [])
        self.assertCountEqual(result["blocked_units"], [u["unit_id"] for u in self.units])
        with self.assertRaises(ValueError):
            self.plan(self.units[:1], account_assignments={"p2": [{"units": ["u00"]}]})

    def test_scan_existing_project_uses_job_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = Path(directory) / "批次01/_flow_work"
            batch.mkdir(parents=True)
            (batch / "flow_image_state.json").write_text(json.dumps({
                "flow_project_id": "pr", "flow_project_tiles": 12,
                "jobs": {"u": {"project_id": "pr", "profile": "one"},
                         "old": {"project_id": "old", "profile": "two"}}
            }), encoding="utf8")
            result = load_existing_projects(SimpleNamespace(batches_dir=Path(directory)))
            self.assertEqual(result[0]["profile"], "one")
            self.assertEqual(result[0]["units"], ["u"])

    def test_cross_modal_gate_and_redacted_summary(self):
        summary = {"next_hour_slot_wait_sec": 6, "cross_modal_cooldown_remaining_sec": 17.5,
                   "secret_key": "never-public", "pools": {"nano2_shared": {"cap": 10, "used": 3}}}
        account = normalize_state("p", summary)
        self.assertEqual(account["status"], "cooldown")
        self.assertEqual(account["daily_remaining"], 7)
        self.assertNotIn("secret_key", account)
        summary_n3 = {"pools": {"nano3_1k": {"cap": 560, "used": 60}, "nano2_shared": {"cap": 960, "used": 10}}}
        account_n3 = normalize_state("p", summary_n3)
        self.assertEqual(account_n3["status"], "healthy")
        self.assertEqual(account_n3["daily_remaining"], 500)
        mgr = FlowDaemonManager(state_reader=lambda **kw: {"p": account})
        result = mgr.preflight("p", modality="video")
        self.assertFalse(result["ready"])
        self.assertEqual(result["next_ready_sec"], 17.5)

    def test_other_profile_http_denial_freezes_preflight(self):
        states = {"a": {"status": "healthy"}, "b": {"status": "healthy", "http_status": 429}}
        result = FlowDaemonManager(state_reader=lambda **kw: states).preflight("a")
        self.assertFalse(result["ready"])
        self.assertTrue(result["submission_paused"])

    @patch("tools.ext_collab.p2_flow_daemon_mgr.subprocess.run")
    def test_snapshot_uses_offline_child_and_fixed_modality(self, run):
        run.return_value = SimpleNamespace(stdout=b'{"p":{"status":"breaker_open"}}')
        result = read_account_states(config_path="test.json", modality="video")
        self.assertEqual(result["p"]["status"], "breaker_open")
        args = run.call_args.args[0]
        self.assertIn("-B", args)
        self.assertEqual(args[-2:], ["video", "test.json"])
        self.assertFalse(any(arg == "daemon" for arg in args))
        with self.assertRaises(ValueError):
            read_account_states(modality="other")
        self.assertEqual(run.call_count, 1)

    @patch("tools.ext_collab.p2_flow_daemon_mgr._read_snapshot")
    def test_concurrent_polls_share_snapshot_and_preflight_refreshes(self, read):
        read.return_value = {"p": {"status": "healthy"}}
        with tempfile.TemporaryDirectory() as directory:
            def poll(_index):
                return read_account_states(config_path=Path(directory) / "config.json")
            with ThreadPoolExecutor(max_workers=6) as pool:
                snapshots = list(pool.map(poll, range(12)))
            self.assertEqual(read.call_count, 1)
            snapshots[0]["p"]["status"] = "modified"
            self.assertEqual(poll(0)["p"]["status"], "healthy")
            read.return_value = {"p": {"status": "breaker_open"}}
            fresh = read_account_states(config_path=Path(directory) / "config.json", refresh=True)
            self.assertEqual(fresh["p"]["status"], "breaker_open")
            self.assertEqual(read.call_count, 2)


class DaemonShutdownTests(unittest.TestCase):
    def setUp(self):
        self.reader = Mock(return_value={
            "a": {"status": "healthy"},
            "b": {"status": "breaker_open", "breaker_requires_manual_reset": True},
        })
        self.run = Mock(return_value=SimpleNamespace(returncode=0, stdout=b'{"stopped":true}'))
        self.manager = FlowDaemonManager(state_reader=self.reader, stop_runner=self.run)

    def test_stop_uses_confirmed_profile_and_runner_receipt(self):
        self.assertTrue(self.manager.stop_daemon("b", force=True)["stopped"])
        command = self.run.call_args.args[0]
        self.assertEqual(command[-4:], ["daemon", "stop", "--profile", "b"])
        self.assertIn("-B", command)
        self.assertEqual(Path(command[-5]).name, "flow_image_runner.py")

    def test_external_healthy_or_unknown_session_is_preserved(self):
        for profile, force in [("a", True), ("missing", True), ("b", False)]:
            self.assertEqual(self.manager.stop_daemon(profile, force)["status"], "UNCONFIRMED")
        self.run.assert_not_called()
        with self.assertRaises(ValueError):
            self.manager.stop_daemon("../b", force=True)

    def test_report_stop_failure_without_echoing_credentials(self):
        self.run.return_value = SimpleNamespace(returncode=2, stdout=b"session-secret")
        result = self.manager.stop_daemon("b", force=True)
        self.assertEqual(result["exit_code"], 2)
        self.assertEqual(result["status"], "STOP_FAILED")
        self.assertNotIn("secret", str(result))
        self.run.return_value = SimpleNamespace(returncode=0, stdout=b"broken receipt")
        self.assertFalse(self.manager.stop_daemon("b", force=True)["stopped"])

