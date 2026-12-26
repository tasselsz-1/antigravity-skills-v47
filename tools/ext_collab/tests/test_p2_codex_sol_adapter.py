import json
import shutil
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[2]
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from ext_collab.adapters import codex_sol_adapter as qc


def valid_review():
    return {
        "unit_id": "U01", "verdict": "PASS", "recommended_index": 2, "overall_score": 29,
        "candidates": [
            {"index": i, "score": 29 if i == 2 else 22, "pros": ["色温准确"],
             "cons": [], "reason": "两人手部和站位与原图一致"} for i in range(1, 5)
        ],
        "summary_reason": "第二张人物与原片一致", "remedy_plan": None,
    }


class CodexSolFourWayReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "剧集 项目"
        self.project.mkdir()
        self.prompt = self.project / "完整提示词.txt"
        self.full_text = "第一行\n" + "角色服装和场景连续性。" * 400 + "\n末尾指令"
        self.prompt.write_text(self.full_text, encoding="utf-8-sig")
        self.images = [self.project / f"{i}.png" for i in range(6)]
        for path in self.images:
            path.touch()
        self.args = dict(project_dir=self.project, prompt_path=self.prompt,
                         ref_paths=self.images[:2], candidate_paths=self.images[2:],
                         characters=["甲", "乙"], expected_count=2)

    def test_schema_images_sandbox_and_full_prompt(self):
        calls = []
        def capture(payload):
            calls.append(payload)
            return valid_review()

        adapter = qc.CodexSolQcAdapter(runner=capture)
        self.assertEqual(adapter.review("U01", **self.args), valid_review())
        self.assertEqual(len(calls), 1)
        request = calls[0]
        self.assertEqual(request["model"], "gpt-6.2-sol")
        self.assertEqual(request["reasoning_effort"], "high")
        self.assertEqual(request["sandbox"], "read-only")
        self.assertEqual(request["config_overrides"], [])
        self.assertEqual(qc.OpenAiQcAdapter().model, "gpt-6.3-astra")
        self.assertEqual(request["add_dirs"], [str(self.project.resolve())])
        self.assertEqual(request["images"], [str(path.resolve()) for path in self.images])
        self.assertIn(self.full_text, request["prompt"])
        self.assertIn("精确人数：2", request["prompt"])
        self.assertIn('["甲", "乙"]', request["prompt"])
        schema = json.loads(Path(request["output_schema_file"]).read_text(encoding="utf-8"))
        self.assertEqual(set(schema["required"]), set(valid_review()))
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["candidates"]["maxItems"], 4)
        self.assertEqual(adapter.max_concurrency, 4)

    def test_strict_schema_unit_and_unique_candidate_identity(self):
        for mutate in (
            lambda doc: doc.update(unit_id="U02"),
            lambda doc: doc.update(overall_score=31),
            lambda doc: doc.update(recommended_index=True),
            lambda doc: doc.update(verdict="REMEDY"),
            lambda doc: doc.update(unknown="extra"),
            lambda doc: doc["candidates"].pop(),
            lambda doc: doc["candidates"][0].update(index=2),
            lambda doc: doc["candidates"][0].update(score=float("nan")),
            lambda doc: doc["candidates"][0].update(reason=" "),
        ):
            result = valid_review()
            mutate(result)
            with self.subTest(result=result), self.assertRaises(ValueError):
                qc.validate_review("U01", result)
        result = valid_review()
        result["verdict"] = "REMEDY"
        result["remedy_plan"] = {"mode": "local_edit", "keep_base_index": 2, "prompt_patch_en": "Correct sleeves."}
        result["candidates"].reverse()
        self.assertEqual(qc.validate_review("U01", result)["candidates"][0]["index"], 1)

    def test_prompt_secrets_rejected_and_model_output_redacted(self):
        self.prompt.write_text("token=sample_private_value", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "凭据"):
            qc.CodexSolQcAdapter(runner=lambda _: self.fail("unexpected call")).review("U01", **self.args)
        result = valid_review()
        result["summary_reason"] = "token=sample_private_value"
        self.assertNotIn("sample_private_value", qc.validate_review("U01", result)["summary_reason"])

    def test_no_attachment_outside_project(self):
        other = self.root / "outside.png"
        other.touch()
        args = {**self.args, "ref_paths": [other]}
        with self.assertRaisesRegex(ValueError, "超出项目"):
            qc.CodexSolQcAdapter(runner=lambda _: self.fail("unexpected call")).review("U01", **args)

    def test_concurrent_slot_limit_and_release_after_error(self):
        both_entered = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        active = peak = count = 0

        def run(_):
            nonlocal active, peak, count
            with lock:
                count += 1
                call = count
                active += 1
                peak = max(peak, active)
                if active == 2:
                    both_entered.set()
            try:
                if not release.wait(timeout=10):
                    raise RuntimeError("test release timeout")
                if call == 1:
                    raise ValueError("mock failure")
                return valid_review()
            finally:
                with lock:
                    active -= 1

        adapter = qc.CodexSolQcAdapter(runner=run, max_concurrency=2)
        with ThreadPoolExecutor(6) as pool:
            jobs = [pool.submit(adapter.review, "U01", **self.args) for _ in range(6)]
            try:
                self.assertTrue(both_entered.wait(timeout=10))
                self.assertEqual(count, 2)
            finally:
                release.set()
        self.assertEqual((count, peak), (6, 2))
        self.assertEqual(sum(isinstance(job.exception(), ValueError) for job in jobs), 1)
        for invalid in [True, 0, 9]:
            with self.assertRaises(ValueError):
                qc.CodexSolQcAdapter(max_concurrency=invalid)

    @unittest.skipUnless(shutil.which("node"), "node required for bridge contract test")
    def test_node_bridge_calls_core_export_without_starting_codex(self):
        script = self.root / "tools" / "ext_collab" / "adapters" / qc._BRIDGE.name
        script.parent.mkdir(parents=True)
        shutil.copyfile(qc._BRIDGE, script)
        core = self.root / ".agents" / "tools" / "codex-sol-mcp" / "core.mjs"
        core.parent.mkdir(parents=True)
        core.write_text(
            "export const resolveCodexExe = () => ({exe:'test.exe'});\n"
            "export function cancelJob() { throw Error('unexpected cancellation'); }\n"
            "export async function runCodex(options) {\n"
            "  if (!options.output_schema_file || !options.ephemeral) throw Error('bad options');\n"
            "  return {ok:true, status:'completed', final_json:" +
            json.dumps(valid_review(), ensure_ascii=False) + "};\n}\n",
            encoding="utf-8",
        )
        with patch.object(qc, "_BRIDGE", script):
            self.assertEqual(qc.CodexSolQcAdapter().review("U01", **self.args), valid_review())

    def test_openai_uses_existing_adapter_and_same_validation(self):
        with patch("ext_collab.adapters.openai_api_adapter.OpenAIApiAdapter") as adapter:
            adapter.return_value.run.return_value.json_blocks = [valid_review()]
            self.assertEqual(qc.OpenAiQcAdapter().review("U01", **self.args), valid_review())
            request = adapter.return_value.run.call_args.args[0]
            self.assertEqual(request.attachments, self.images)
            self.assertIn(self.full_text, request.prompt_text)
            adapter.return_value.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
