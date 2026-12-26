"""sop_registry.py 单元测试：校验 YAML 装载、代码常量 1:1 对齐、回退告警与 extension 评估。"""

from __future__ import annotations

import sys
import tempfile
import unittest
import warnings
from pathlib import Path

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import _sop_fallback as fb  # noqa: E402
import batch_ops  # noqa: E402
import flow_plan_builder as fpb  # noqa: E402
import sop_autofix as autofix  # noqa: E402
import sop_registry as reg  # noqa: E402
import v41_batch_guards as guards  # noqa: E402


class TestSopRegistry(unittest.TestCase):
    def test_load_all_real_yaml_counts(self) -> None:
        data = reg.load_all()
        ver = reg.get_sop_version()
        self.assertEqual(data["registry"]["sop_version"], ver)
        self.assertEqual(data["facts"]["sop_version"], ver)
        self.assertGreaterEqual(len(reg.get_skills()), 18)
        self.assertTrue(any(ext["id"] == "flow-music-bgm" for ext in reg.get_extensions()))
        self.assertEqual(len(reg.get_states()), 15)
        self.assertEqual(len(reg.get_stages()), 4)
        self.assertGreaterEqual(len(data["registry"].get("trigger_exemptions") or []), 3)

    def test_generated_fallback_and_business_code_match_yaml_exactly(self) -> None:
        sop_dir = reg.get_sop_dir()
        # 1. 自动生成的 _sop_fallback.py 的 SHA 与正文与当前 YAML 1:1 匹配
        self.assertEqual(fb.SOP_YAML_SHA256, autofix.compute_fallback_yaml_shas(sop_dir))
        tables = reg.get_video_model_tables()
        self.assertEqual(tables["model_alias_map"], fb.MODEL_ALIAS_MAP)
        self.assertEqual(tables["est_credits_map"], fb.EST_CREDITS_MAP)
        self.assertEqual(tables["default_max_credits_map"], fb.DEFAULT_MAX_CREDITS_MAP)
        self.assertEqual(tables["r2v_max_refs"], fb.R2V_MAX_REFS)
        self.assertEqual(tables["flow_sunset_date"], fb.FLOW_SUNSET_DATE)
        # 2. 业务脚本统一从 _sop_fallback.py 导入回退默认值（无各自手写副本）
        self.assertIs(fpb._FALLBACK_MODEL_ALIAS_MAP, fb.MODEL_ALIAS_MAP)
        self.assertIs(fpb._FALLBACK_EST_CREDITS_MAP, fb.EST_CREDITS_MAP)
        self.assertIs(fpb._FALLBACK_DEFAULT_MAX_CREDITS_MAP, fb.DEFAULT_MAX_CREDITS_MAP)
        self.assertIs(fpb._FALLBACK_R2V_MAX_REFS, fb.R2V_MAX_REFS)
        self.assertIs(guards._FALLBACK_FLOW_GUARD_RULES, fb.FLOW_GUARD_RULES)
        # 3. 业务脚本运行时导出常量与 YAML 一致
        self.assertEqual(tables["model_alias_map"], fpb.MODEL_ALIAS_MAP)
        self.assertEqual(tables["est_credits_map"], fpb.EST_CREDITS_MAP)
        self.assertEqual(tables["default_max_credits_map"], fpb.DEFAULT_MAX_CREDITS_MAP)
        self.assertEqual(tables["r2v_max_refs"], fpb.R2V_MAX_REFS)
        self.assertEqual(tables["flow_sunset_date"], guards.FLOW_SUNSET_DATE)
        self.assertEqual(
            set(tables["sunset_dates"].keys()),
            {"omni-flash", "veo-fast", "veo-quality"},
        )

    def test_facts_match_generated_fallback_and_business_constants(self) -> None:
        self.assertEqual(reg.get_all_facts(), fb.FACTS)
        self.assertEqual(reg.get_fact("flow_sunset_date"), guards.FLOW_SUNSET_DATE)
        self.assertEqual(reg.get_fact("window_elastic_max_units"), guards.V41_ELASTIC_MAX_BASE_UNITS)
        self.assertEqual(reg.get_fact("window_hard_cap_calls"), guards.V41_HARD_CAP_CALLS)
        self.assertEqual(reg.get_fact("window_hard_cap_calls"), batch_ops.MAX_TOTAL_CALLS_PER_WINDOW)
        self.assertEqual(reg.get_fact("window_base_units"), batch_ops.MAX_UNITS_PER_WINDOW)
        self.assertEqual(reg.get_fact("window_remedy_reserve"), batch_ops.MAX_REMEDY_RESERVE_PER_WINDOW)
        self.assertEqual(reg.get_fact("window_batch_max_units"), batch_ops.MAX_UNITS_PER_BATCH)
        self.assertAlmostEqual(float(reg.get_fact("cuts_min_coverage")), batch_ops.DEFAULT_CUTS_MIN_COVERAGE)
        self.assertAlmostEqual(float(reg.get_fact("cuts_max_gap_s")), batch_ops.DEFAULT_CUTS_MAX_GAP)

    def test_resolve_roles(self) -> None:
        vm = reg.resolve_role("video.main")
        self.assertIsNotNone(vm)
        self.assertEqual(vm["use"], "omni-1.2-flash")
        self.assertIn("veo-lite", vm["fallback"])
        self.assertEqual(reg.resolve_role("image.character")["use"], "nano3")
        self.assertIn("nano2", reg.resolve_role("image.character")["fallback"])
        self.assertEqual(reg.resolve_role("image.normal")["use"], "nano3")
        self.assertIn("nano2", reg.resolve_role("image.normal")["fallback"])
        self.assertEqual(reg.get_model("nano3")["ref_cap"], 14)
        self.assertEqual(reg.get_model("nano-pro")["sunset"], "2026-12-22")
        self.assertEqual(reg.resolve_role("music.bgm")["use"], "lyria-3.5")
        self.assertIsNone(reg.resolve_role("nonexistent.role"))

    def test_get_fact_fallback_warns(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            val = reg.get_fact("missing_fact_key", default=42)
            self.assertEqual(val, 42)
            self.assertTrue(any("missing_fact_key" in str(w.message) for w in caught))

        with warnings.catch_warnings(record=True) as caught2:
            warnings.simplefilter("always")
            val2 = reg.get_fact("cuts_min_coverage", default=0.995, sop_dir=Path("/nonexistent/sop/dir"))
            self.assertEqual(val2, 0.995)
            self.assertTrue(any("读取 facts.yaml 失败" in str(w.message) for w in caught2))

    def test_evaluate_extensions_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sop_d = root / "sop"
            sop_d.mkdir()
            (sop_d / "registry.yaml").write_text(
                yaml.safe_dump(
                    {
                        "sop_version": "4.7",
                        "states": ["P3_DELIVERY_VERIFY", "P4A_COLAB_VSR_AND_FCPXML", "P4B_MASTER_VERIFY", "ALL_DONE"],
                        "state_order": ["P3_DELIVERY_VERIFY", "P4A_COLAB_VSR_AND_FCPXML", "P4B_MASTER_VERIFY", "ALL_DONE"],
                        "skills": [
                            {
                                "id": "flow-music-bgm",
                                "path": ".agents/skills/flow-music-bgm",
                                "role": "extension",
                                "scope": "sop",
                                "status": "active",
                                "insert": {
                                    "after": "P3_DELIVERY_VERIFY",
                                    "before": "P4B_MASTER_VERIFY",
                                    "optional": True,
                                    "parallel_with": "P4A",
                                },
                                "done_when": ["分集/{ep}/bgm/bgm_manifest.md"],
                                "triggers": ["生成BGM"],
                            }
                        ],
                    },
                    allow_unicode=True,
                ),
                encoding="utf-8",
            )
            proj = root / "proj"
            proj.mkdir()

            # 处于 P3_DELIVERY_VERIFY 时还未过 after，不触发
            self.assertEqual(reg.evaluate_extensions("P3_DELIVERY_VERIFY", proj, "第01集", sop_dir=sop_d), [])

            # 进入 P4A 时触发且 done=False
            res = reg.evaluate_extensions("P4A_COLAB_VSR_AND_FCPXML", proj, "第01集", sop_dir=sop_d)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["ext_state"], "EXT_FLOW_MUSIC_BGM")
            self.assertTrue(res[0]["optional"])
            self.assertFalse(res[0]["done"])

            # 写入 done_when 产物后变为 done=True
            manifest = proj / "分集" / "第01集" / "bgm" / "bgm_manifest.md"
            manifest.parent.mkdir(parents=True)
            manifest.write_text("# bgm ok\n", encoding="utf-8")
            res2 = reg.evaluate_extensions("P4A_COLAB_VSR_AND_FCPXML", proj, "第01集", sop_dir=sop_d)
            self.assertTrue(res2[0]["done"])
            self.assertEqual(res2[0]["missing_files"], [])

            # 过了 before (ALL_DONE) 不再提示
            self.assertEqual(reg.evaluate_extensions("ALL_DONE", proj, "第01集", sop_dir=sop_d), [])


if __name__ == "__main__":
    unittest.main()
