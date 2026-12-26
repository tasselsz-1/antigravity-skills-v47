"""Offline regression coverage for observed Flow receipts; no service or daemon is run."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ext_collab.common import resolve_episode_paths, write_json_atomic
from ext_collab.p2_autopilot import P2Autopilot


class FlowObservationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        paths = resolve_episode_paths(project_dir=tmp.name, episode="第01集")
        self.batch = paths.batches_dir / "批次01"
        self.state_file = self.batch / "_flow_work" / "flow_image_state.json"
        self.manager = Mock()
        self.manager.stop_daemon.return_value = {"status": "UNCONFIRMED", "stopped": False}
        self.notifier = Mock()
        self.pilot = P2Autopilot(paths, daemon_manager=self.manager,
            notifier=self.notifier, account_reader=lambda: {"A": {"status": "healthy"}, "B": {"status": "healthy"}})
        self.addCleanup(self.pilot.close)
        self.pilot._review = Mock()

    def add(self, uid, owner, *, raw=False):
        from PIL import Image

        folder = self.batch / uid
        folder.mkdir(parents=True)
        paths = [folder / f".flow_raw_初始_{i}.jpg" for i in range(1, 5)]
        if raw:
            for i, file in enumerate(paths):
                Image.new("RGB", (8, 8), (i, 3, 4)).save(file)
        with self.pilot._edit() as state:
            state["units"][uid] = {"batch_dir": str(self.batch), "batch_id": self.batch.name,
                "unit_id": uid, "remedy_count": 0, "wave": 1, "status": "WAITING_CANDIDATES",
                "flow_profile": owner, "flow_project_id": owner + "-project" if owner else None}
            state["batches"][self.batch.name] = {"status": "OPEN"}
            if owner:
                state["accounts"][owner] = {"enabled": True}
        return paths

    def record(self, rows):
        write_json_atomic(self.state_file, {"jobs": rows})

    def test_bound_account_isolated_once_other_account_receipts_continue(self):
        self.add("bad", "A")
        self.add("pending", "A", raw=True)
        healthy = self.add("good", "B", raw=True)
        self.record({"bad": {"profile": "A", "exit_code": 43},
                     "good": {"profile": "B", "project_id": "B-project", "exit_code": 49,
                              "candidates": [str(p) for p in healthy]}})
        self.pilot.tick()
        self.pilot.tick()
        d = self.pilot.state()
        self.assertFalse(d["paused"])
        self.assertEqual([r["status"] for r in d["units"]], ["STOPPED", "STOPPED", "QC_RUNNING"])
        local = d["flow_accounts"]["A"]["local_stop"]
        self.assertEqual((local["exit_code"], local["daemon_stop"]), (43, "UNCONFIRMED"))
        self.assertTrue(d["flow_accounts"]["A"]["breaker_requires_manual_reset"])
        self.pilot.control({"action": "account", "profile": "A", "enabled": True})
        self.assertTrue(self.pilot.state()["flow_accounts"]["A"]["breaker_open"])
        self.manager.stop_daemon.assert_called_once_with("A", force=True)
        self.notifier.notify.assert_called_once()
        self.assertEqual(self.pilot._review.call_args.args[0]["unit_id"], "good")

    def test_wrong_profile_or_project_cannot_block_or_publish(self):
        self.add("wrong_account", "A", raw=True)
        self.add("wrong_project", "B", raw=True)
        self.add("unknown", None, raw=True)
        self.record({"wrong_account": {"profile": "B", "exit_code": 43},
                     "wrong_project": {"profile": "B", "project_id": "foreign", "exit_code": 49},
                     "unknown": {"profile": "A", "project_id": "arbitrary", "exit_code": 403}})
        self.pilot.tick()
        self.manager.stop_daemon.assert_not_called()
        self.pilot._review.assert_not_called()
        state = self.pilot.state()
        self.assertTrue(all(row["status"] == "STOPPED" for row in state["units"]))
        self.assertFalse(state["paused"])
        self.assertNotIn("local_stop", state["flow_accounts"]["A"])

    def test_real_runner_event_classification_ignores_older_attempt(self):
        self.add("old", "B")
        self.add("new", "A")
        stamp = "2026-12-08T14:00:00+00:00"
        failure = {"status": "FAILED", "gflow_exit": 1, "error": "fixture", "updated_at": stamp}
        self.record({"old": dict(failure, profile="B", project_id="B-project"),
                     "new": dict(failure, profile="A", project_id="A-project")})
        lines = [dict(job_id=key, event="WAF_403", reason="fixture", exit_code=1, ts=value)
                 for key, value in (("old", "2025-11-01T14:00:00+00:00"), ("new", stamp))]
        (self.state_file.parent / "flow_image_log.jsonl").write_text(
            "\n".join(json.dumps(line) for line in lines), encoding="utf8")
        self.pilot.tick()
        self.manager.stop_daemon.assert_called_once_with("A", force=True)
        self.assertNotIn("local_stop", self.pilot.state()["flow_accounts"]["B"])

    def test_active_request_and_broken_same_image_do_not_use_old_candidates(self):
        self.add("running", "A", raw=True)
        damaged = self.add("damaged", "B", raw=True)
        damaged[-1].write_bytes(b"not an image")
        self.record({"running": {"profile": "A", "project_id": "A-project",
                                 "status": "IN_FLIGHT_UNCERTAIN", "error": ""},
                     "damaged": {"profile": "B", "project_id": "B-project",
                                 "status": "SAME_IMAGE_SUSPECT"}})
        self.pilot.tick()
        states = self.pilot.state()["units"]
        self.assertEqual([row["status"] for row in states], ["WAITING_CANDIDATES", "STOPPED"])
        self.assertEqual(states[1]["observed_exit_code"], 49)
        self.manager.stop_daemon.assert_not_called()
        self.pilot._review.assert_not_called()

    def test_preexisting_block_on_one_profile_leaves_other_profile_enabled(self):
        self.add("quota", "A")
        self.add("other", "B", raw=True)
        self.record({"quota": {"profile": "A", "project_id": "A-project", "exit_code": 46}})
        self.pilot.tick()
        self.assertFalse(self.pilot.state()["paused"])
        self.assertEqual(self.pilot.state()["units"][0]["observed_exit_code"], 46)
        self.manager.stop_daemon.assert_not_called()
        self.assertEqual(self.pilot._review.call_args.args[0]["unit_id"], "other")

    def test_quota_wait_ignores_stale_images_until_new_local_receipt(self):
        waiting = self.add("wait", "A", raw=True)
        self.add("ready", "B", raw=True)
        self.record({"wait": {"exit_code": 42, "status": "FAILED",
                              "profile": "A", "project_id": "A-project"}})
        self.pilot.tick()
        state = self.pilot.state()
        self.assertEqual(state["units"][0]["status"], "WAITING_CANDIDATES")
        self.assertEqual(self.pilot._review.call_args.args[0]["unit_id"], "ready")
        self.notifier.notify.assert_not_called()
        self.record({"wait": {"status": "DONE", "profile": "A", "project_id": "A-project",
                              "candidates": [str(file) for file in waiting]}})
        self.pilot.tick()
        self.assertEqual([c.args[0]["unit_id"] for c in self.pilot._review.call_args_list], ["ready", "wait"])
        self.manager.stop_daemon.assert_not_called()

    def test_each_attested_hard_stop_is_classified_and_cleanup_failure_is_visible(self):
        profiles = {f"p{code}": {"status": "healthy"} for code in (43, 44, 45, 47, 48, 403, 429)}
        self.pilot.account_reader = lambda: profiles
        self.manager.stop_daemon.side_effect = RuntimeError("本地会话已退出")
        receipts = {}
        for code in (43, 44, 45, 47, 48, 403, 429):
            profile = f"p{code}"
            uid = f"unit{code}"
            self.add(uid, profile)
            receipts[uid] = {"profile": profile, "project_id": profile + "-project", "exit_code": code}
        self.record(receipts)
        self.pilot.tick()
        self.pilot.tick()
        state = self.pilot.state()
        self.assertEqual(self.manager.stop_daemon.call_count, len(profiles))
        self.assertEqual(self.notifier.notify.call_count, len(profiles))
        self.assertFalse(state["paused"])
        self.assertTrue(all(r["status"] == "STOPPED" for r in state["units"]))
        self.assertTrue(all(a["local_stop"]["daemon_stop"].startswith("STOP_FAILED")
                            for a in state["flow_accounts"].values()))

    def test_daemon_cleanup_can_wait_while_other_profile_reviews_local_outputs(self):
        from threading import Event

        entered, release, reviewed = Event(), Event(), Event()
        self.add("failed", "A")
        self.add("healthy", "B", raw=True)
        self.record({"failed": {"exit_code": 48, "profile": "A", "project_id": "A-project"}})
        def stop(profile, *, force):
            entered.set()
            release.wait(4)
            return {"status": "STOPPED", "stopped": True}
        self.manager.stop_daemon.side_effect = stop
        self.pilot._review.side_effect = lambda *_: reviewed.set()
        self.pilot.start()
        try:
            self.assertTrue(entered.wait(3))
            self.assertTrue(reviewed.wait(3))
            self.assertEqual(self.pilot.state()["flow_accounts"]["A"]["local_stop"]["daemon_stop"], "PENDING")
        finally:
            release.set()
            self.pilot.close()
        self.assertEqual(self.pilot.state()["flow_accounts"]["A"]["local_stop"]["daemon_stop"], "STOPPED")
