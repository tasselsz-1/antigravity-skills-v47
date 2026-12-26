"""P2 专项测试：SOP_DIR 动态读表、缺失 YAML 仅告警一次回退、compute_phase_status extension_hints 不改主状态。"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
import warnings
from datetime import date, timedelta
from pathlib import Path

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
SOP_REAL_DIR = Path(__file__).resolve().parent.parent / "sop"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import batch_ops  # noqa: E402
import flow_plan_builder as fpb  # noqa: E402
import sop_registry as reg  # noqa: E402
import v41_batch_guards as guards  # noqa: E402


class TestP2DynamicYamlAndExtensions(unittest.TestCase):
    def setUp(self) -> None:
        self._old_sop_dir = os.environ.get("SOP_DIR")
        self._old_sop_override = os.environ.get("SOP_DIR_OVERRIDE")
        os.environ.pop("SOP_DIR", None)
        os.environ.pop("SOP_DIR_OVERRIDE", None)
        reg.clear_cache()
        reg.reset_warning_cache()

    def tearDown(self) -> None:
        if self._old_sop_dir is None:
            os.environ.pop("SOP_DIR", None)
        else:
            os.environ["SOP_DIR"] = self._old_sop_dir
        if self._old_sop_override is None:
            os.environ.pop("SOP_DIR_OVERRIDE", None)
        else:
            os.environ["SOP_DIR_OVERRIDE"] = self._old_sop_override
        reg.clear_cache()
        reg.reset_warning_cache()

    def test_sop_dir_override_changes_classify_validate_and_alias(self) -> None:
        # 1. 基线（默认真实 models.yaml，omni-flash sunset=2026-12-05，基准日 2026-11-27 未退役）
        base_cls = guards.classify_flow_model("omni-flash", as_of_date="2026-11-27")
        self.assertTrue(base_cls["is_omni_11"])
        self.assertEqual(base_cls["sunset_date"], "2026-12-05")
        self.assertFalse(base_cls["is_retired"])
        base_errs, base_warns = guards.validate_flow_segment_rule(
            "segment_01", "omni-flash", "Frames", 6.0, as_of_date="2026-11-27"
        )
        self.assertEqual(base_errs, [])
        self.assertTrue(any("SUNSET_WARN_2026_12_05" in w for w in base_warns))

        # 2. 用 SOP_DIR 指向临时 yaml，把 omni-flash 退役日改为昨天，并加一条测试别名
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        with tempfile.TemporaryDirectory() as td:
            tmp_sop = Path(td)
            for fn in ("registry.yaml", "models.yaml", "facts.yaml", "deprecated.yaml"):
                shutil.copy2(SOP_REAL_DIR / fn, tmp_sop / fn)
            mod_data = yaml.safe_load((tmp_sop / "models.yaml").read_text(encoding="utf-8"))
            mod_data["models"]["omni-flash"]["sunset"] = yesterday
            mod_data["models"]["omni-1.2-flash"]["aliases"].append("omni-custom-test-alias")
            (tmp_sop / "models.yaml").write_text(yaml.safe_dump(mod_data, allow_unicode=True), encoding="utf-8")

            os.environ["SOP_DIR"] = str(tmp_sop)
            reg.clear_cache()

            dyn_cls = guards.classify_flow_model("omni-flash")
            self.assertTrue(dyn_cls["is_omni_11"])
            self.assertEqual(dyn_cls["sunset_date"], yesterday)
            self.assertTrue(dyn_cls["is_retired"])

            dyn_errs, _dyn_warns = guards.validate_flow_segment_rule("segment_01", "omni-flash", "Frames", 6.0)
            expected_tag = f"FLOW_MODEL_RETIRED_{yesterday.replace('-', '_')}"
            self.assertTrue(any(expected_tag in e for e in dyn_errs), msg=dyn_errs)
            self.assertEqual(fpb._map_model_alias("omni-custom-test-alias"), "omni-1.2-flash")

    def test_missing_yaml_fallback_identical_and_warn_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing_dir = Path(td) / "no_such_sop_dir"
            os.environ["SOP_DIR"] = str(missing_dir)
            reg.clear_cache()
            reg.reset_warning_cache()

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                for _ in range(3):
                    c = guards.classify_flow_model("omni-flash", as_of_date="2026-12-05")
                    self.assertTrue(c["is_omni_11"])
                    self.assertEqual(c["sunset_date"], "2026-12-05")
                    self.assertTrue(c["is_retired"])
                    errs, _ = guards.validate_flow_segment_rule("seg_01", "omni-flash", "Frames", 6.0, as_of_date="2026-12-05")
                    self.assertTrue(any("FLOW_MODEL_RETIRED_2026_12_05" in e for e in errs))
                    tbl = fpb._load_model_tables_from_registry()
                    self.assertEqual(tbl["model_alias_map"], fpb._FALLBACK_MODEL_ALIAS_MAP)
                    self.assertEqual(reg.get_fact("window_hard_cap_calls", 60), 60)

            msgs = [str(w.message) for w in caught]
            self.assertEqual(sum("门禁规则失败" in m for m in msgs), 1, msg=msgs)
            self.assertEqual(sum("回退硬编码模型表" in m for m in msgs), 1, msg=msgs)
            self.assertEqual(sum("读取 facts.yaml 失败" in m for m in msgs), 1, msg=msgs)

    def test_compute_phase_status_extension_hints_keeps_recommended_stage_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = root / "proj"
            ep = "第01集"
            raw_dir = proj / "中间文件" / "原片分析" / ep
            work_dir = proj / "中间文件" / "在制工作区" / ep
            deliv_dir = proj / "中间文件" / "索引与制作记录" / "交付自查状态"
            ep_out = proj / "分集" / ep
            for d in (raw_dir / "ref_clean_frames", work_dir / "生成批次" / "batch_01", deliv_dir, ep_out):
                d.mkdir(parents=True, exist_ok=True)

            # 构造通过 P1/P2/P3 的最小磁盘产物，使状态处于 WAIT_HUMAN_VIDEO_DROP
            (raw_dir / "cuts.csv").write_text("segment,start,end\nsegment_01,0,4\n", encoding="utf-8")
            (raw_dir / "ref_clean_frames" / "f01.jpg").write_bytes(b"img")
            (work_dir / "episode_context_bible.json").write_text("{}", encoding="utf-8")
            (work_dir / "style_and_cast.json").write_text("{}", encoding="utf-8")
            prompt_txt = " ".join(["word"] * 60)
            (work_dir / "待生图帧清单.json").write_text(
                json.dumps([{"unit_id": "u01", "prompt_en": prompt_txt}], ensure_ascii=False),
                encoding="utf-8",
            )
            (work_dir / "prompt_visual_audit.json").write_text(
                json.dumps({"status": "PASS", "units": {"u01": {"status": "PASS"}}}, ensure_ascii=False),
                encoding="utf-8",
            )
            (work_dir / "生成批次" / "batch_01" / "jobs.json").write_text(
                json.dumps([{"unit_id": "u01", "prompt_en": prompt_txt}], ensure_ascii=False), encoding="utf-8"
            )
            (work_dir / "生成批次" / "batch_01" / "finalize_receipt.json").write_text("{}", encoding="utf-8")
            (work_dir / "当前制作审核分类.json").write_text(
                json.dumps({"u01": {"category": "审核通过", "batch": "batch_01"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            (deliv_dir / f"{ep}_第三棒静态九项核验.json").write_text(
                json.dumps({"all_nine_deliverables_passed": True}, ensure_ascii=False), encoding="utf-8"
            )

            # 1. 基线（剥离所有 extension 的临时 registry）：无扩展提示
            tmp_no_ext = root / "tmp_sop_no_ext"
            tmp_no_ext.mkdir()
            for fn in ("registry.yaml", "models.yaml", "facts.yaml", "deprecated.yaml"):
                shutil.copy2(SOP_REAL_DIR / fn, tmp_no_ext / fn)
            reg_clean = yaml.safe_load((tmp_no_ext / "registry.yaml").read_text(encoding="utf-8"))
            reg_clean["skills"] = [s for s in reg_clean["skills"] if s.get("role") != "extension"]
            (tmp_no_ext / "registry.yaml").write_text(yaml.safe_dump(reg_clean, allow_unicode=True), encoding="utf-8")
            os.environ["SOP_DIR"] = str(tmp_no_ext)
            reg.clear_cache()

            snap_base = batch_ops.compute_phase_status(work_dir)
            self.assertEqual(snap_base["recommended_next_stage"], "WAIT_HUMAN_VIDEO_DROP")
            self.assertEqual(snap_base["extension_hints"], [])

            # 2. 切回真实 registry（已接入 optional extensions：flow-music-bgm、colab-video-translate、voice-dubbing-studio）：主状态完全不变，仅新增 extension_hints
            os.environ.pop("SOP_DIR", None)
            reg.clear_cache()

            snap_ext = batch_ops.compute_phase_status(work_dir)
            self.assertEqual(snap_ext["recommended_next_stage"], snap_base["recommended_next_stage"])
            hints_by_id = {h["skill_id"]: h for h in snap_ext["extension_hints"]}
            self.assertIn("flow-music-bgm", hints_by_id)
            self.assertIn("colab-video-translate", hints_by_id)
            self.assertIn("voice-dubbing-studio", hints_by_id)
            for h in snap_ext["extension_hints"]:
                self.assertTrue(h["optional"])
                self.assertFalse(h["done"])

            # 3. 补齐 flow-music-bgm 的 done_when 产物后，对应提示消失，其余未完成扩展仍在，主状态不变
            bgm_m = ep_out / "bgm" / "bgm_manifest.md"
            bgm_m.parent.mkdir(parents=True, exist_ok=True)
            bgm_m.write_text("# BGM ready\n", encoding="utf-8")
            snap_mid = batch_ops.compute_phase_status(work_dir)
            self.assertEqual(snap_mid["recommended_next_stage"], snap_base["recommended_next_stage"])
            mid_ids = {h["skill_id"] for h in snap_mid["extension_hints"]}
            self.assertNotIn("flow-music-bgm", mid_ids)
            self.assertIn("colab-video-translate", mid_ids)
            self.assertIn("voice-dubbing-studio", mid_ids)

            # 4. 再补齐 colab-video-translate 与 voice-dubbing-studio 的 done_when 产物后，全部提示消失，主状态依然不变
            tr_m = ep_out / "translate" / "translate_manifest.json"
            tr_m.parent.mkdir(parents=True, exist_ok=True)
            tr_m.write_text("{\"status\": \"done\"}\n", encoding="utf-8")
            dub_m = ep_out / "dubbing_studio_delivery" / "04_核验" / "dubbing_delivery_manifest.json"
            dub_m.parent.mkdir(parents=True, exist_ok=True)
            dub_m.write_text("{\"status\": \"done\"}\n", encoding="utf-8")
            snap_done = batch_ops.compute_phase_status(work_dir)
            self.assertEqual(snap_done["recommended_next_stage"], snap_base["recommended_next_stage"])
            self.assertEqual(snap_done["extension_hints"], [])


if __name__ == "__main__":
    unittest.main()
