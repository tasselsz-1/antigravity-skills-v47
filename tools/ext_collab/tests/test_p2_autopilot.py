from __future__ import annotations

import threading
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ext_collab.common import read_json, resolve_episode_paths, sha256_file, write_json_atomic
from ext_collab.p2_autopilot import P2Autopilot, P4VideoAutopilotStub


class TestP2Autopilot(unittest.TestCase):
    def setUp(self):
        from PIL import Image

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = resolve_episode_paths(project_dir=tmp.name, episode="第01集")
        self.batch = self.paths.batches_dir / "批次01"
        self.ref = self.paths.work_dir / "source.png"
        self.batch.mkdir(parents=True)
        Image.new("RGB", (80, 50), "blue").save(self.ref)
        self.notifier = Mock()
        self.qc = Mock()
        self.commands = []
        self.p = P2Autopilot(self.paths, qc_adapter=self.qc, notifier=self.notifier,
            batch_runner=self.batch_run, account_reader=lambda: {})
        self.addCleanup(self.p.close)

    def make_jobs(self, *ids):
        from PIL import Image

        jobs = []
        for uid in ids:
            unit = self.batch / uid
            unit.mkdir()
            (unit / "完整提示词.txt").write_text("这里是全量提示词", encoding="utf8")
            for i in range(1, 5):
                Image.new("RGB", (80, 50), (30 * i, 10, 20)).save(unit / f".flow_raw_初始_{i}.jpg")
            jobs.append({"unit": uid, "prompt_file": str(unit / "完整提示词.txt"),
                         "refs": [str(self.ref)], "wave": 1})
        write_json_atomic(self.batch / "jobs.json", {"jobs": jobs, "batch_id": self.batch.name})
        with patch("ext_collab.p2_pack_ingest.inspect_and_ingest_package", return_value={
            "ok": True, "units": [dict(j, unit_id=j["unit"], batch_id=self.batch.name,
            batch_dir=str(self.batch), jobs_file=str(self.batch/"jobs.json"),
            prompt_path=j["prompt_file"], source_ref=str(self.ref)) for j in jobs]}):
            self.p.ingest(source_path=self.batch)

    def batch_run(self, command, *args):
        self.commands.append(command)
        if command == "save-unit":
            row = self.batch / args[args.index("--unit") + 1]
            final = row / "初始.png"
            shutil.copy(args[args.index("--tool-png") + 1], final)
            write_json_atomic(row / "result.json", {"png": str(final), "png_sha256": sha256_file(final)})
        elif command == "contact":
            shutil.copy(self.ref, self.batch / "源与初图接触表.jpg")
        elif command == "finalize":
            jobs = read_json(self.batch / "jobs.json")["jobs"]
            classification = {}
            for job in jobs:
                uid = job["unit"]
                target = self.paths.delivery_dir / f"{uid}.png"
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(self.batch / uid / "初始.png", target)
                classification[uid] = {"batch": self.batch.name, "category": "审核通过",
                                       "formal_path": str(target), "sha256": sha256_file(target)}
            write_json_atomic(self.paths.work_dir / "当前制作审核分类.json", classification)
            write_json_atomic(self.batch / "finalize_receipt.json", {"ok": True})

    @staticmethod
    def review(uid, verdict):
        return {"unit_id": uid, "verdict": verdict, "recommended_index": 2,
                "candidates": [{"index": i, "score": 20+i, "reason": f"第{i}张候选画面的人物站位及视线与原片一致"}
                               for i in range(1, 5)], "summary_reason": "镜头构图和人数一致",
                "remedy_plan": {"keep_base_index": 2, "prompt_patch_en": "Move left"} if verdict == "REMEDY" else None}

    def test_pass_save_review_then_finalize(self):
        self.make_jobs("A", "B")
        self.qc.review.side_effect = lambda uid, **kw: self.review(uid, "PASS" if uid == "A" else "NEEDS_USER_REVIEW")
        self.p.tick()
        a = self.p.ledger_state()["units"]["A"]
        self.assertEqual(a["pick_index"], 2)
        self.assertEqual(Path(a["final_png_path"]).read_bytes()[:8], bytes.fromhex("89504e470d0a1a0a"))
        self.assertEqual(self.p.state()["human_review_queue"][0]["unit_id"], "B")
        self.assertTrue(Path(self.p.state()["human_review_queue"][0]["compare_sheet"]).is_file())
        self.notifier.notify_review.assert_called_once()
        self.p.decide_review("B", "pick", pick_index=4)
        self.assertEqual(self.p.ledger_state()["units"]["B"]["pick_index"], 4)
        self.assertEqual(self.commands, ["save-unit", "save-unit", "contact"])
        self.p.control({"action": "review_batch", "batch_id": self.batch.name, "approved": True,
                        "instruction": "逐镜对照完成，人数和动作均符合导演意图"})
        self.assertEqual(self.p.state()["batches"][self.batch.name]["status"], "FINALIZED")
        self.assertEqual(self.commands[-1], "finalize")
        with self.assertRaises(RuntimeError):
            self.p.decide_review("B", "pick", pick_index=4)

    def test_remedy_once_then_human_redraw_and_fresh_set(self):
        from PIL import Image

        self.make_jobs("A")
        self.qc.review.side_effect = lambda uid, **kw: self.review(uid, "REMEDY")
        self.p.tick()
        self.assertEqual(self.p.state()["units"][0]["keep_base_index"], 2)
        self.p.tick()
        self.qc.review.assert_called_once()
        redo = self.batch / "A" / "补救"
        redo.mkdir()
        for i in range(1, 5):
            Image.new("RGB", (32, 32), (0, 10*i, 30)).save(redo / f".flow_raw_补救_{i}.jpg")
        self.p.tick()
        self.assertEqual(len(self.p.state()["human_review_queue"]), 1)
        self.p.decide_review("A", "redraw", instruction="扩大景别", keep_base_index=1)
        self.p.tick()
        self.assertEqual(self.qc.review.call_count, 2)
        self.assertEqual(self.p.state()["units"][0]["remedy_count"], 2)

    def test_guard_stop_and_same_image_review(self):
        self.make_jobs("A", "B")
        state_path = self.batch / "_flow_work" / "flow_image_state.json"
        write_json_atomic(state_path, {"jobs": {"A": {"exit_code": 43}, "B": {"exit_code": 49}}})
        self.p.tick()
        self.assertTrue(self.p.state()["paused"])
        self.qc.review.assert_not_called()
        self.notifier.notify.assert_called_once()
        self.p.tick()
        self.notifier.notify.assert_called_once()
        self.p.control({"action": "resume"})
        self.qc.review.side_effect = lambda uid, **kw: self.review(uid, "PASS")
        self.p.tick()
        self.assertEqual([u["status"] for u in self.p.state()["units"]], ["STOPPED", "SAVED"])

    def test_review_rejects_changed_file(self):
        self.make_jobs("A")
        self.qc.review.return_value = self.review("A", "NEEDS_USER_REVIEW")
        self.p.tick()
        (self.batch / "A" / ".flow_raw_初始_1.jpg").write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "发生变化"):
            self.p.decide_review("A", "pick", pick_index=1)
        self.assertFalse(self.commands)

    def test_native_ingest_reference_and_idempotent_plan(self):
        uid = "镜头A"
        output = self.batch / uid
        output.mkdir()
        prompt = output / "完整提示词.txt"
        prompt.write_text("居中构图，人物侧面朝左", encoding="utf8")
        def manifest(**extra):
            write_json_atomic(self.batch / "jobs.json", {"batch_id": self.batch.name,
                "jobs": [{"unit": uid, "prompt_file": str(prompt), "refs": [str(self.ref)], **extra}]})
        manifest()
        self.assertEqual(self.p.ingest(source_path=self.batch)["waiting_reference"], [uid])
        self.assertEqual(self.p.state()["units"][0]["status"], "WAITING_REFERENCE")
        manifest(source_frame=str(self.ref))
        self.assertEqual(self.p.ingest(source_path=self.batch)["queued"], [])
        self.assertEqual(self.p.state()["units"][0]["status"], "WAITING_CANDIDATES")
        plan = read_json(self.paths.handoff_dir / "autopilot_plan.json")
        self.assertEqual(len(plan["intakes"]), 1)

    def test_worker_recovery_stops_interrupted_submission(self):
        self.make_jobs("A")
        with self.p._edit() as data:
            data["units"]["A"].update(status="QC_RUNNING", owner_pid=0)
        self.p._recover()
        row = self.p.state()["units"][0]
        self.assertEqual(row["status"], "STOPPED")
        self.assertEqual(row["interrupted_stage"], "QC_RUNNING")
        self.assertTrue(self.p.state()["paused"])
        self.qc.review.assert_not_called()
        self.notifier.notify.assert_called_once()

    def test_concurrent_decisions_claim_only_once(self):
        from concurrent.futures import ThreadPoolExecutor

        self.make_jobs("A")
        self.qc.review.return_value = self.review("A", "NEEDS_USER_REVIEW")
        self.p.tick()
        ready = threading.Barrier(2)
        def decide():
            ready.wait(timeout=3)
            try:
                self.p.decide_review("A", "pick", pick_index=2)
            except RuntimeError:
                return False
            return True
        with ThreadPoolExecutor(max_workers=2) as pool:
            answers = [pool.submit(decide), pool.submit(decide)]
            self.assertEqual(sorted(f.result(timeout=5) for f in answers), [False, True])
        self.assertEqual(self.commands.count("save-unit"), 1)

    def test_video_preflight_read_only(self):
        manager = Mock()
        manager.preflight.return_value = {"ready": False, "status": "cooldown", "next_ready_sec": 899}
        stub = P4VideoAutopilotStub(self.paths, daemon_manager=manager)
        row = {"flow_profile": "P", "flow_project_id": "Q", "p4_zero_upload_eligible": True}
        with patch("ext_collab.p2_asset_ledger.sync_episode_ledger", return_value={"units": {"A":row}}) as sync:
            result = stub.preflight("A", profile="P", project_id="Q")
        sync.assert_called_once_with(self.paths, write=False)
        self.assertFalse(result["eligible"])
        self.assertEqual(result["next_ready_sec"], 899)
