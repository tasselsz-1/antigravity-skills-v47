import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ext_collab.common import resolve_episode_paths, write_json_atomic
from ext_collab import p2_pack_ingest as ingest


class PackageIngestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve()
        self.paths = resolve_episode_paths(project_dir=self.project, episode="第01集")
        self.ledger = self.enterContext(patch.object(ingest, "sync_episode_ledger", return_value={"units": {}}))

    def pack(self, files):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, data in files.items():
                archive.writestr(path, json.dumps(data, ensure_ascii=False) if isinstance(data, dict) else data)
        return out.getvalue()

    def simple(self, **job):
        return {
            "bundle/jobs.json": {"batch_id": "批次01", "jobs": [
                {"unit": "U1", "wave": 1, "prompt": "中文与 English", "refs": ["refs/a.png"], **job},
            ]},
            "bundle/refs/a.png": b"opaque reference; no rendering needed",
        }

    def test_portable_assignment_and_stable_reimport(self):
        data = self.pack(self.simple())
        groups = {"profile-1": [{"units": ["U1"], "project_id": "projectA", "work_dir": "work"}]}
        result = ingest.inspect_and_ingest_package(self.paths, zip_bytes=data, account_assignments=groups)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["package_type"], "standalone_jobs_pack")
        unit, = result["units"]
        self.assertEqual(Path(unit["prompt_path"]).read_text(encoding="utf-8"), "中文与 English")
        self.assertTrue(Path(unit["refs"][0]).is_file())
        self.assertTrue(Path(unit["refs"][0]).is_relative_to(self.paths.batches_dir))
        self.assertEqual(result["account_assignments"]["profile-1"][0]["work_dir"], str(self.project / "work"))
        rerun = ingest.inspect_and_ingest_package(self.paths, zip_bytes=data)
        self.assertTrue(rerun["ok"], rerun)
        overlap = self.simple()
        overlap["bundle/jobs.json"]["batch_id"] = "批次02"
        collision = ingest.inspect_and_ingest_package(self.paths, zip_bytes=self.pack(overlap))
        self.assertEqual(collision["errors"][0]["code"], "UNIT_ALREADY_IN_OTHER_BATCH")
        changed = ingest.inspect_and_ingest_package(self.paths, zip_bytes=self.pack(self.simple(prompt="changed")))
        self.assertEqual(changed["errors"][0]["code"], "BATCH_ALREADY_EXISTS")
        self.assertEqual(Path(unit["prompt_path"]).read_text(encoding="utf-8"), "中文与 English")

    def test_batch_sync_honors_real_completion_and_wave(self):
        jobs = self.paths.batches_dir / "批次01" / "jobs.json"
        write_json_atomic(jobs, {"wave": 2, "jobs": [
            {"unit_id": uid, "prompt": "x"} for uid in ("done", "next")
        ]})
        self.ledger.return_value = {"units": {"done": {"status": "SAVED"}}}
        res = ingest.inspect_and_ingest_package(self.paths, source_path=self.paths.work_dir,
                                                wave_filter=2, account_assignments={"p": [{"units": ["done", "next"]}]})
        self.ledger.assert_called_with(self.paths)
        self.assertEqual(res["package_type"], "existing_batches")
        self.assertEqual(res["skipped"], ["done"])
        self.assertEqual([u["unit_id"] for u in res["units"]], ["next"])
        self.assertEqual(res["account_assignments"], {"p": [{"units": ["next"]}]})

    def test_p1_runs_real_episode_planner_entry_and_validates_output(self):
        source = self.project / "incoming"
        write_json_atomic(source / "待生图帧清单.json", {"frames": [{"unit": "frame01", "prompt": "paint it"}]})
        def plan(argv, **kw):
            self.assertEqual(argv[3:], ["plan-batches", "--work-dir", str(self.paths.work_dir)])
            self.assertTrue((self.paths.work_dir / "待生图帧清单.json").is_file())
            write_json_atomic(self.paths.batches_dir / "批次01" / "jobs.json",
                              {"jobs": [{"unit": "frame01", "prompt": "paint it"}]})
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        with patch.object(ingest.subprocess, "run", side_effect=plan) as runner:
            res = ingest.inspect_and_ingest_package(self.paths, source_path=source)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["package_type"], "p1_full_pack")
        runner.assert_called_once()

    def test_failed_plan_stops_before_queue_and_sync(self):
        source = self.paths.work_dir
        write_json_atomic(source / "待生图帧清单.json", {"jobs": [{"unit": "X", "prompt": "x"}]})
        with patch.object(ingest.subprocess, "run", return_value=subprocess.CompletedProcess([], 43, b"", b"gate")) as plan:
            res = ingest.inspect_and_ingest_package(self.paths, source_path=source)
        plan.assert_called_once()
        self.assertFalse(res["ok"])
        self.assertEqual(res["errors"][0]["code"], "PLAN_BATCHES_FAILED")
        self.ledger.assert_not_called()

    def test_archive_names_size_and_extension_rejected_before_publish(self):
        for name in ("../escaped.png", "bundle/../escaped.png", "C:\\outside.jpg", "//machine/share/q.json",
                     "bundle/aux.txt", "bundle/jobs.json:stream.txt", "bundle/run.exe"):
            with self.subTest(name=name):
                data = self.pack({**self.simple(), name: b"bad"})
                self.assertFalse(ingest.inspect_and_ingest_package(self.paths, zip_bytes=data)["ok"])
        data = self.pack(self.simple())
        with patch.object(ingest, "MAX_EXPANDED_BYTES", 3):
            res = ingest.inspect_and_ingest_package(self.paths, zip_bytes=data)
            self.assertEqual(res["errors"][0]["code"], "ARCHIVE_TOO_LARGE")
        self.assertFalse(self.paths.batches_dir.exists())

    def test_missing_reference_and_invalid_schema(self):
        res = ingest.inspect_and_ingest_package(self.paths, zip_bytes=self.pack(self.simple(refs=["refs/missing.jpg"])))
        self.assertFalse(res["ok"])
        self.assertEqual(res["missing"], ["refs/missing.jpg"])
        for row in ({}, {"jobs": ["bad"]}, {"jobs": [{"unit": "../bad", "prompt": "x"}]}):
            with self.subTest(row=row):
                res = ingest.inspect_and_ingest_package(self.paths, zip_bytes=self.pack({
                    **self.simple(), "bundle/jobs.json": row,
                }))
                self.assertFalse(res["ok"])
        self.assertFalse(self.paths.batches_dir.exists())

    def test_reject_outside_project_wrong_episode_and_assignments(self):
        for fields in [{"target_path": str(self.project / "out.png")},
                       {"target_path": "分集/第02集/错误.png"}, {"output_dir": "../outside"},
                       {"source_frame": str(self.project / "not-in-upload.png")}]:
            with self.subTest(fields=fields):
                self.assertFalse(ingest.inspect_and_ingest_package(
                    self.paths, zip_bytes=self.pack(self.simple(**fields)))["ok"])
        for groups in ({"p": [{"units": ["missing"]}]}, {"p": [{"units": ["U1", "U1"]}]},
                       {"p": [{"units": ["U1"], "work_dir": "中间文件/在制工作区/第02集"}]},
                       {"p": [{"units": ["U1"], "token": "sensitive"}]}):
            with self.subTest(groups=groups):
                self.assertFalse(ingest.inspect_and_ingest_package(
                    self.paths, zip_bytes=self.pack(self.simple()), account_assignments=groups)["ok"])
        self.assertFalse(self.paths.batches_dir.exists())

    def test_uploaded_state_and_review_cannot_establish_provenance(self):
        data = {**self.simple(status="FINALIZED", selected_media_id="untrusted", flow_profile="other"),
                "bundle/当前制作审核分类.json": {"U1": {"status": "FINALIZED"}},
                "bundle/_flow_x_work/flow_image_state.json": {"units": {"U1": {"selected_media_id": "bad"}}},
                "bundle/U1/初始.png": b"untrusted receipt"}
        res = ingest.inspect_and_ingest_package(self.paths, zip_bytes=self.pack(data))
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["units"]), 1)
        self.assertNotIn("selected_media_id", res["units"][0])
        self.assertNotIn("flow_profile", res["units"][0])
        self.assertFalse(list(self.paths.work_dir.rglob("flow_image_state.json")))
        self.assertFalse(list(self.paths.work_dir.rglob("初始.png")))

    def test_only_source_frame_is_available_to_qc(self):
        res = ingest.inspect_and_ingest_package(
            self.paths, zip_bytes=self.pack(self.simple(refs=[], source_frame="refs/a.png")))
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["units"][0]["refs"], [res["units"][0]["source_ref"]])

    def test_stable_inbox_dispatch_once_and_rejection(self):
        calls = []
        def enqueue(**kwargs):
            calls.append(kwargs)
            return {"ok": True}
        watcher = ingest.InboxWatcher(self.paths, enqueue)
        path = watcher.directory / "item.jobpack.json"
        write_json_atomic(path, {"source_path": "incoming", "account_assignments": {"p": [{"units": ["U1"]}]}})
        self.assertEqual(watcher.scan_once(), [])
        self.assertEqual(watcher.scan_once(), [{"ok": True, "file": path.name}])
        self.assertEqual(watcher.scan_once(), [])
        self.assertEqual(calls, [{"source_path": str(self.project / "incoming"),
                                  "account_assignments": {"p": [{"units": ["U1"]}]}}])
        self.assertTrue((watcher.directory / "processed" / path.name).exists())
        write_json_atomic(path, {"unrelated": "unexpected"})
        watcher.scan_once()
        self.assertFalse(watcher.scan_once()[0]["ok"])
        self.assertTrue((watcher.directory / "rejected" / path.name).exists())
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
