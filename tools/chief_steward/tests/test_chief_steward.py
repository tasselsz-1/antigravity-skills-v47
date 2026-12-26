"""Offline isolated unit tests for decoupled tools.chief_steward package."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import json
import os
from unittest.mock import patch
from pathlib import Path
import tempfile
import unittest

from tools.chief_steward import code_tree_bridge, memory_store, steward_cli
from tools.chief_steward.paths import resolve_paths


class TestChiefSteward(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.state_dir = self.tmp_root / "state"
        self.brain_dir = self.tmp_root / "brain"
        self.paths = resolve_paths(state_dir=self.state_dir, brain_dir=self.brain_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.paths.projects_json.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "meta": {"steward_name": "TEST", "dispatch_policy": "confirm_then_new_window"},
                    "projects": [
                        {
                            "id": "demo",
                            "name": "Demo",
                            "category": "production",
                            "priority": "P1",
                            "status": "active",
                            "stage": "init",
                            "progress_summary": "demo",
                            "code_tree_nodes": ["manju.governance.code_tree"],
                            "linked_windows": [],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_memory_cjk_recall_redlines_and_supersede(self) -> None:
        m1 = memory_store.add_memory(
            kind="redline",
            project_id="demo",
            title="禁止外站搬运",
            summary="签约动漫频道作品严禁外站免费搬运，违约金5万。",
            tags=["合同", "违约金"],
            importance=5,
            pin_core=True,
            paths=self.paths,
        )
        m2 = memory_store.add_memory(
            kind="decision",
            project_id="demo",
            title="旧口型策略",
            summary="先做英文口型同步测试。",
            tags=["口型", "海外"],
            importance=3,
            paths=self.paths,
        )
        m3 = memory_store.add_memory(
            kind="decision",
            project_id="demo",
            title="新口型策略",
            summary="先加英文字幕测YouTube，暂不攻英文口型同步。",
            tags=["口型", "海外"],
            importance=4,
            supersedes=m2["mem_id"],
            paths=self.paths,
        )
        self.assertNotEqual(m1["mem_id"], m3["mem_id"])

        # CJK 2-char query should hit the new decision only (superseded excluded) + mandatory redline
        res = memory_store.recall(query="口型", project_id="demo", top_k=3, budget_tokens=500, paths=self.paths)
        self.assertEqual([x["mem_id"] for x in res["redlines"]], [m1["mem_id"]])
        self.assertEqual([x["mem_id"] for x in res["matches"]], [m3["mem_id"]])
        self.assertLessEqual(res["used_tokens"], 500)

    def test_02_memory_secret_guard_and_core_cap(self) -> None:
        with self.assertRaises(ValueError):
            memory_store.add_memory(
                kind="fact",
                project_id="global",
                title="leak",
                summary="api_key=sk-1234567890abcdefghijklmnop",
                paths=self.paths,
            )

        # Filling core_memory beyond CORE_TOKEN_CAP must raise ValueError
        with self.assertRaises(ValueError):
            for i in range(15):
                memory_store.add_memory(
                    kind="redline",
                    project_id="global",
                    title=f"红线条目{i}",
                    summary="这是一段较长的核心红线约束文本用于验证热核记忆卡七百估算令牌上限保护机制生效。",
                    importance=5,
                    pin_core=True,
                    paths=self.paths,
                )

    def test_03_dispatch_requires_confirmed_flag(self) -> None:
        brief = self.tmp_root / "brief.txt"
        brief.write_text("do work", encoding="utf-8")
        rc = steward_cli.main(
            [
                "--state-dir",
                str(self.state_dir),
                "dispatch",
                "--project",
                "demo",
                "--title",
                "test",
                "--prompt-file",
                str(brief),
            ]
        )
        self.assertEqual(rc, 2)

    def test_04_code_tree_bridge_detects_unknown_and_reads_valid_nodes(self) -> None:
        rep_ok = code_tree_bridge.inspect_code_tree(
            self.paths,
            node_ids=["manju.governance.code_tree", "manju.governance.hooks_and_sop", "manju.governance.chief_steward"],
            run_lint=False,
        )
        self.assertTrue(rep_ok["available"])
        self.assertEqual(
            rep_ok["scoped_nodes"],
            ["manju.governance.code_tree", "manju.governance.hooks_and_sop", "manju.governance.chief_steward"],
        )
        self.assertEqual(rep_ok["unknown_nodes"], [])
        self.assertIn("ADR-0006", rep_ok["adrs"])

        rep_bad = code_tree_bridge.inspect_code_tree(
            self.paths,
            node_ids=["manju.does.not.exist"],
            run_lint=False,
        )
        self.assertFalse(rep_bad["ok"])
        self.assertEqual(rep_bad["unknown_nodes"], ["manju.does.not.exist"])
        ctx = code_tree_bridge.format_dispatch_context(rep_ok, "demo")
        self.assertIn("manju.governance.code_tree", ctx)

    def _cli(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(steward_cli.main(["--state-dir", str(self.state_dir), *args]), 0)
        return out.getvalue()

    def test_05_readonly_missing_stale_and_fresh(self):
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes())
                    for p in self.state_dir.rglob("*") if p.is_file()}

        for case in ("empty", "fresh", "stale", "missing"):
            if case == "fresh":
                memory_store.add_memory(kind="fact", title="口型", summary="初版",
                                        project_id="demo", paths=self.paths, pin_core=True)
            if case == "stale":
                f = self.paths.memories_jsonl
                f.write_text(f.read_text(encoding="utf-8").replace("初版", "新版"), encoding="utf-8")
                os.utime(f, (f.stat().st_mtime + 5,) * 2)
            if case == "missing":
                self.paths.memory_sqlite.rename(self.tmp_root / "offline.sqlite")
            before = snapshot()
            with patch.object(memory_store, "rebuild_index", side_effect=AssertionError):
                core = self._cli("mem-core")
                result = json.loads(self._cli("mem-search", "口型", "--project", "demo", "--json"))
            self.assertEqual(snapshot(), before)
            if case != "empty":
                expected = "初版" if case == "fresh" else "新版"
                self.assertIn(expected, core)
                self.assertIn(expected, result["rendered"])

    def test_06_first_hit_and_mandatory_overflow(self):
        for kind in ("fact", "redline"):
            memory_store.add_memory(kind=kind, title="口型", summary="检查同步",
                                    project_id="demo", paths=self.paths)
            args = ("mem-search", "口型", "--project", "demo", "--budget-tokens", "1")
            record = json.loads(self._cli(*args, "--json"))
            self.assertTrue(record["budget_exceeded"])
            self.assertIn("估算", record["estimate_note"])
            self.assertIn("budget_exceeded: true", self._cli(*args))
            self.assertTrue(record["redlines" if kind == "redline" else "matches"])
        self.assertFalse(json.loads(self._cli("mem-search", "--json"))["budget_exceeded"])

    def test_07_concurrent_append_only(self):
        args = steward_cli.build_parser().parse_args([
            "mail", "--from", "gpt_steward", "--to", "agy_steward",
            "--subject", "测试", "--body", "多行\n" * 1024, "--no-refresh"])
        with patch.object(steward_cli, "fetch_live_conversations", side_effect=AssertionError), \
                patch.object(steward_cli, "render_dashboard", side_effect=AssertionError), \
                patch("builtins.print"), ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(lambda _: steward_cli.cmd_mail(args, self.paths), range(12))), [0]*12)
        rows = [json.loads(line) for line in self.paths.mailbox_jsonl.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 12)
        self.assertEqual(len({r["msg_id"] for r in rows}), 12)
        self.assertTrue(all(r["body"] == args.body for r in rows))
        self.assertFalse(self.paths.dashboard_md.exists())


if __name__ == "__main__":
    unittest.main()
