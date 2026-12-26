"""Regression fixtures for revision-scoped candidate delivery and batch selection."""
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ext_collab.common import read_json, sha256_file, write_json_atomic
from ext_collab.tests import test_p2_autopilot as fixtures


class RedrawRoundTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.TestP2Autopilot()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.fx.make_jobs("A")
        self.p = self.fx.p

    def row(self):
        return self.p.state()["units"][0]

    def start_remedy(self):
        self.fx.qc.review.return_value = self.fx.review("A", "REMEDY")
        self.p.tick()
        return self.row()["redraw_request"]

    def deliver(self, request):
        target = Path(request["candidate_dir"])
        target.mkdir(parents=True)
        for i, source in enumerate(self.row()["candidate_paths"], 1):
            shutil.copyfile(source, target / f".flow_raw_return_{i}.jpg")

    def test_only_current_round_and_current_prompt_are_reviewed(self):
        request = self.start_remedy()
        self.assertEqual(request["origin"], "auto_qc")
        self.assertEqual(sha256_file(Path(request["base_path"])), request["base_sha256"])
        self.assertIsNone(request["base_media_id"])
        self.assertIn("Move left", Path(request["prompt_path"]).read_text(encoding="utf8"))
        self.deliver(request)
        self.p.tick()
        self.assertEqual(self.row()["status"], "NEEDS_USER_REVIEW")
        self.assertEqual(self.fx.qc.review.call_args.kwargs["prompt_path"], Path(request["prompt_path"]))
        self.p.decide_review("A", "redraw", instruction="Widen the shot")
        newer = self.row()["redraw_request"]
        self.assertEqual(newer["revision"], 2)
        self.assertEqual(newer["origin"], "human")
        self.assertIsNone(newer["base_path"])
        self.assertNotIn("Move left", Path(newer["prompt_path"]).read_text(encoding="utf8"))
        self.assertIn("Widen the shot", Path(newer["prompt_path"]).read_text(encoding="utf8"))
        self.p.tick()
        self.assertEqual(self.fx.qc.review.call_count, 2)
        self.deliver(newer)
        self.p.tick()
        self.assertEqual(self.fx.qc.review.call_count, 3)
        self.assertEqual(self.row()["status"], "NEEDS_USER_REVIEW")

    def test_redraw_creation_checks_the_reviewed_base(self):
        self.fx.qc.review.return_value = self.fx.review("A", "NEEDS_USER_REVIEW")
        self.p.tick()
        Path(self.row()["candidate_paths"][1]).write_bytes(b"replacement")
        with self.assertRaisesRegex(ValueError, "发生变化"):
            self.p.decide_review("A", "redraw", keep_base_index=2, instruction="Repair posture")
        self.assertEqual(self.row()["status"], "NEEDS_USER_REVIEW")

    def test_changed_owner_and_stale_media_cannot_seed_a_bound_edit(self):
        batch = self.fx.batch
        state_file = batch / "_flow_work" / "flow_image_state.json"
        candidates = [dict(index=i, local_path=str(batch / "A" / f".flow_raw_初始_{i}.jpg"),
                           media_id=f"media-{i}") for i in range(1, 5)]
        doc = {"flow_profile": "profile-a", "flow_project_id": "project-a",
               "jobs": {"A": {"candidates": candidates}}}
        write_json_atomic(state_file, doc)
        self.fx.qc.review.return_value = self.fx.review("A", "NEEDS_USER_REVIEW")
        self.p.tick()
        doc["flow_profile"] = "another-owner"
        write_json_atomic(state_file, doc)
        with self.assertRaisesRegex(RuntimeError, "账号或项目"):
            self.p.decide_review("A", "redraw", keep_base_index=2)
        doc.update(flow_profile="profile-a", stale_media_uuids={"project-a": ["MEDIA-2"]})
        write_json_atomic(state_file, doc)
        self.p.decide_review("A", "redraw", keep_base_index=2)
        request = self.row()["redraw_request"]
        self.assertIsNone(request["base_media_id"])
        self.assertTrue(Path(request["base_path"]).is_file())

    def test_remedy_pick_uses_separate_receipt_and_summary(self):
        request = self.start_remedy()
        self.deliver(request)
        self.fx.qc.review.return_value = self.fx.review("A", "NEEDS_USER_REVIEW")
        self.p.tick()
        batch = self.fx.batch
        unit = batch / "A"
        redo = unit / "补救"
        initial = unit / "初始.png"
        shutil.copyfile(self.fx.ref, initial)
        initial_hash = sha256_file(initial)
        calls = []

        def batch_runner(command, *args):
            calls.append(command)
            if command == "remedy-prep":
                review = read_json(Path(args[args.index("--review-json") + 1]))
                self.assertIn("Move left", review["remedies"]["A"]["full_prompt"])
                write_json_atomic(batch / "remedy_jobs.json", [dict(unit="A", attempt="补救",
                                    output_dir=str(redo), prompt_file=request["prompt_path"])])
            elif command == "save-unit":
                job = read_json(Path(args[args.index("--jobs-file") + 1]))[0]
                self.assertEqual(job["attempt"], "补救")
                chosen = redo / "补救.png"
                shutil.copyfile(args[args.index("--tool-png") + 1], chosen)
                write_json_atomic(redo / "result.json", dict(unit="A", attempt="补救",
                                  png=str(chosen), png_sha256=sha256_file(chosen)))
            elif command == "contact":
                shutil.copyfile(initial, batch / "源_初始_补救接触表.jpg")
            else:
                decision = read_json(Path(args[args.index("--summary-json") + 1]))["units"]["A"]
                self.assertEqual(decision["chosen"], "补救")
                target = self.fx.paths.delivery_dir / "A.png"
                target.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(redo / "补救.png", target)
                write_json_atomic(self.fx.paths.work_dir / "当前制作审核分类.json", {"A": {
                    "batch": batch.name, "attempt": "补救", "category": "审核通过",
                    "formal_path": str(target), "sha256": sha256_file(target)}})
                write_json_atomic(batch / "finalize_receipt.json", {"ok": True})

        self.p.batch_runner = batch_runner
        self.p.decide_review("A", "pick", pick_index=3)
        self.assertEqual(self.row()["saved_attempt"], "补救")
        self.assertEqual(sha256_file(initial), initial_hash)
        self.p.control(dict(action="review_batch", approved=True,
                       instruction="逐镜核对角色表情、站位和画幅构图", batch_id=batch.name))
        self.assertEqual(calls, ["remedy-prep", "save-unit", "contact", "finalize"])
        self.assertEqual(self.p.ledger_state()["units"]["A"]["status"], "FINALIZED")
