"""Local HTTP round trip with a fixture producer, mock QC and the real batch commands."""

import io
import json
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ext_collab.common import resolve_episode_paths, sha256_file
from ext_collab.ext_desk import Desk, create_desk_server


def jpeg(index):
    image = Image.new("RGB", (320, 180), (25 + index, 60, 90))
    ImageDraw.Draw(image).rectangle((30 + index, 25, 200, 155), fill=(250, 190, 20))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG")
    return buffer.getvalue()


class CandidateHandoffHTTPTest(unittest.TestCase):
    token = "local_fixture_token_0123456789ABCDEF"
    first = "segment_01_镜头01_首帧"
    second = "segment_02_镜头01_首帧"
    batch = "批次01"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_episode_paths(project_dir=root, episode="第01集")
        desk = Desk(self.paths, self.token)
        pilot = desk.p2.autopilot
        pilot.notifier = Mock()
        pilot.account_reader = lambda: {}
        pilot.interval_sec = 0.05
        self.review_counts = {}
        pilot.qc_adapter = Mock(review=self.review)
        self.server = create_desk_server(desk, port=0)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.03})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def request(self, route, body=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        kind = "application/zip" if isinstance(body, bytes) else "application/json"
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        try:
            connection.request("GET" if body is None else "POST", "/api/p2/" + route, data,
                               {"Content-Type": kind, "X-Desk-Token": self.token})
            response = connection.getresponse()
            payload = json.loads(response.read())
            self.assertLess(response.status, 300, payload)
            return payload
        finally:
            connection.close()

    def review(self, uid, **kwargs):
        count = self.review_counts.get(uid, 0) + 1
        self.review_counts[uid] = count
        reason = f"{uid} 的窗框位置、主体人数和服饰与测试原图及提示词一致"
        verdict = "PASS" if uid == self.first else ("REMEDY" if count <= 2 else "NEEDS_USER_REVIEW")
        plan = dict(keep_base_index=2, mode="local_edit", prompt_patch_en="Align the window frame.")
        return dict(unit_id=uid, verdict=verdict, recommended_index=2, overall_score=26,
                    summary_reason=reason, remedy_plan=plan if verdict == "REMEDY" else None,
                    candidates=[dict(index=i, score=26, pros=["构图"], cons=[], reason=reason)
                                for i in range(1, 5)])

    def package(self):
        jobs = [dict(unit_id=uid, prompt="Two actors stand near a window.", source_frame="refs/source.jpg",
                     refs=["refs/source.jpg"], exact_person_count=2, visible_characters=["甲", "乙"],
                     target_path=str(self.paths.delivery_dir / "分镜" / (uid + ".png")))
                for uid in (self.first, self.second)]
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as package:
            package.writestr("jobs.json", json.dumps(dict(batch_id=self.batch, wave=1, jobs=jobs)))
            package.writestr("refs/source.jpg", jpeg(0))
        return buffer.getvalue()

    def deliver(self, directory, round_number):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        names = []
        for i in range(1, 5):
            name = directory / f".flow_raw_{'补救' if round_number else '初始'}_{i}.jpg"
            temporary = name.with_suffix(".tmp")
            temporary.write_bytes(jpeg(round_number * 20 + i))
            temporary.replace(name)
            names.append(name)
        return names

    def wait_for(self, predicate):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            state = self.request("autopilot/state")
            self.assertFalse(state["paused"], state.get("error"))
            rows = {item["unit_id"]: item for item in state["units"]}
            if predicate(rows, state):
                return rows
            time.sleep(0.05)
        self.fail(f"等待超时 {[(uid, row['status']) for uid, row in rows.items()]}")

    def test_zip_pass_remedy_human_redraw_finalize(self):
        result = self.request("autopilot/ingest", self.package())
        self.assertEqual(result["queued_count"], 2)
        batch = self.paths.batches_dir / self.batch
        initial = self.deliver(batch / self.first, 0)
        self.deliver(batch / self.second, 0)
        rows = self.wait_for(lambda r, _: r[self.first]["status"] == "SAVED"
                             and r[self.second].get("redraw_request"))
        first_request = rows[self.second]["redraw_request"]
        self.deliver(first_request["candidate_dir"], 1)
        self.wait_for(lambda r, _: r[self.second]["status"] == "NEEDS_USER_REVIEW")
        self.request("review/decide", dict(unit_id=self.second, action="redraw",
                                          instruction="撤下底图，恢复画面留白。"))
        rows = self.wait_for(lambda r, _: r[self.second]["status"] == "WAITING_CANDIDATES")
        next_request = rows[self.second]["redraw_request"]
        self.assertNotEqual(first_request["candidate_dir"], next_request["candidate_dir"])
        selected = self.deliver(next_request["candidate_dir"], 2)
        self.wait_for(lambda r, _: r[self.second]["status"] == "NEEDS_USER_REVIEW")
        self.request("review/decide", dict(unit_id=self.second, action="pick", pick_index=3))
        self.wait_for(lambda _, s: s["batches"][self.batch]["status"] == "CONTACT_REVIEW")
        self.request("autopilot/control", dict(action="review_batch", batch_id=self.batch,
                                               approved=True, instruction="联系表构图及两镜衔接已核对。"))
        ledger = self.request("ledger")["units"]
        self.assertEqual(self.review_counts, {self.first: 1, self.second: 3})
        for uid, raw in [(self.first, initial[1]), (self.second, selected[2])]:
            with self.subTest(uid=uid):
                record = ledger[uid]
                self.assertEqual(record["status"], "FINALIZED")
                self.assertEqual(record["raw_candidate_sha256"], sha256_file(raw))
                self.assertEqual(record["final_png_sha256"], sha256_file(Path(record["final_png_path"])))
                self.assertFalse(record["p4_zero_upload_eligible"])
