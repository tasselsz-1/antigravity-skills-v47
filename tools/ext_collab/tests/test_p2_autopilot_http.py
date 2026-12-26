"""Real loopback routing with a stubbed worker; no provider or QQ traffic."""
import io
import json
import sys
import tempfile
import threading
import unittest
import zipfile
from contextlib import redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ext_collab import ext_bridge
from ext_collab.common import resolve_episode_paths
from ext_collab.ext_desk import Desk, create_desk_server


class P2AutopilotHTTPTest(unittest.TestCase):
    token = "test_only_0123456789ABCDEFGHIJKLMN"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_episode_paths(project_dir=root, episode="第01集")
        self.paths.work_dir.mkdir(parents=True)
        self.source = self.paths.batches_dir / "批次01"
        self.source.mkdir(parents=True)
        pilot_class = self.enterContext(patch("ext_collab.p2_autopilot.P2Autopilot"))
        self.enterContext(patch("ext_collab.p2_autopilot_planner.read_account_states", return_value={}))
        self.pilot = pilot_class.return_value
        self.pilot.state.return_value = {"accounts": {}, "human_review_queue": []}
        self.pilot.ledger_state.return_value = {"units": {}}
        self.pilot.ledger_sync.return_value = {"units": {}}
        self.pilot.ingest.return_value = {"ok": True, "accepted": 1}
        self.pilot.decide_review.return_value = {"ok": True}
        self.pilot.control.return_value = {"paused": True}
        self.server = create_desk_server(Desk(self.paths, self.token), port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server.server_close()

    def request(self, path, data=None, content_type="application/json", auth=True):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {"Content-Type": content_type}
        if auth:
            headers["X-Desk-Token"] = self.token
        try:
            if data is not None and not isinstance(data, bytes):
                data = json.dumps(data).encode()
            conn.request("GET" if data is None else "POST", "/api/p2/" + path, data, headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def test_http_entrypoint_starts_worker(self):
        self.assertEqual(self.request("ledger")[0], 200)
        self.pilot.start.assert_called_once_with()

    def test_read_only_http_entrypoint_keeps_worker_stopped(self):
        from unittest.mock import Mock

        readonly = Desk(self.paths, self.token)
        readonly.read_only = True
        readonly.p2.autopilot = Mock()
        with create_desk_server(readonly, port=0) as server:
            with patch("http.server.ThreadingHTTPServer.serve_forever"):
                server.serve_forever()
            readonly.p2.autopilot.start.assert_not_called()
        readonly.p2.autopilot.close.assert_called_once_with()

    def test_gets_and_mutations_require_token(self):
        for path, data in (("ledger", None), ("autopilot/state", None),
                           ("autopilot/ingest", {}), ("autopilot/control", {}),
                           ("ledger/sync", {}), ("review/decide", {})):
            with self.subTest(path=path):
                self.assertEqual(self.request(path, data, auth=False)[0], 403)
        self.pilot.ingest.assert_not_called()

    def test_json_ingest_and_path_guard(self):
        spec = {"one": [{"units": ["u1"]}]}
        status, _ = self.request("autopilot/ingest", {"source_path": str(self.source), "account_assignments": spec})
        self.assertEqual(status, 202)
        self.pilot.ingest.assert_called_once_with(source_path=self.source, account_assignments=spec)
        self.assertEqual(self.request("autopilot/ingest", {"source_path": ".."})[0], 403)
        self.pilot.ingest.assert_called_once()

    def test_raw_zip_and_form_data(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("jobs.json", "{}")
        payload = archive.getvalue()
        self.assertEqual(self.request("autopilot/ingest", payload, "application/zip")[0], 202)
        self.pilot.ingest.assert_called_with(zip_bytes=payload, zip_filename="package.zip")
        form = (b'--part123\r\nContent-Disposition: form-data; name="file"; filename="batch.zip"\r\n'
                b'Content-Type: application/zip\r\n\r\n' + payload + b'\r\n--part123--\r\n')
        self.assertEqual(self.request("autopilot/ingest", form, "multipart/form-data; boundary=part123")[0], 202)
        self.pilot.ingest.assert_called_with(zip_bytes=payload, zip_filename="batch.zip")
        with patch("ext_collab.ext_desk.MAX_PACKAGE_UPLOAD", 2):
            self.assertEqual(self.request("autopilot/ingest", payload, "application/zip")[0], 413)

    def test_review_state_and_ledger(self):
        self.assertEqual(self.request("autopilot/state")[0], 200)
        self.assertEqual(self.request("ledger")[1], {"units": {}})
        self.assertEqual(self.request("ledger/sync", {})[0], 200)
        self.assertEqual(self.request("autopilot/control", {"action": "pause"})[0], 200)
        self.assertEqual(self.request("review/decide", {"action": "pick", "unit_id": "S01", "pick_index": 3})[0], 200)
        self.pilot.decide_review.assert_called_once_with("S01", "pick", pick_index=3, instruction="", keep_base_index=None)

    def test_ingest_failure_is_structured(self):
        self.pilot.ingest.return_value = {"ok": False, "missing": ["ref.png"]}
        status, body = self.request("autopilot/ingest", {"source_path": str(self.source)})
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["details"]["missing"], ["ref.png"])

    def test_offline_cli_calls_ingest_without_starting_workers(self):
        self.assertEqual(self.request("ledger")[0], 200)
        self.pilot.start.reset_mock()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(ext_bridge.main(["p2-enqueue", "--episode-dir", str(self.paths.work_dir),
                             "--package-path", str(self.source), "--assignments-json",
                             '{"one":[{"units":["s1"]}]}']), 0)
        self.pilot.ingest.assert_called_once_with(source_path=str(self.source),
                                                 account_assignments={"one": [{"units": ["s1"]}]})
        self.pilot.start.assert_not_called()
