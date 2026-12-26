import concurrent.futures
from contextlib import closing
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

TOOLS = Path(__file__).resolve().parents[2]
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from ext_collab.common import read_json, resolve_episode_paths, sha256_file, write_json_atomic
from ext_collab.p2_asset_ledger import PNG_HEADER, P2AssetLedger, convert_jpg_to_true_png, sync_episode_ledger


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {"GFLOW_DB_PATH": "off"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.paths = resolve_episode_paths(project_dir=self.tmp.name, episode="第01集")
        self.batch = self.paths.batches_dir / "批次01"
        self.flow = self.batch / "_flow_A_work"
        self.flow.mkdir(parents=True)
        self.uid = "segment_001_镜头01_首帧"
        self.raw = self.flow / "候选2.jpg"
        Image.new("RGB", (12, 8), (220, 18, 25)).save(self.raw)
        self.final = self.paths.delivery_dir / "分镜" / "首帧.png"
        convert_jpg_to_true_png(self.raw, self.final)
        self.ledger = P2AssetLedger(self.paths)
        self.pid = "project-1"
        self.mid = "00000000-0000-4000-8000-000000000007"

    def record(self, uid=None, **kwargs):
        values = dict(batch_id="批次01", wave=3, selected_source="Flow 候选", final_png_path=self.final,
                      raw_candidate_path=self.raw, flow_profile="one", flow_project_id=self.pid,
                      project_tiles_snapshot=80, selected_media_id=self.mid, p4_mode="I2V", pick_index=2)
        return self.ledger.record_unit_selection(uid or self.uid, **{**values, **kwargs})

    def write_scan_inputs(self, mode="I2V"):
        write_json_atomic(self.batch / "jobs.json", {"batch_id": "批次01", "wave": 3,
                          "jobs": [{"unit": self.uid, "target_path": str(self.final)}]})
        self.state = {"flow_project_id": self.pid, "flow_project_tiles": 80, "jobs": {
            self.uid: {"project_id": self.pid, "profile": "one", "selected_index": 2,
                       "candidates": [{"index": 2, "media_id": self.mid, "local_path": str(self.raw),
                                       "sha256": sha256_file(self.raw)}]}}}
        write_json_atomic(self.flow / "flow_image_state.json", self.state)
        write_json_atomic(self.paths.work_dir / "当前制作审核分类.json",
                          {self.uid: {"category": "审核通过", "batch": "批次01", "formal_path": str(self.final),
                                      "sha256": sha256_file(self.final)}})
        self.prompt = self.paths.delivery_dir / f"{self.paths.episode}_视频提示词.md"
        self.prompt.write_text(f"## segment_001\n模式 {mode}\n## segment_002\nR2V\n", encoding="utf-8")

    def test_true_png_and_scan_without_previous_ledger(self):
        self.write_scan_inputs()
        self.assertEqual(self.final.read_bytes()[:8], PNG_HEADER)
        row = sync_episode_ledger(self.paths)["units"][self.uid]
        self.assertEqual((row["status"], row["pick_index"], row["wave"]), ("FINALIZED", 2, 3))
        self.assertNotEqual(row["final_png_sha256"], row["raw_candidate_sha256"])
        self.assertTrue(all(row["p4_gates"].values()))
        self.assertTrue(row["p4_zero_upload_eligible"])
        self.assertEqual(read_json(self.ledger.path)["units"][self.uid], row)
        self.assertIn(self.mid, self.ledger.markdown_path.read_text(encoding="utf-8"))

    def test_tiles_stale_mode_and_unmatched_profile_block_reuse(self):
        self.write_scan_inputs("R2V")
        self.state.update(flow_project_tiles=243, stale_media_uuids={self.pid: [self.mid]})
        write_json_atomic(self.flow / "flow_image_state.json", self.state)
        row = sync_episode_ledger(self.paths, write=False)["units"][self.uid]
        self.assertFalse(self.ledger.path.exists())
        self.assertEqual(row["p4_gates"], dict(project=True, source=True, mode=False, tiles=False, media=False))

    def test_removed_mode_is_not_reused_from_previous_sync(self):
        self.write_scan_inputs()
        self.assertTrue(sync_episode_ledger(self.paths)["units"][self.uid]["p4_zero_upload_eligible"])
        self.prompt.unlink()
        row = sync_episode_ledger(self.paths, write=False)["units"][self.uid]
        self.assertFalse(row["p4_gates"]["mode"])

    def test_conflicting_flow_assignment_is_blocked_on_record(self):
        self.write_scan_inputs()
        self.assertFalse(self.record(flow_profile="other")["p4_zero_upload_eligible"])
        self.assertTrue(self.record()["p4_zero_upload_eligible"])

    def test_manual_or_composited_image_clears_media_identity(self):
        row = self.record(selected_source="手动改图")
        self.assertIsNone(row["selected_media_id"])
        self.assertFalse(row["p4_zero_upload_eligible"])
        Image.new("RGB", (12, 8), "green").save(self.final)
        row = self.record()
        self.assertEqual(row["selected_source"], "本地合成")
        self.assertIsNone(row["selected_media_id"])

    def test_readonly_database_confirms_account_project_and_media(self):
        db = Path(self.tmp.name) / "媒体 #.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE assets(profile_name TEXT, flow_project_id TEXT, flow_media_id TEXT, kind TEXT, status TEXT)")
            conn.execute("INSERT INTO assets VALUES(?,?,?,'image','ready')", ("other", self.pid, self.mid))
        self.ledger = P2AssetLedger(self.paths, gflow_db_path=db)
        self.assertFalse(self.record()["p4_zero_upload_eligible"])
        self.assertTrue(self.record(flow_profile="other")["p4_zero_upload_eligible"])

    def test_missing_or_replaced_source_fails_preflight(self):
        self.record()
        Image.new("RGB", (12, 8), "white").save(self.raw)
        row = sync_episode_ledger(self.paths, write=False)["units"][self.uid]
        self.assertFalse(row["p4_zero_upload_eligible"])
        self.assertIsNone(row["selected_media_id"])

    def test_caller_stale_evidence_survives_sync(self):
        self.assertFalse(self.record(stale_media_ids=[self.mid])["p4_zero_upload_eligible"])
        self.assertFalse(sync_episode_ledger(self.paths)["units"][self.uid]["p4_zero_upload_eligible"])

    def test_saved_status_requires_save_unit_hash(self):
        self.write_scan_inputs()
        (self.paths.work_dir / "当前制作审核分类.json").unlink()
        write_json_atomic(self.batch / self.uid / "result.json",
                          {"unit": self.uid, "png": str(self.final), "png_sha256": sha256_file(self.final)})
        self.assertEqual(sync_episode_ledger(self.paths)["units"][self.uid]["status"], "SAVED")
        Image.new("RGB", (12, 8), "green").save(self.final)
        row = sync_episode_ledger(self.paths)["units"][self.uid]
        self.assertEqual(row["status"], "NEEDS_USER_REVIEW")
        self.assertIsNone(row["selected_media_id"])

    def test_parallel_selections_do_not_lose_rows(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.record, [f"unit_{i}" for i in range(12)]))
        self.assertEqual(len(self.ledger.read()["units"]), 12)
        self.assertEqual(self.ledger.markdown_path.read_text(encoding="utf-8").count("| unit_"), 13)

    def test_non_png_and_missing_explicit_db(self):
        missing = Path(self.tmp.name) / "不存在.db"
        self.ledger = P2AssetLedger(self.paths, gflow_db_path=missing)
        self.assertTrue(self.record()["p4_zero_upload_eligible"])
        with self.assertRaisesRegex(ValueError, "真实 PNG"):
            self.record(final_png_path=self.raw)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
