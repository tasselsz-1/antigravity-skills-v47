import json
import sys
import tempfile
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ext_collab.common import resolve_episode_paths
from ext_collab.p2_notifier import P2Notifier, build_review_compare_sheet


class NotifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = self.root / "中间文件" / "在制工作区" / "第01集"
        self.work.mkdir(parents=True)
        self.paths = resolve_episode_paths(self.work)
        self.board = self.root / "board.jsonl"
        self.env = self.root / ".env"
        self.token = "fixture-notify-private"
        self.env.write_text(f"NOTIFY_TOKEN={self.token}\nNOTIFY_PORT=18766\n", encoding="utf-8")
        self.open = Mock()
        self.open.return_value = unittest.mock.MagicMock()
        self.notifier = P2Notifier(self.paths, env_path=self.env, opener=self.open, board_path=self.board)

    def test_compare_sheet_all_five_positions_and_source_preserved(self):
        files = []
        colors = ["#ff5555", "#aabbcc", "#f10000", "#00f100", "#0000f1"]
        for number, color in enumerate(colors):
            file = self.root / f"{number}.png"
            Image.new("RGB", (80, 100), color=color).save(file)
            files.append(file)
        original = [p.read_bytes() for p in files]
        out = build_review_compare_sheet(files[:1], files[1:], self.root / "review.png")
        self.assertTrue(out.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        with Image.open(out) as sheet:
            self.assertGreaterEqual(sheet.width, 3000)
            self.assertGreaterEqual(sheet.height, 2000)
            centers = [(530, 530), (1570, 530), (2610, 530), (1570, 1570), (2610, 1570)]
            self.assertEqual([sheet.getpixel(pos) for pos in centers],
                             [tuple(bytes.fromhex(color[1:])) for color in colors])
            self.assertEqual(sheet.getpixel((1058, 17)), (255, 215, 64))
        self.assertEqual(original, [p.read_bytes() for p in files])
        with self.assertRaises(ValueError):
            build_review_compare_sheet(files[:1], files[1:4], out)

    def test_review_posts_reasons_and_image_and_redacts_secret(self):
        img = self.root / "comparison.png"
        rows = [{"index": n, "score": 18 + n, "reason": f"单独理由{n} {self.token}"} for n in (3, 2, 4, 1)]
        for expected in (True, False):
            sent = self.notifier.notify_review("镜01", rows, image_path=img, recommended_index=3)
            self.assertEqual(expected, sent)
        self.open.assert_called_once()
        request = self.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:18766/notify")
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.get_header("X-notify-token"), self.token)
        self.assertEqual(self.open.call_args.kwargs, {"timeout": 5})
        payload = json.loads(request.data)
        self.assertEqual(payload["image_path"], str(img.resolve()))
        self.assertIn("推荐 #3", payload["text"])
        for n in range(1, 5):
            self.assertIn(f"单独理由{n}", payload["text"])
        self.assertNotIn(self.token, payload["text"])
        for path in (self.board, self.notifier.history_path):
            self.assertNotIn(self.token, path.read_text(encoding="utf-8"))
        event = json.loads(self.board.read_text(encoding="utf-8"))
        self.assertEqual(event["status"], "waiting")
        self.assertEqual(event["stage"], "P2")

    def test_missing_env_and_connection_refused_keep_history(self):
        self.env.unlink()
        self.assertTrue(self.notifier.notify("error", "需要人工检查"))
        self.open.assert_not_called()
        self.env.write_text("NOTIFY_TOKEN=fixture-bot", encoding="utf-8")
        self.open.side_effect = urllib.error.URLError("connection refused")
        self.assertTrue(self.notifier.notify("complete", "全集完工"))
        self.assertEqual(self.open.call_count, 1)
        history = json.loads(self.notifier.history_path.read_text(encoding="utf-8"))
        self.assertEqual([r["kind"] for r in history], ["error", "complete"])

    def test_concurrent_dedup_survives_new_instance(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.notifier.notify("breaker", "暂停当前账号"), range(8)))
        self.assertEqual(sum(results), 1)
        self.assertFalse(P2Notifier(self.paths, env_path=self.env, opener=self.open, board_path=self.board)
                         .notify("breaker", "暂停当前账号"))
        self.assertEqual(self.open.call_count, 1)
        self.assertEqual(len(self.board.read_text(encoding="utf-8").splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
