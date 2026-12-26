"""Skill-as-Code 统一治理引擎自动化回归测试（覆盖 C14-C22、四类边影响传导、低Token查询、CRUD对齐与成本对比）。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import yaml

from skillgov.code_tree import (
    analyze_scoped_impact,
    build_context_closure,
    compile_code_tree,
    load_code_tree,
)
from skillgov.compiler import compile_headers, format_query_text, query_skills
from skillgov.cost_eval import compare_ledgers, compute_real_cost, format_comparison_markdown
from skillgov.graph import SkillGraph
from skillgov.linter import run_governance_lint
from skillgov.loader import GLOBAL_CONFIG_ROOT, GOV_DIR, WORKSPACE_ROOT


def _snapshot_prod_files() -> dict[str, tuple[bool, int, bytes]]:
    targets = [
        WORKSPACE_ROOT / "tools" / "skillgov" / ".state" / "impact_receipts.json",
        GOV_DIR / ".compiled" / "skill_headers.json",
        GOV_DIR / ".compiled" / "adr_locks.json",
        GOV_DIR / ".compiled" / "code_tree.json",
    ]
    snap: dict[str, tuple[bool, int, bytes]] = {}
    for p in targets:
        if p.is_file():
            st = p.stat()
            snap[str(p)] = (True, st.st_mtime_ns, p.read_bytes())
        else:
            snap[str(p)] = (False, 0, b"")
    return snap


class TestSkillAsCodeGovernance(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # 绝不写生产 .compiled 或 impact_receipts.json，仅记录基线快照校验零污染
        cls._prod_snap_before = _snapshot_prod_files()
        cls.sg = SkillGraph()

    @classmethod
    def tearDownClass(cls) -> None:
        snap_after = _snapshot_prod_files()
        for k, before_val in cls._prod_snap_before.items():
            if snap_after.get(k) != before_val:
                raise AssertionError(f"运行 test_skillgov.py 污染了生产文件: {k}")

    def test_01_governance_lint_zero_errors(self) -> None:
        res = run_governance_lint(include_sop_lint=False)
        errors = [f for f in res["findings"] if f["severity"] == "ERROR"]
        self.assertTrue(res["ok"], f"C14-C22 存在 ERROR: {errors}")

    def test_02_golden_benchmarks(self) -> None:
        bench_fp = GOV_DIR / "benchmarks" / "routing_golden.yaml"
        bench = yaml.safe_load(bench_fp.read_text(encoding="utf-8"))

        for case in bench["query_cases"]:
            qres = query_skills(case["query"], budget_bytes=case["expect_max_bytes"])
            txt = format_query_text(qres, budget_bytes=case["expect_max_bytes"])
            self.assertLessEqual(
                len(txt.encode("utf-8")),
                case["expect_max_bytes"] + 160,
                f"query 输出超过预算: {case['query']}",
            )
            hit_ids = [t["id"] for t in qres["targets"]]
            self.assertTrue(
                any(x in hit_ids for x in case["expect_target_any"]),
                f"query={case['query']} 未命中预期目标 {case['expect_target_any']}, 实际={hit_ids}",
            )
            if case.get("expect_adr_any"):
                adr_ids = [a["id"] for a in qres["adr_alerts"]]
                self.assertTrue(
                    any(x in adr_ids for x in case["expect_adr_any"]),
                    f"query={case['query']} 未提示预期 ADR {case['expect_adr_any']}, 实际={adr_ids}",
                )

        for case in bench["impact_cases"]:
            ires = self.sg.impact(case["target"], change_type=case.get("change_type", "auto"))
            if case.get("expect_adrs"):
                got_adrs = [a["id"] for a in ires["hit_adrs"]]
                for aid in case["expect_adrs"]:
                    self.assertIn(aid, got_adrs, f"impact({case['target']}) 漏报 {aid}")
            if case.get("expect_hard_dep_any"):
                hard_ids = [x["skill"] for x in ires["must_sync_hard_dep"]]
                self.assertTrue(any(x in hard_ids for x in case["expect_hard_dep_any"]))
            if case.get("expect_flow_next_any"):
                flow_ids = [x["skill"] for x in ires["handoff_flow_next"]]
                self.assertTrue(any(x in flow_ids for x in case["expect_flow_next_any"]))
            if case.get("expect_flow_next_empty"):
                self.assertEqual(ires["handoff_flow_next"], [], "internal 模式未截断 flow_next 传导")

        for case in bench["remove_check_cases"]:
            rres = self.sg.remove_check(case["skill_id"])
            self.assertTrue(rres["ok"])
            self.assertEqual(rres["can_safely_remove"], case["expect_can_remove"])

    def test_03_c21_catches_handoff_mismatch(self) -> None:
        """反向测试：人为篡改上游输出产物导致与下游断供时，C21 必须精准阻断。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            gov = tmp / "governance"
            (gov / "decisions").mkdir(parents=True)
            (gov / "contracts").mkdir(parents=True)
            (gov / "policies.yaml").write_text("schema: 1\n", encoding="utf-8")
            (gov / "contracts" / "demo.yaml").write_text(
                "schema: 1\nhandoffs:\n  a_to_b:\n    from: a\n    to: b\n", encoding="utf-8"
            )
            (gov / "registry.yaml").write_text(
                """schema: 1
skills:
  - id: a
    scope: workspace
    path: .agents/skills/a
    domain: demo
    layer: L3
    status: active
    public_interface:
      summary: A
      inputs: []
      outputs: ["renamed_cuts.csv"]
      state_out: [S2]
    relations:
      flow_next:
        - target: b
          handoff_contract: governance/contracts/demo.yaml#a_to_b
          artifacts: ["cuts.csv"]
  - id: b
    scope: workspace
    path: .agents/skills/b
    domain: demo
    layer: L3
    status: active
    public_interface:
      summary: B
      inputs: ["cuts.csv"]
      outputs: []
      state_in: [S2]
    relations: {}
""",
                encoding="utf-8",
            )
            from skillgov.linter import LintFinding, _check_c21_edge_contract_alignment
            findings: list[LintFinding] = []
            _check_c21_edge_contract_alignment(findings, tmp, gov, tmp)
            self.assertTrue(any(f.code == "C21" and "cuts.csv" in f.message for f in findings))

    def test_04_cost_eval_proves_cache_miss_more_expensive(self) -> None:
        """验证星形缓存命中（95%）的 medium 方案 vs 缓存失效的 low 方案真实账单核算。"""
        with tempfile.TemporaryDirectory() as td:
            base_fp = Path(td) / "medium_star_cache.jsonl"
            cand_fp = Path(td) / "low_cache_miss.jsonl"
            # medium 命中 95% 缓存，思考+输出略多；low 丢缓存，输出更少但全价重算输入
            base_rows = [
                {"model": "gemini-4-neon", "input_tokens": 200000, "cached_tokens": 190000, "output_tokens": 2500, "thought_tokens": 4000}
                for _ in range(5)
            ]
            cand_rows = [
                {"model": "gemini-4-neon", "input_tokens": 200000, "cached_tokens": 0, "output_tokens": 2000, "thought_tokens": 500}
                for _ in range(5)
            ]
            base_fp.write_text("\n".join(json.dumps(r) for r in base_rows), encoding="utf-8")
            cand_fp.write_text("\n".join(json.dumps(r) for r in cand_rows), encoding="utf-8")
            cmp = compare_ledgers(base_fp, cand_fp)
            self.assertEqual(cmp["verdict"], "MORE_EXPENSIVE")
            self.assertGreater(cmp["delta_usd"], 0)
            self.assertAlmostEqual(cmp["baseline"]["cache_hit_ratio"], 0.95, places=2)
            md = format_comparison_markdown(cmp)
            self.assertIn("MORE_EXPENSIVE", md)

            single = compute_real_cost("gemini-4-neon", 100000, 95000, 1000, 2000)
            self.assertAlmostEqual(single["cache_hit_ratio"], 0.95, places=4)

    def test_05_dual_repo_isolation_conflict_fixture(self) -> None:
        """生产根与隔离根内容冲突夹具：证明 compile / read / skill_index / sop_route 100% 只读隔离副本。"""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            iso_ws = base / "iso_ws"
            iso_gl = base / "iso_gl"
            # 在隔离工作区创建与生产同名的 libtv-video-runner，但内容放隔离专属哨兵
            ws_sk = iso_ws / ".agents" / "skills" / "libtv-video-runner"
            ws_sk.mkdir(parents=True)
            (ws_sk / "SKILL.md").write_text(
                "---\nname: libtv-video-runner\ndescription: ISO_LIBTV_ONLY\n---\n"
                + ("# 前导占位\n" + ("iso_padding " * 60) + "\n\n")
                + "# ISO_LIBTV\n\n<!-- anchor: iso_sentinel -->\nISOLATED_SENTINEL_ONLY_9981\n"
                + ("sentinel_body " * 60) + "\n",
                encoding="utf-8",
            )
            # 在隔离全局根创建与生产同名的 kids-science-script，但内容放全局隔离哨兵
            gl_sk = iso_gl / "skills" / "kids-science-script"
            gl_sk.mkdir(parents=True)
            (gl_sk / "SKILL.md").write_text(
                "---\nname: kids-science-script\ndescription: ISO_KIDS_ONLY\n---\n# ISO_KIDS\n\nGLOBAL_ISOLATED_SENTINEL_7742\n",
                encoding="utf-8",
            )
            (iso_gl / "GEMINI.md").write_text("# ISO GEMINI\n", encoding="utf-8")
            (iso_ws / "AGENTS.md").write_text("# ISO AGENTS\n", encoding="utf-8")
            gov = iso_ws / "governance"
            (gov / "decisions").mkdir(parents=True)
            (gov / "contracts").mkdir(parents=True)
            (gov / "policies.yaml").write_text(
                "schema: 1\nconstitution_budgets:\n  global_gemini_md_max_lines: 60\n  workspace_agents_md_max_lines: 60\n",
                encoding="utf-8",
            )
            (gov / "registry.yaml").write_text(
                """schema: 1
skills:
  - id: libtv-video-runner
    scope: workspace
    path: .agents/skills/libtv-video-runner
    domain: media-runners
    layer: L3
    status: active
    public_interface:
      summary: ISO_LIBTV_ONLY
      inputs: []
      outputs: []
    relations: {}
  - id: kids-science-script
    scope: global
    path: global:kids-science-script
    domain: kids-science
    layer: L3
    status: active
    public_interface:
      summary: ISO_KIDS_ONLY
      inputs: []
      outputs: []
    relations: {}
""",
                encoding="utf-8",
            )
            env = dict(os.environ)
            env["AGY_WORKSPACE_ROOT"] = str(iso_ws)
            env["AGY_GLOBAL_CONFIG_ROOT"] = str(iso_gl)
            env["AGY_WORKSPACES"] = str(iso_ws)

            # 1. compile 写入隔离落点
            p_cp = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"),
                 "--workspace-root", str(iso_ws), "--global-root", str(iso_gl), "compile"],
                env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(p_cp.returncode, 0, p_cp.stderr or p_cp.stdout)
            self.assertTrue((iso_ws / "governance" / ".compiled" / "skill_headers.json").is_file())
            self.assertTrue((iso_ws / "tools" / ".skill_index" / "libtv-video-runner.json").is_file())
            hdrs = json.loads((iso_ws / "governance" / ".compiled" / "skill_headers.json").read_text(encoding="utf-8"))
            self.assertEqual(hdrs["skill_count"], 2)

            # 2. skill_index 与 skillctl read 只读隔离副本（含哨兵，不含生产内容）
            p_rd = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"),
                 "--workspace-root", str(iso_ws), "--global-root", str(iso_gl),
                 "read", "libtv-video-runner#iso_sentinel", "kids-science-script#01"],
                env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(p_rd.returncode, 0, p_rd.stderr or p_rd.stdout)
            self.assertIn("ISOLATED_SENTINEL_ONLY_9981", p_rd.stdout)
            self.assertIn("GLOBAL_ISOLATED_SENTINEL_7742", p_rd.stdout)
            self.assertNotIn("Wan 3.0", p_rd.stdout)

            # 3. 补齐 sop_route.py / skill_index.py route / sop_lint.py 全链路隔离验证
            iso_vr = iso_ws / ".agents" / "skills" / "video-recreation"
            iso_vr.mkdir(parents=True, exist_ok=True)
            (iso_vr / "SKILL.md").write_text(
                "---\nname: video-recreation\ndescription: ISO_VR_ONLY\n---\n# ISO_VR_SENTINEL_5512\n",
                encoding="utf-8",
            )
            (iso_vr / "index.yaml").write_text(
                """project: iso-demo
tasks:
  - id: iso.sentinel.task
    title: 隔离哨兵任务
    triggers: ["隔离哨兵口令"]
    cards:
      - libtv-video-runner/SKILL.md
""",
                encoding="utf-8",
            )
            sop_route_script = GLOBAL_CONFIG_ROOT / "tools" / "sop_route.py"
            if sop_route_script.is_file():
                p_sr = subprocess.run(
                    [sys.executable, "-B", str(sop_route_script), "隔离哨兵口令", "--json"],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                self.assertEqual(p_sr.returncode, 0, p_sr.stderr or p_sr.stdout)
                sr_data = json.loads(p_sr.stdout)
                self.assertEqual(sr_data.get("status"), "ok")
                self.assertEqual(sr_data.get("task_id"), "iso.sentinel.task")
                self.assertTrue(
                    all(str(iso_ws).lower() in str(c).lower() for c in sr_data.get("cards") or []),
                    f"sop_route 越界读到了非隔离卡: {sr_data}",
                )

                p_sir = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "tools" / "skill_index.py"), "route", "隔离哨兵口令"],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                self.assertEqual(p_sir.returncode, 0, p_sir.stderr or p_sir.stdout)
                self.assertIn("iso.sentinel.task", p_sir.stdout)
                self.assertIn("ISO_LIBTV", p_sir.stdout)
                self.assertNotIn("Wan 3.0", p_sir.stdout)

            # sop_lint 显式隔离根校验（不触碰生产 global_skills_dir）
            sop_lint_script = ROOT / ".agents" / "skills" / "video-recreation" / "scripts" / "sop_lint.py"
            if sop_lint_script.is_file():
                iso_sop = iso_vr / "sop"
                iso_sop.mkdir(parents=True, exist_ok=True)
                (iso_sop / "registry.yaml").write_text("schema_version: 1\nskills: []\n", encoding="utf-8")
                (iso_sop / "models.yaml").write_text("schema_version: 1\nmodels: {}\n", encoding="utf-8")
                (iso_sop / "facts.yaml").write_text("schema_version: 1\nstates: []\n", encoding="utf-8")
                (iso_sop / "deprecated.yaml").write_text("schema_version: 1\nbanned_terms: []\n", encoding="utf-8")
                (iso_sop / "channels.yaml").write_text("schema_version: 1\nchannels: {}\n", encoding="utf-8")
                p_sl = subprocess.run(
                    [
                        sys.executable, "-B", str(sop_lint_script),
                        "--workspace", str(iso_ws),
                        "--sop-dir", str(iso_sop),
                        "--global-skills-dir", str(iso_gl / "skills"),
                        "--json",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                # 只要不因生产路径报错且输出合法 JSON 且报告中不含生产根路径即证明隔离
                self.assertIn(p_sl.returncode, (0, 1), p_sl.stderr or p_sl.stdout)
                self.assertNotIn(str(Path(__file__).resolve().parents[3] / ".agents" / "skills" / "libtv-video-runner").lower(), p_sl.stdout.lower())

    def test_06_adr_dual_repo_rename_and_strict_check_failure(self) -> None:
        """双仓 ADR 改名新旧双路径检查 + 缺失对应 ADR 审批时 skillctl check --strict-adr 必返回非零。"""
        def _git(repo: Path, *args: str) -> None:
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            proc = subprocess.run(
                ["git", "-C", str(repo), *args],
                env=clean_env,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc.returncode, 0, f"git {args} failed: {proc.stderr or proc.stdout}")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            iso_ws = base / "ws"
            iso_gl = base / "gl"
            iso_ws.mkdir()
            iso_gl.mkdir()
            for repo in (iso_ws, iso_gl):
                _git(repo, "init")
                _git(repo, "config", "user.email", "test@example.com")
                _git(repo, "config", "user.name", "Test")

            (iso_ws / "AGENTS.md").write_text("# WS\n", encoding="utf-8")
            (iso_gl / "GEMINI.md").write_text("# GL\n", encoding="utf-8")
            (iso_ws / "tools").mkdir()
            (iso_ws / "tools" / "locked_ws.py").write_text("X = 1\n", encoding="utf-8")
            (iso_ws / "tools" / "other.py").write_text("Y = 1\n", encoding="utf-8")
            (iso_gl / "skills" / "locked_gl").mkdir(parents=True)
            (iso_gl / "skills" / "locked_gl" / "SKILL.md").write_text("---\nname: locked_gl\ndescription: g\n---\n# G\n", encoding="utf-8")

            gov = iso_ws / "governance"
            (gov / "decisions").mkdir(parents=True)
            (gov / "contracts").mkdir(parents=True)
            (gov / "policies.yaml").write_text(
                "schema: 1\nconstitution_budgets:\n  global_gemini_md_max_lines: 60\n  workspace_agents_md_max_lines: 60\n",
                encoding="utf-8",
            )
            (gov / "registry.yaml").write_text(
                """schema: 1
skills:
  - id: locked_gl
    scope: global
    path: global:locked_gl
    domain: demo
    layer: L3
    status: active
    public_interface:
      summary: g
      inputs: []
      outputs: []
    relations:
      policy_lock: [ADR-0001]
""",
                encoding="utf-8",
            )
            (gov / "decisions" / "ADR-0001-lock.yaml").write_text(
                """id: ADR-0001
title: "Lock ws and gl"
status: accepted
date: "2026-12-06"
domain: [demo]
rule_summary: "lock"
why: "test"
invariants: ["inv"]
locks:
  policy_keys: []
  files:
    - tools/locked_ws.py
    - global:skills/locked_gl/SKILL.md
do_not_change_unless: ["need new ADR"]
""",
                encoding="utf-8",
            )
            (gov / "decisions" / "ADR-0002-other.yaml").write_text(
                """id: ADR-0002
title: "Other lock"
status: accepted
date: "2026-12-06"
domain: [demo]
rule_summary: "other"
why: "test"
invariants: ["inv"]
locks:
  policy_keys: []
  files:
    - tools/other.py
do_not_change_unless: ["need new ADR"]
""",
                encoding="utf-8",
            )
            compile_headers(workspace=iso_ws, gov_dir=gov, global_root=iso_gl, rebuild_chunks=True)
            _git(iso_ws, "add", ".")
            _git(iso_ws, "commit", "-m", "init ws")
            _git(iso_gl, "add", ".")
            _git(iso_gl, "commit", "-m", "init gl")

            # A. 重命名工作区锁文件（已暂存 git mv）-> 不带 --staged 的默认 skillctl check --strict-adr 也必须捕获返回非零！
            _git(iso_ws, "mv", "tools/locked_ws.py", "tools/moved_ws.py")
            p_fail_default = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"),
                 "--workspace-root", str(iso_ws), "--global-root", str(iso_gl),
                 "check", "--strict-adr", "--no-sop", "--no-tests"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(
                p_fail_default.returncode, 0,
                f"已暂存 git mv 在默认 --strict-adr（不带 --staged）下被漏检:\n{p_fail_default.stdout}",
            )
            self.assertIn("ADR-0001", p_fail_default.stdout)

            p_fail = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"),
                 "--workspace-root", str(iso_ws), "--global-root", str(iso_gl),
                 "check", "--staged", "--strict-adr", "--no-sop", "--no-tests"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(p_fail.returncode, 0, f"缺少 ADR-0001 审批却返回 0:\n{p_fail.stdout}")
            self.assertIn("ADR-0001", p_fail.stdout)

            # B. 混入无关的 ADR-0002 改动，或仅给原 ADR-0001 加注释自审 -> 一律不可绕过！
            p_other = gov / "decisions" / "ADR-0002-other.yaml"
            p_other.write_text(p_other.read_text(encoding="utf-8") + "# touched\n", encoding="utf-8")
            p_adr1 = gov / "decisions" / "ADR-0001-lock.yaml"
            orig_adr1_text = p_adr1.read_text(encoding="utf-8")
            p_adr1.write_text(orig_adr1_text + "# blank comment self-approval attempt\n", encoding="utf-8")
            _git(iso_ws, "add", str(p_other), str(p_adr1))
            p_still_fail = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"),
                 "--workspace-root", str(iso_ws), "--global-root", str(iso_gl),
                 "adr", "check", "--staged", "--strict", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(p_still_fail.returncode, 0, "给原 ADR-0001 加注释或改无关 ADR 绝不应放行")
            payload = json.loads(p_still_fail.stdout)
            self.assertEqual(len(payload["unapproved_hits"]), 1)
            self.assertIn("old_path:tools/locked_ws.py", payload["unapproved_hits"][0]["matched_paths"])

            # B2. 试图删空 ADR-0001 的 locks.files 或直接删除 ADR-0001.yaml -> 一律阻断！
            p_adr1.write_text(orig_adr1_text.replace("    - tools/locked_ws.py\n", ""), encoding="utf-8")
            _git(iso_ws, "add", str(p_adr1))
            p_gut = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"),
                 "--workspace-root", str(iso_ws), "--global-root", str(iso_gl),
                 "check", "--strict-adr", "--no-sop", "--no-tests"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(p_gut.returncode, 0, "删空 ADR-0001 locks.files 绝不应绕过 --strict-adr")

            _git(iso_ws, "rm", "-f", "governance/decisions/ADR-0001-lock.yaml")
            p_del = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"),
                 "--workspace-root", str(iso_ws), "--global-root", str(iso_gl),
                 "check", "--strict-adr", "--no-sop", "--no-tests"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(p_del.returncode, 0, "直接删除 ADR-0001.yaml 绝不应绕过 --strict-adr")

            # 恢复原 ADR-0001 文件供后续测试
            p_adr1.write_text(orig_adr1_text, encoding="utf-8")
            _git(iso_ws, "add", str(p_adr1))

            # C. 全局仓改动锁文件同样会被双仓审计捕获
            (iso_gl / "skills" / "locked_gl" / "SKILL.md").write_text("---\nname: locked_gl\ndescription: changed\n---\n# G2\n", encoding="utf-8")
            _git(iso_gl, "add", ".")
            p_both = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"),
                 "--workspace-root", str(iso_ws), "--global-root", str(iso_gl),
                 "adr", "check", "--staged", "--strict", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(p_both.returncode, 0)
            payload2 = json.loads(p_both.stdout)
            repos_hit = {h["repo"] for h in payload2["unapproved_hits"]}
            self.assertEqual(repos_hit, {"workspace", "global"})

            # D1. 新增 status: proposed 的 supersedes: ADR-0001 草稿 -> 必须阻断！
            p_adr3 = gov / "decisions" / "ADR-0003-approve.yaml"
            p_adr3.write_text(
                """id: ADR-0003
title: "Supersede ADR-0001"
status: proposed
date: "2026-12-06"
domain: [demo]
rule_summary: "approve"
why: "draft"
invariants: ["inv"]
locks:
  policy_keys: []
  files: []
do_not_change_unless: ["n/a"]
supersedes: ADR-0001
""",
                encoding="utf-8",
            )
            _git(iso_ws, "add", "governance/decisions/ADR-0003-approve.yaml")
            p_proposed = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"),
                 "--workspace-root", str(iso_ws), "--global-root", str(iso_gl),
                 "adr", "check", "--staged", "--strict"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(p_proposed.returncode, 0, "status: proposed 草稿绝不应放行 ADR-0001 锁！")

            # D2. 仅当 ADR-0003 正式转为 status: accepted 且 supersedes: ADR-0001 时，strict 检查才通过
            p_adr3.write_text(p_adr3.read_text(encoding="utf-8").replace("status: proposed", "status: accepted"), encoding="utf-8")
            _git(iso_ws, "add", "governance/decisions/ADR-0003-approve.yaml")
            p_ok = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"),
                 "--workspace-root", str(iso_ws), "--global-root", str(iso_gl),
                 "adr", "check", "--staged", "--strict"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(p_ok.returncode, 0, f"携带 accepted supersedes ADR-0001 应通过: {p_ok.stdout}\n{p_ok.stderr}")

    def test_07_manju_code_tree_closures_pagination_and_scoped_impact(self) -> None:
        """代码树 3 大高价值闭包、零字节丢失翻页、域防串台、运行态陈旧告警与作用域影响分析。"""
        # 1. 校验生产编译出的 code_tree.json 零悬空路径、零缺失锚点、零未解析动态边、全符号可定位
        tree_data = load_code_tree(workspace=WORKSPACE_ROOT, gov_dir=GOV_DIR, global_root=GLOBAL_CONFIG_ROOT)
        self.assertEqual(tree_data.get("missing_files"), [], f"存在悬空路径: {tree_data.get('missing_files')}")
        self.assertEqual(tree_data.get("missing_anchors"), [], f"存在缺失锚点: {tree_data.get('missing_anchors')}")
        self.assertEqual(tree_data.get("unresolved_dynamic_edges"), [], "存在未解析动态边")
        for pname, pspec in (tree_data.get("scoped_params") or {}).items():
            not_found = [s for s in pspec.get("tracked_symbols") or [] if not s.get("symbol_found")]
            self.assertEqual(not_found, [], f"scoped_param {pname} 存在未命中符号: {not_found}")

        # 2. 三大高价值闭包 + 翻页零字节/零项丢失验证
        for q, exp_dom, exp_node in (
            ("libtv 上传", "libtv", "manju.executors.libtv.upload"),
            ("少儿漫剧 剧本审计", "kids_anime", "manju.kids_anime.s1_script"),
            ("漫剧前期 0agy 视频拆片", "remake_0agy", "manju.0agy.vision_qc"),
        ):
            p1 = build_context_closure(q, page=1, budget_bytes=4096)
            self.assertEqual(p1["status"], "ok")
            self.assertEqual(p1["locked_domains"], [exp_dom])
            self.assertIn(exp_node, p1["matched_nodes"])
            self.assertGreater(len(p1["must_read"]), 0)
            # 逐页收集正文，断言所有必读项编号 100% 出现且无静默截断
            all_pages_text = [p1["rendered_text"]]
            for pg in range(2, p1["total_pages"] + 1):
                pk = build_context_closure(q, page=pg, budget_bytes=4096)
                self.assertEqual(pk["page"], pg)
                all_pages_text.append(pk["rendered_text"])
            joined = "\n".join(all_pages_text)
            for item in p1["must_read"]:
                self.assertIn(item["path"], joined, f"闭包 {q!r} 翻页丢失必读项 {item['path']}")
            # 越界页码告警
            p_oob = build_context_closure(q, page=999, budget_bytes=4096)
            self.assertTrue(any(w.get("code") == "PAGE_OUT_OF_RANGE" for w in p_oob["warnings"]))

        # S6 闭包必带 S5->S6 交接契约与 ADR-0004
        s6_ctx = build_context_closure("anime s6 colab", page=1, budget_bytes=12288)
        self.assertEqual(s6_ctx["status"], "ok")
        self.assertIn("manju.kids_anime.s6_colab_h3", s6_ctx["matched_nodes"])
        self.assertIn("ADR-0004", s6_ctx["rendered_text"])
        self.assertTrue(any(it["kind"] == "handoff_contract" for it in s6_ctx["must_read"]))

        # 3. 反向防串台与歧义拦截
        amb = build_context_closure("上传")
        self.assertEqual(amb["status"], "ambiguous")
        amb_doms = {a["domain"] for a in amb["ambiguities"]}
        self.assertTrue({"libtv", "kids_anime"}.issubset(amb_doms))

        ctx_0agy = build_context_closure("0agy 第一棒")
        self.assertEqual(ctx_0agy["status"], "ok")
        self.assertEqual(ctx_0agy["locked_domains"], ["remake_0agy"])
        self.assertFalse(any(nid.startswith("manju.remake.") for nid in ctx_0agy["matched_nodes"]))

        amb_excl = build_context_closure("0agy 复刻主链")
        self.assertEqual(amb_excl["status"], "ambiguous")

        for false_word in ("workflow", "score", "address"):
            nf = build_context_closure(false_word)
            self.assertEqual(nf["status"], "not_found", f"短词子串 {false_word!r} 发生了误锁: {nf}")

        # 4. 作用域参数与 Class.method 影响分析（不污染生产回执）
        imp_ratio = analyze_scoped_impact("libtv.settings.ratio")
        self.assertEqual(imp_ratio["kind"], "scoped_param")
        self.assertTrue(any("test_libtv_request_and_billing.py" in c for c in imp_ratio["required_tests"]))

        imp_sym = analyze_scoped_impact("tools/libtv_mcp/libtv_client.py:LibTVClient.generate_video")
        self.assertEqual(imp_sym["kind"], "file_symbol")
        self.assertTrue(any(r["file"] == "tools/libtv_mcp/libtv_client.py" for r in imp_sym["symbol_references"]))

        imp_global = analyze_scoped_impact("global:hooks/step_and_role_gate.py:main")
        self.assertFalse(any("unittest global:" in c for c in imp_global["required_tests"]))

        # 5. 隔离夹具验证：修改 SKILL.md 后不重编必报 STALE_FINGERPRINT + GLOBAL_ROOT_MISSING + UNRESOLVED_DYNAMIC_EDGES
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            iso_ws = base / "ws"
            iso_gl = base / "gl"
            sk_dir = iso_ws / ".agents" / "skills" / "demo-skill"
            sk_dir.mkdir(parents=True)
            sk_md = sk_dir / "SKILL.md"
            sk_md.write_text("---\nname: demo-skill\ndescription: demo\n---\n# Demo\n<!-- anchor: core -->\nBody\n", encoding="utf-8")
            (iso_ws / "demo.py").write_text("def run_demo():\n    return 1\n", encoding="utf-8")
            (iso_gl / "skills").mkdir(parents=True)
            gov = iso_ws / "governance"
            (gov / "decisions").mkdir(parents=True)
            (gov / "contracts").mkdir(parents=True)
            (gov / "policies.yaml").write_text("schema: 1\n", encoding="utf-8")
            (gov / "registry.yaml").write_text(
                """schema: 1
skills:
  - id: demo-skill
    scope: workspace
    path: .agents/skills/demo-skill
    domain: demo
    layer: L3
    status: active
    public_interface:
      summary: demo
      inputs: []
      outputs: []
    relations: {}
""",
                encoding="utf-8",
            )
            (gov / "manju_tree.yaml").write_text(
                """schema: 1
tree_id: manju
title: Demo Tree
pillars:
  - id: 00_demo
    title: Demo
    summary: Demo
domains:
  - id: demo
    pillar: 00_demo
    title: Demo
    keywords: ["demo"]
scoped_params:
  demo.flag:
    title: Demo flag
    domain: demo
    owner_nodes: [manju.demo.node]
    tracked_symbols:
      - demo.py:run_demo
    tests: []
nodes:
  - id: manju.demo.node
    pillar: 00_demo
    domain: demo
    title: Demo Node
    status: active
    aliases: ["demo"]
    skills: [demo-skill]
    doc_anchors: [demo-skill#core]
    entries: [demo.py]
    dynamic_edges:
      - src: demo.py
        dst: missing_ghost_script.ps1
        kind: powershell
        note: intentional broken edge
""",
                encoding="utf-8",
            )
            compile_headers(workspace=iso_ws, gov_dir=gov, global_root=iso_gl, rebuild_chunks=True)
            ct_iso = compile_code_tree(workspace=iso_ws, gov_dir=gov, global_root=iso_gl)
            self.assertEqual(len(ct_iso["unresolved_dynamic_edges"]), 1)

            # 修改 SKILL.md 但不重编 -> context 与 impact 都必须报 STALE_FINGERPRINT 与 UNRESOLVED_DYNAMIC_EDGES
            sk_md.write_text(sk_md.read_text(encoding="utf-8") + "\n# Edited without recompile\n", encoding="utf-8")
            ctx_stale = build_context_closure("demo", workspace=iso_ws, gov_dir=gov, global_root=iso_gl)
            codes_ctx = {w.get("code") for w in ctx_stale["warnings"]}
            self.assertIn("STALE_FINGERPRINT", codes_ctx)
            self.assertIn("UNRESOLVED_DYNAMIC_EDGES", codes_ctx)

            imp_stale = analyze_scoped_impact("demo.flag", workspace=iso_ws, gov_dir=gov, global_root=iso_gl)
            codes_imp = {w.get("code") for w in imp_stale["warnings"]}
            self.assertIn("STALE_FINGERPRINT", codes_imp)
            self.assertIn("UNRESOLVED_DYNAMIC_EDGES", codes_imp)

            # 全局根缺失 -> 必须报 GLOBAL_ROOT_MISSING
            ctx_nogl = build_context_closure("demo", workspace=iso_ws, gov_dir=gov, global_root=base / "missing_gl")
            self.assertTrue(any(w.get("code") == "GLOBAL_ROOT_MISSING" for w in ctx_nogl["warnings"]))

    def test_10_multi_chunk_workflow_anchors_and_readonly_cache_fallback(self) -> None:
        """多步骤流程锚点须返回含收尾命令的完整步骤，且只读旧缓存不得导致自定义全局根 context 崩溃。"""
        p_fix = subprocess.run(
            [sys.executable, "-B", str(ROOT / "tools" / "skill_index.py"), "read", "video-recreation-fix#surgery_5step"],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(p_fix.returncode, 0, p_fix.stderr or p_fix.stdout)
        self.assertIn("步骤 1", p_fix.stdout)
        self.assertIn("步骤 5", p_fix.stdout)
        self.assertIn("batch_ops.py finalize", p_fix.stdout)
        self.assertIn("batch_ops.py organize", p_fix.stdout)

        p_p4b = subprocess.run(
            [sys.executable, "-B", str(ROOT / "tools" / "skill_index.py"), "read", "video-recreation-p4#p4b_verify_seal"],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(p_p4b.returncode, 0, p_p4b.stderr or p_p4b.stdout)
        self.assertIn("phase4-verify-master", p_p4b.stdout)
        self.assertIn("phase4-confirm-master", p_p4b.stdout)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            iso_ws = base / "ws"
            iso_gl = base / "gl"
            (iso_ws / "tools" / ".skill_index").mkdir(parents=True)
            (iso_ws / ".agents" / "skills").mkdir(parents=True)
            (iso_ws / "governance" / "decisions").mkdir(parents=True)
            (iso_ws / "governance" / "contracts").mkdir(parents=True)
            (iso_ws / "AGENTS.md").write_text("# WS\n", encoding="utf-8")
            (iso_gl / "skills" / "kids-science-script").mkdir(parents=True)
            (iso_gl / "GEMINI.md").write_text("# GL\n", encoding="utf-8")
            (iso_gl / "skills" / "kids-science-script" / "SKILL.md").write_text(
                "---\nname: kids-science-script\ndescription: 剧本审计测试\n---\n\n"
                "## 剧本审计\n<!-- anchor: audit -->\nCUSTOM_GL_RO_CACHE_TOKEN_4421\n",
                encoding="utf-8",
            )
            gov = iso_ws / "governance"
            (gov / "policies.yaml").write_text(
                "schema: 1\nconstitution_budgets:\n  global_gemini_md_max_lines: 60\n  workspace_agents_md_max_lines: 60\n",
                encoding="utf-8",
            )
            (gov / "registry.yaml").write_text(
                """schema: 1
skills:
  - id: kids-science-script
    scope: global
    path: global:kids-science-script
    domain: kids
    layer: L3
    status: active
    public_interface:
      summary: 剧本审计
      inputs: []
      outputs: []
    relations: {}
""",
                encoding="utf-8",
            )
            (gov / "manju_tree.yaml").write_text(
                """schema: 1
pillars:
  - id: 03_kids_anime
    title: Kids
    domains: [kids]
nodes:
  - id: manju.kids.script
    pillar: 03_kids_anime
    domain: kids
    title: 剧本审计
    status: active
    aliases: ["剧本审计"]
    skills: [kids-science-script]
    doc_anchors: [kids-science-script#audit]
    entries: []
""",
                encoding="utf-8",
            )
            compile_headers(workspace=iso_ws, gov_dir=gov, global_root=iso_gl, rebuild_chunks=True)
            compile_code_tree(workspace=iso_ws, gov_dir=gov, global_root=iso_gl)

            cache_file = iso_ws / "tools" / ".skill_index" / "kids-science-script.json"
            cache_file.write_text('{"version": 1, "stale": true}', encoding="utf-8")
            os.chmod(cache_file, 0o444)
            try:
                env = dict(os.environ)
                env["AGY_WORKSPACE_ROOT"] = str(iso_ws)
                env["AGY_GLOBAL_CONFIG_ROOT"] = str(iso_gl)
                p_ctx = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"), "context", "剧本审计", "--json"],
                    cwd=str(iso_ws), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                self.assertEqual(p_ctx.returncode, 0, p_ctx.stderr or p_ctx.stdout)
                self.assertIn("CUSTOM_GL_RO_CACHE_TOKEN_4421", p_ctx.stdout)
            finally:
                os.chmod(cache_file, 0o666)

    def test_11_superseding_adr_inherited_locks_and_policy_key_scoping(self) -> None:
        """新签发 accepted 继任 ADR 继承 locks.files 在创建提交中不自锁，且 policies.yaml 键级锁精确拦截无关域篡改。"""
        def _git(repo: Path, *args: str) -> None:
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            r = subprocess.run(
                ["git", "-C", str(repo), *args],
                env=clean_env,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r.returncode, 0, f"git {' '.join(args)} failed: {r.stderr or r.stdout}")

        with tempfile.TemporaryDirectory() as td:
            iso_ws = Path(td) / "ws"
            iso_gl = Path(td) / "gl"
            gov = iso_ws / "governance"
            (gov / "decisions").mkdir(parents=True)
            (iso_ws / "tools" / "ext_collab").mkdir(parents=True)
            (iso_ws / ".agents" / "skills" / "demo").mkdir(parents=True)
            (iso_ws / "AGENTS.md").write_text("# ws\n", encoding="utf-8")
            (iso_gl / "skills").mkdir(parents=True)
            (iso_gl / "GEMINI.md").write_text("# gl\n", encoding="utf-8")
            (iso_ws / ".agents" / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: demo\n---\n# Demo\n", encoding="utf-8")
            (iso_ws / "tools" / "ext_collab" / "video_eye.py").write_text("DEFAULT_THINKING = 'medium'\n", encoding="utf-8")
            (gov / "policies.yaml").write_text(
                """schema: 1
llm_economics:
  gemini_official_video:
    thinking_level_l1_l2_l3: medium
    forbidden_thinking_levels_l1_l2_l3: ["low"]
    star_cache_enabled: true
    locked_by: ADR-0001
voice_and_gpu:
  forbid_local_gpu_tts: true
  locked_by: ADR-0004
""",
                encoding="utf-8",
            )
            (gov / "registry.yaml").write_text("schema: 1\nrules: []\nskills: []\n", encoding="utf-8")
            (gov / "decisions" / "ADR-0001-base.yaml").write_text(
                """id: ADR-0001
title: Base
status: accepted
date: "2026-12-06"
locks:
  policy_keys:
    - llm_economics.gemini_official_video.thinking_level_l1_l2_l3
  files:
    - governance/policies.yaml
    - tools/ext_collab/video_eye.py
supersedes: null
""",
                encoding="utf-8",
            )
            (gov / "decisions" / "ADR-0004-voice.yaml").write_text(
                """id: ADR-0004
title: Voice
status: accepted
date: "2026-12-06"
locks:
  policy_keys:
    - voice_and_gpu.forbid_local_gpu_tts
  files:
    - governance/policies.yaml
supersedes: null
""",
                encoding="utf-8",
            )

            for repo in (iso_ws, iso_gl):
                _git(repo, "init")
                _git(repo, "config", "user.email", "t@t.local")
                _git(repo, "config", "user.name", "t")
                _git(repo, "add", "-A")
                _git(repo, "commit", "-m", "init")

            env = dict(os.environ)
            env["AGY_WORKSPACE_ROOT"] = str(iso_ws)
            env["AGY_GLOBAL_CONFIG_ROOT"] = str(iso_gl)

            # 1) 合法新建 ADR-0005 (supersedes: ADR-0001) 并继承 locks.files + 仅改 gemini_official_video 与 video_eye.py -> PASS
            (iso_ws / "tools" / "ext_collab" / "video_eye.py").write_text("DEFAULT_THINKING = 'high'\n", encoding="utf-8")
            (gov / "policies.yaml").write_text(
                """schema: 1
llm_economics:
  gemini_official_video:
    thinking_level_l1_l2_l3: high
    forbidden_thinking_levels_l1_l2_l3: ["low"]
    star_cache_enabled: true
    locked_by: ADR-0005
voice_and_gpu:
  forbid_local_gpu_tts: true
  locked_by: ADR-0004
""",
                encoding="utf-8",
            )
            (gov / "decisions" / "ADR-0001-base.yaml").write_text(
                (gov / "decisions" / "ADR-0001-base.yaml").read_text(encoding="utf-8").replace("status: accepted", "status: superseded"),
                encoding="utf-8",
            )
            adr5 = gov / "decisions" / "ADR-0005-v2.yaml"
            adr5.write_text(
                """id: ADR-0005
title: V2 High
status: accepted
date: "2026-12-08"
locks:
  policy_keys:
    - llm_economics.gemini_official_video.thinking_level_l1_l2_l3
  files:
    - governance/policies.yaml
    - tools/ext_collab/video_eye.py
supersedes: ADR-0001
""",
                encoding="utf-8",
            )
            p_ok = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"), "adr", "check", "--strict"],
                cwd=str(iso_ws), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(p_ok.returncode, 0, f"合法继任 ADR-0005 应通过 --strict:\n{p_ok.stdout}\n{p_ok.stderr}")

            # 2) 反例：偷偷篡改 policies.yaml 中 ADR-0004 管辖的键 -> 必拦截！
            (gov / "policies.yaml").write_text(
                (gov / "policies.yaml").read_text(encoding="utf-8").replace("forbid_local_gpu_tts: true", "forbid_local_gpu_tts: false"),
                encoding="utf-8",
            )
            p_bad_key = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"), "adr", "check", "--strict"],
                cwd=str(iso_ws), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(p_bad_key.returncode, 0, "篡改 ADR-0004 管辖 policy_key 必须被拦截！")
            self.assertIn("ADR-0004", p_bad_key.stdout)

            # 3) 反例：恢复 ADR-0004 键，但把 ADR-0005 的 supersedes 清空 -> 必因缺失 ADR-0001 审批而拦截！
            (gov / "policies.yaml").write_text(
                (gov / "policies.yaml").read_text(encoding="utf-8").replace("forbid_local_gpu_tts: false", "forbid_local_gpu_tts: true"),
                encoding="utf-8",
            )
            adr5.write_text(
                adr5.read_text(encoding="utf-8").replace("supersedes: ADR-0001", "supersedes: null"),
                encoding="utf-8",
            )
            p_no_sup = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"), "adr", "check", "--strict"],
                cwd=str(iso_ws), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(p_no_sup.returncode, 0, "无 supersedes 的新建 ADR 绝不应绕过 HEAD ADR-0001 锁！")
            self.assertIn("ADR-0001", p_no_sup.stdout)

            # 4) 验证通用 locks.file_keys 通道级锁：改 channels.gemini 不触发锁定 channels.openai/lanes 的 ADR，改 lanes 则必拦截
            ch_file = iso_ws / "governance" / "channels.yaml"
            ch_file.write_text("channels:\n  gemini: v1\n  openai: v1\nlanes:\n  - id: P1\n", encoding="utf-8")
            (gov / "decisions" / "ADR-0007-g.yaml").write_text(
                """id: ADR-0007
title: Gemini channel
status: accepted
date: "2026-12-08"
locks:
  file_keys:
    governance/channels.yaml:
      - channels.gemini
  files:
    - governance/channels.yaml
supersedes: null
""",
                encoding="utf-8",
            )
            (gov / "decisions" / "ADR-0008-o.yaml").write_text(
                """id: ADR-0008
title: OpenAI channel
status: accepted
date: "2026-12-08"
locks:
  file_keys:
    governance/channels.yaml:
      - channels.openai
      - lanes
  files:
    - governance/channels.yaml
supersedes: null
""",
                encoding="utf-8",
            )
            # 先将 channels.yaml 与 ADR-0007/0008 基线提交（恢复 adr5 合法状态）
            adr5.write_text(adr5.read_text(encoding="utf-8").replace("supersedes: null", "supersedes: ADR-0001"), encoding="utf-8")
            _git(iso_ws, "add", "-A")
            _git(iso_ws, "commit", "-m", "add channels scoped locks")

            # 仅改 channels.gemini 且不带审批 -> 只报 ADR-0007，不误报 ADR-0008
            ch_file.write_text("channels:\n  gemini: v2\n  openai: v1\nlanes:\n  - id: P1\n", encoding="utf-8")
            p_g_only = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"), "adr", "check", "--strict"],
                cwd=str(iso_ws), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(p_g_only.returncode, 0)
            self.assertIn("ADR-0007", p_g_only.stdout)
            self.assertNotIn("ADR-0008", p_g_only.stdout)

            # 再改 lanes -> 立刻同时报 ADR-0008
            ch_file.write_text("channels:\n  gemini: v2\n  openai: v1\nlanes:\n  - id: P2\n", encoding="utf-8")
            p_lanes = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools" / "skillctl.py"), "adr", "check", "--strict"],
                cwd=str(iso_ws), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(p_lanes.returncode, 0)
            self.assertIn("ADR-0008", p_lanes.stdout)


if __name__ == "__main__":
    unittest.main()
