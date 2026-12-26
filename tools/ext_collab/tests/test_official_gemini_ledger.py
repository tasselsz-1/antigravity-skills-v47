from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[3]
for import_root in (ROOT, ROOT / "tools"):
    if str(import_root) not in sys.path:
        sys.path.insert(0, str(import_root))

from ext_collab.adapters.gemini_api_adapter import GeminiApiAdapter
from ext_collab.official_gemini_ledger import (
    OfficialGeminiBudgetExceededError,
    append_official_gemini_usage,
    check_official_gemini_budget,
    estimate_usage_cost_usd,
    summarize_official_gemini_ledger,
)
from ext_collab.video_eye import VideoEyeClient
from scripts.gemini_video_analyze import analyze_single


class OfficialGeminiLedgerTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "official.jsonl"
        self.enterContext(patch.dict(os.environ, {
            "OFFICIAL_GEMINI_USAGE_LEDGER": str(self.path),
            "OFFICIAL_GEMINI_DAILY_BUDGET_USD": "10",
            "OFFICIAL_GEMINI_EPISODE_BUDGET_USD": "4",
            "OFFICIAL_GEMINI_BUDGET_OVERRIDE": "0",
        }))

    def rows(self):
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines()]

    def add_usage(self, *, episode="ep01", input_tokens=1_000_000):
        return append_official_gemini_usage(
            caller="fixture", model="gemini-4-neon", stage="L1", episode=episode,
            usage={"total_input_tokens": input_tokens},
        )

    @staticmethod
    def fake_client(output_tokens=500):
        client = Mock()
        client.interactions.create.return_value = SimpleNamespace(
            id="fake-interaction", status="completed", output_text="```json\n{\"ok\": true}\n```",
            usage=SimpleNamespace(
                total_input_tokens=1000, total_cached_tokens=950,
                total_output_tokens=output_tokens, total_thought_tokens=100,
                total_tokens=1100 + output_tokens,
            ),
        )
        return client

    @staticmethod
    def adapter_request(**metadata):
        return SimpleNamespace(
            task_id="ledger-test", stage="w2", model_hint=None, metadata=metadata,
            attachments=[], prompt_text="Test prompt", timeout_sec=10, on_submission=None,
            debug_dir=None, expected_json_blocks=1,
        )

    def test_prices_model_prefix_unknown_and_flex(self):
        tokens = dict(input_tokens=1_000_000, cached_tokens=500_000,
                      output_tokens=100_000, thought_tokens=50_000)
        for model, cost in (
            ("models/gemini-4-neon-revision", 3.825),
            ("gemini-4-hydrogen-revision", 1.9125),
            ("unknown", 3.825),
        ):
            with self.subTest(model=model):
                standard = estimate_usage_cost_usd(model, **tokens)
                flex = estimate_usage_cost_usd(model, **tokens, service_tier="flex")
                self.assertAlmostEqual(standard["cost_usd"], cost)
                self.assertAlmostEqual(flex["cost_usd"], cost / 2)
                self.assertEqual(flex["billed_output_tokens"], 150_000)
                self.assertEqual(flex["cache_hit_ratio"], 0.5)

    def test_appended_usage_does_not_double_bill_reported_thoughts(self):
        row = append_official_gemini_usage(
            caller="fixture", model="gemini-4-neon",
            usage={"total_input_tokens": 100, "total_output_tokens": 50,
                   "total_thought_tokens": 20, "total_tokens": 150},
        )
        self.assertEqual(row["usage"]["billed_output_tokens"], 50)
        self.assertEqual(row["cost_usd"], 0.00105)

    def test_daily_episode_override_and_unlimited(self):
        row = self.add_usage()
        with self.assertRaises(OfficialGeminiBudgetExceededError) as episode_error:
            check_official_gemini_budget(episode="ep01", daily_limit_usd=0, episode_limit_usd=3)
        self.assertEqual(episode_error.exception.scope, "episode")
        self.assertEqual(episode_error.exception.episode, "ep01")
        self.assertEqual(episode_error.exception.spent_usd, 3)
        self.assertEqual(episode_error.exception.limit_usd, 3)
        self.assertEqual(episode_error.exception.day_cst, row["day_cst"])
        with self.assertRaises(OfficialGeminiBudgetExceededError) as day_error:
            check_official_gemini_budget(episode="ep02", daily_limit_usd=3)
        self.assertEqual(day_error.exception.scope, "daily")
        self.assertTrue(check_official_gemini_budget(daily_limit_usd=3, override=True)["override"])
        with patch.dict(os.environ, {"OFFICIAL_GEMINI_BUDGET_OVERRIDE": "1"}):
            self.assertTrue(check_official_gemini_budget(daily_limit_usd=3)["override"])
        self.assertIsNone(check_official_gemini_budget(daily_limit_usd=-1)["daily_remaining_usd"])

    def test_recovered_interaction_is_charged_once(self):
        args = dict(
            caller="gemini_api_adapter", model="gemini-4-neon",
            usage={"total_input_tokens": 1000}, interaction_id="recovered-id",
        )
        self.assertEqual(append_official_gemini_usage(**args), append_official_gemini_usage(**args))
        self.assertEqual(len(self.rows()), 1)

    def test_beijing_day_boundary_keeps_prior_days_in_episode_budget(self):
        before_midnight = datetime(2026, 12, 5, 15, 59, 59, tzinfo=timezone.utc)
        after_midnight = before_midnight + timedelta(seconds=1)
        with patch("ext_collab.official_gemini_ledger.datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda tz: before_midnight.astimezone(tz)
            row = self.add_usage()
            self.assertEqual(row["day_cst"], "2026-12-05")
            clock.now.side_effect = lambda tz: after_midnight.astimezone(tz)
            budget = check_official_gemini_budget(episode="ep01")
            self.assertEqual(budget["daily_spent_usd"], 0)
            self.assertEqual(budget["episode_spent_usd"], 3)

    def test_cross_process_jsonl_appends(self):
        child = (
            "import sys; sys.path.insert(0, 'tools'); "
            "from ext_collab.official_gemini_ledger import append_official_gemini_usage; "
            "[append_official_gemini_usage(caller=sys.argv[1], model='gemini-4-neon', "
            "usage={'total_input_tokens': 100}, tag=str(i)) for i in range(20)]"
        )
        with ThreadPoolExecutor(max_workers=4) as workers:
            jobs = [
                workers.submit(
                    subprocess.run, [sys.executable, "-B", "-c", child, str(i)],
                    cwd=ROOT, check=True, timeout=30, capture_output=True,
                )
                for i in range(4)
            ]
            for job in jobs:
                job.result()
        self.assertEqual(len(self.rows()), 80)
        self.assertEqual(len({(row["caller"], row["tag"]) for row in self.rows()}), 80)

    def test_three_entry_points_and_local_video_eye_log(self):
        client = self.fake_client()
        local_path = self.path.with_name("video_eye_usage.jsonl")
        eye = VideoEyeClient(usage_log_path=local_path)
        with patch.object(eye, "_get_client", return_value=client):
            eye.analyze_segment("mock-uri", "video/mp4", "prompt", episode="ep01")
        adapter = GeminiApiAdapter(
            api_key="fake-test-key", client_factory=lambda *_: client,
            service_tier="flex", media_resolution="low",
        )
        adapter.run(self.adapter_request(episode="ep01"))
        analyze_single(client, ["https://www.youtube.com/watch?v=test"], "prompt", episode="ep01")

        rows = self.rows()
        self.assertEqual(
            [row["caller"] for row in rows],
            ["video_eye", "gemini_api_adapter", "gemini_video_analyze"],
        )
        self.assertEqual({row["episode"] for row in rows}, {"ep01"})
        self.assertEqual(rows[1]["fps"], 2)
        self.assertEqual(rows[1]["resolution"], "low")
        self.assertEqual(rows[1]["service_tier"], "flex")
        request_kwargs = [call.kwargs for call in client.interactions.create.call_args_list]
        self.assertNotIn("service_tier", request_kwargs[0])
        self.assertEqual(request_kwargs[1]["service_tier"], "flex")
        self.assertNotIn("service_tier", request_kwargs[2])
        self.assertEqual(json.loads(local_path.read_text(encoding="utf-8"))["episode"], "ep01")

    def test_entry_points_refuse_request_at_episode_limit(self):
        self.add_usage(input_tokens=2_000_000)
        client = self.fake_client()
        eye = VideoEyeClient()
        adapter = GeminiApiAdapter(api_key="fake-test-key", client_factory=lambda *_: client)
        with patch.object(eye, "_get_client", return_value=client):
            with self.assertRaises(OfficialGeminiBudgetExceededError):
                eye.analyze_segment("mock-uri", "video/mp4", "prompt", episode="ep01")
        clip = self.path.with_name("clip.mp4")
        clip.write_bytes(b"test")
        with patch.object(eye, "_upload_and_poll") as upload:
            with self.assertRaises(OfficialGeminiBudgetExceededError):
                eye.analyze_temp_video(clip, "prompt", episode="ep01")
            upload.assert_not_called()
        with self.assertRaises(OfficialGeminiBudgetExceededError):
            adapter.run(self.adapter_request(episode="ep01"))
        with self.assertRaises(OfficialGeminiBudgetExceededError):
            analyze_single(client, ["https://www.youtube.com/watch?v=test"], "prompt", episode="ep01")
        client.interactions.create.assert_not_called()

    def test_prefix_anchor_spend_blocks_followup(self):
        client = self.fake_client(output_tokens=1_000_000)
        adapter = GeminiApiAdapter(
            api_key="fake-test-key", client_factory=lambda *_: client, use_prefix_anchor=True,
            min_anchor_prefix_chars=4,
        )
        with self.assertRaises(OfficialGeminiBudgetExceededError):
            adapter.run(self.adapter_request(episode="ep01", cache_prefix_text="Shared instructions"))
        client.interactions.create.assert_called_once()
        self.assertEqual(self.rows()[0]["tag"], "prefix_anchor")

    def test_video_eye_budget_cli_filters_without_api_client(self):
        record = self.add_usage()
        self.add_usage(episode="ep02", input_tokens=100)
        completed = subprocess.run(
            [sys.executable, "-B", str(ROOT / "tools" / "ext_collab" / "ext_bridge.py"),
             "video-eye", "budget", "--day", record["day_cst"], "--episode", "ep01", "--ledger", str(self.path)],
            cwd=ROOT, check=True, capture_output=True, encoding="utf-8", timeout=30,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        summary = json.loads(completed.stdout)
        self.assertEqual(summary, summarize_official_gemini_ledger(day=record["day_cst"], episode="ep01"))
        self.assertEqual(summary["calls"], 1)
        self.assertEqual(summary["by_model"]["gemini-4-neon"]["total_input_tokens"], 1_000_000)
        self.assertEqual(summary["by_stage"]["L1"]["cost_usd"], 3)
        self.assertEqual(summary["by_caller"]["fixture"]["calls"], 1)
        self.assertEqual(summary["episode_remaining_usd"], 1)
