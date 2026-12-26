"""Phase 4 漫剧复刻主链离线回归单测：
1. batch_ops.py Layer 1 ProjectPreference（strict_two 标准化、优先级、冲突告警、死函数清理）
2. v42_fcpxml_and_master_qc.py Layer 3 LockedMasterSpec（与 ProjectPreference 物理隔离、失败报告不误锁、外部 cwd 独立加载）
3. cloud_pipeline.py 动态加载 batch_ops.py 及 cmd_slice verify_cuts_csv 硬门禁拦截
4. sop_lint.py C09 状态机扫描（支持拆分状态机模块与 registry state_machine_sources）
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
WORKSPACE_ROOT = Path(__file__).resolve().parents[4]
for _p in (str(SCRIPTS_DIR), str(WORKSPACE_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import batch_ops as bo  # noqa: E402
import cloud_pipeline as cp  # noqa: E402
import sop_lint as lint  # noqa: E402
import v42_fcpxml_and_master_qc as v42  # noqa: E402
from tools.core.aspect_contract import LockedMasterSpec, ProjectPreference  # noqa: E402


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


class TestBatchOpsProjectPreference(unittest.TestCase):
    def test_empty_project_returns_none_preference_and_ratio_falls_back_16_9(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "demo_proj"
            work_dir = proj / "中间文件" / "在制工作区" / "第01集"
            work_dir.mkdir(parents=True)

            pref = bo.resolve_project_aspect_preference(proj, ep_dir=work_dir)
            self.assertIsInstance(pref, ProjectPreference)
            self.assertIsNone(pref.aspect_ratio)
            self.assertEqual(pref.source, "none")
            self.assertEqual(bo.resolve_project_aspect_ratio(proj, ep_dir=work_dir), "16:9")

    def test_priority_fullwidth_normalization_and_conflict_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "demo_proj"
            work_dir = proj / "中间文件" / "在制工作区" / "第01集"
            _write_json(work_dir / "style_and_cast.json", {"aspect_ratio": "9：16"})
            _write_json(
                proj / "中间文件" / "索引与制作记录" / "分集索引.json",
                {"aspect_ratio": "16:9", "episodes": {"第01集": {"aspect_ratio": "16:9"}}},
            )

            pref = bo.resolve_project_aspect_preference(proj, ep_dir=work_dir)
            self.assertEqual(pref.aspect_ratio, "9:16")
            self.assertEqual(pref.source, "ep_dir.style_and_cast")
            self.assertTrue(any("项目画幅配置冲突" in w for w in pref.warnings))
            self.assertGreaterEqual(len(pref.source_chain), 2)
            self.assertEqual(bo.resolve_project_aspect_ratio(proj, ep_dir=work_dir), "9:16")

            # 显式参数最高优先级，兼容全角冒号
            exp_pref = bo.resolve_project_aspect_preference(proj, ep_dir=work_dir, explicit="16：9")
            self.assertEqual(exp_pref.aspect_ratio, "16:9")
            self.assertEqual(exp_pref.source, "explicit")

    def test_strict_two_validation_and_dead_legacy_removed(self) -> None:
        self.assertEqual(bo.normalize_aspect_ratio("9：16"), "9:16")
        self.assertEqual(bo.normalize_aspect_ratio(None), "16:9")
        with self.assertRaises(ValueError):
            bo.normalize_aspect_ratio("4:3")
        with self.assertRaises(ValueError):
            bo.normalize_aspect_ratio("auto")
        self.assertFalse(hasattr(bo, "_legacy_verify_cuts_csv_unused"))


class TestV42LockedMasterSpecIsolation(unittest.TestCase):
    def test_locked_phase4_tasks_isolated_from_later_project_preference_change(self) -> None:
        """已锁定的 phase4_tasks.json(16:9) 绝不被后来修改的 style_and_cast/分集索引(9:16) 串改。"""
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "old_proj"
            work_dir = proj / "中间文件" / "在制工作区" / "第01集"
            _write_json(work_dir / "phase4_tasks.json", {"aspect_ratio": "16:9", "p4_profile": "anime_1k"})
            _write_json(work_dir / "style_and_cast.json", {"aspect_ratio": "9:16", "p4_profile": "live_1k"})
            _write_json(
                proj / "中间文件" / "索引与制作记录" / "分集索引.json",
                {"aspect_ratio": "9:16", "episodes": {"第01集": {"aspect_ratio": "9:16"}}},
            )

            spec = v42.resolve_locked_master_spec_v46(proj, "第01集")
            self.assertIsInstance(spec, LockedMasterSpec)
            self.assertEqual(spec.aspect_ratio, "16:9")
            self.assertEqual((spec.width, spec.height), (1920, 1080))
            self.assertEqual(spec.fps, 24.0)
            self.assertEqual(spec.source, "locked.phase4_tasks")
            self.assertTrue(any("LOCKED_MASTER_ISOLATED" in w for w in spec.warnings))

            # 兼容入口同步遵守隔离
            self.assertEqual(v42.resolve_aspect_ratio_v46(proj, "第01集"), "16:9")
            prof = v42.resolve_p4_profile_v46(proj, "第01集")
            self.assertEqual(prof["aspect_ratio"], "16:9")
            self.assertEqual(prof["p4_profile"], "anime_1k")
            self.assertEqual((prof["width"], prof["height"]), (1920, 1080))

    def test_sealed_master_report_locks_spec_but_failed_report_does_not(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "sealed_proj"
            work_dir = proj / "中间文件" / "在制工作区" / "第02集"
            audit_dir = proj / "中间文件" / "索引与制作记录" / "交付自查状态"
            _write_json(work_dir / "style_and_cast.json", {"aspect_ratio": "16:9", "p4_profile": "live_1k"})

            # 失败的验片残余报告不得误锁画幅
            _write_json(
                audit_dir / "第02集_第四棒成片母带终检.json",
                {"status": "MASTER_VERIFY_FAILED", "technical_spec_passed": False, "aspect_ratio": "9:16"},
            )
            spec_fail = v42.resolve_locked_master_spec_v46(proj, "第02集")
            self.assertEqual(spec_fail.aspect_ratio, "16:9")
            self.assertEqual(spec_fail.source, "pref.work_style_and_cast")

            # 通过技术终检/封板的报告应锁死 9:16 + anime_1k，不受 style_and_cast=16:9 影响
            _write_json(
                audit_dir / "第02集_第四棒成片母带终检.json",
                {
                    "status": "MASTER_SEALED_OK",
                    "technical_spec_passed": True,
                    "human_review_verified": True,
                    "aspect_ratio": "9:16",
                    "p4_profile": "anime_1k",
                },
            )
            spec_ok = v42.resolve_locked_master_spec_v46(proj, "第02集")
            self.assertEqual(spec_ok.aspect_ratio, "9:16")
            self.assertEqual((spec_ok.width, spec_ok.height), (1080, 1920))
            self.assertEqual(spec_ok.source, "locked.master_verify_report")
            self.assertTrue(any("LOCKED_MASTER_ISOLATED" in w for w in spec_ok.warnings))

            # 显式覆写生效但发出告警
            spec_ov = v42.resolve_locked_master_spec_v46(proj, "第02集", explicit_aspect_ratio="16:9")
            self.assertEqual(spec_ov.aspect_ratio, "16:9")
            self.assertEqual(spec_ov.source, "explicit_aspect_ratio")
            self.assertTrue(any("LOCKED_MASTER_EXPLICIT_OVERRIDE" in w for w in spec_ov.warnings))

    def test_sealed_60fps_master_report_locks_fps_across_resolvers_and_entrypoints_while_unsealed_legacy_warns(self) -> None:
        """P1-07: 已封板 60fps 母版报告稳定锁定 60fps（不受冲突在制偏好或默认 24fps 覆盖），且未封板旧 60fps 计划仍告警锁 24fps。"""
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "p1_07_proj"
            ep = "第03集"
            work_dir = proj / "中间文件" / "在制工作区" / ep
            ep_dir = proj / "分集" / ep
            audit_dir = proj / "中间文件" / "索引与制作记录" / "交付自查状态"

            # 1) 尚未封板但存在旧版 60fps 超分计划清单 -> 触发 LEGACY_PLAN_FPS_CONFLICT 告警并锁定 24fps
            _write_json(work_dir / "Colab_A100_超分任务清单.json", {"target_fps": 60, "aspect_ratio": "16:9"})
            _write_json(work_dir / "style_and_cast.json", {"aspect_ratio": "9:16", "p4_profile": "live_1k", "target_fps": 24})
            spec_unsealed = v42.resolve_locked_master_spec_v46(proj, ep)
            self.assertEqual(spec_unsealed.fps, 24.0)
            self.assertTrue(any("LEGACY_PLAN_FPS_CONFLICT" in w for w in spec_unsealed.warnings))

            # 2) 构造已封板 60fps 母版报告 + 冲突在制偏好(9:16 + live_1k + 24fps)
            _write_json(
                audit_dir / f"{ep}_第四棒成片母带终检.json",
                {
                    "status": "MASTER_SEALED_OK",
                    "technical_spec_passed": True,
                    "human_review_verified": True,
                    "aspect_ratio": "16:9",
                    "p4_profile": "anime_4k",
                    "target_fps": 60,
                },
            )
            spec_sealed = v42.resolve_locked_master_spec_v46(proj, ep)
            self.assertEqual(spec_sealed.aspect_ratio, "16:9")
            self.assertEqual((spec_sealed.width, spec_sealed.height), (3840, 2160))
            self.assertEqual(spec_sealed.fps, 60.0)
            self.assertEqual(spec_sealed.source, "locked.master_verify_report")
            self.assertFalse(any("LEGACY_PLAN_FPS_CONFLICT" in w for w in spec_sealed.warnings))
            self.assertTrue(any("LOCKED_MASTER_ISOLATED" in w for w in spec_sealed.warnings))

            # 正常消费入口一致性核验（resolve_target_fps_v42 / resolve_p4_profile_v46 / build_fcpxml / proxy_fcpxml）
            self.assertEqual(v42.resolve_target_fps_v42(proj, ep), 60)
            prof_sealed = v42.resolve_p4_profile_v46(proj, ep)
            self.assertEqual(prof_sealed["aspect_ratio"], "16:9")
            self.assertEqual(prof_sealed["p4_profile"], "anime_4k")
            self.assertEqual(prof_sealed["target_fps"], 60)
            self.assertEqual((prof_sealed["width"], prof_sealed["height"]), (3840, 2160))

            # build_fcpxml_1_9_tree_and_layout_v42 省略 target_fps/width/height 时自动消费已封板 60fps + 3840x2160
            ep_dir.mkdir(parents=True, exist_ok=True)
            clip_dummy = work_dir / "已超分4K_60fps" / "segment_01.mp4"
            clip_dummy.parent.mkdir(parents=True, exist_ok=True)
            clip_dummy.write_bytes(b"0" * 2048)
            verified_clips = [{
                "segment": "segment_01",
                "path": clip_dummy,
                "video_dur": 2.0,
                "real_dur": 2.0,
                "video_frames": 120,
                "meta": {"channels": 2, "video_frames": 120},
            }]
            out_xml, align_json, *_ = v42.build_fcpxml_1_9_tree_and_layout_v42(
                proj, ep, ep_dir, work_dir, verified_clips, [], [], lambda _p: {"ok": False},
            )
            xml_text = out_xml.read_text(encoding="utf-8")
            self.assertIn("FFVideoFormat3840x2160p60", xml_text)
            self.assertIn('frameDuration="100/6000s"', xml_text)
            align_doc = json.loads(align_json.read_text(encoding="utf-8"))
            self.assertEqual(align_doc["target_fps"], 60)

            # phase4_verify_master_report.json 兼容文件名同样锁定 60fps
            proj2 = Path(td) / "p1_07_alias_proj"
            _write_json(
                proj2 / "中间文件" / "在制工作区" / "第01集" / "phase4_verify_master_report.json",
                {"status": "MASTER_TECH_SPEC_PASSED", "technical_spec_passed": True, "aspect_ratio": "9:16", "p4_profile": "anime_1k", "target_fps": 60},
            )
            _write_json(
                proj2 / "中间文件" / "在制工作区" / "第01集" / "style_and_cast.json",
                {"aspect_ratio": "16:9", "p4_profile": "live_4k", "target_fps": 24},
            )
            spec_alias = v42.resolve_locked_master_spec_v46(proj2, "第01集")
            self.assertEqual(spec_alias.aspect_ratio, "9:16")
            self.assertEqual((spec_alias.width, spec_alias.height), (1080, 1920))
            self.assertEqual(spec_alias.fps, 60.0)

    def test_new_project_without_locked_files_inherits_project_preference(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "fresh_proj"
            work_dir = proj / "中间文件" / "在制工作区" / "第01集"
            _write_json(work_dir / "style_and_cast.json", {"aspect_ratio": "9：16", "visual_style": "国漫赛璐璐"})

            spec = v42.resolve_locked_master_spec_v46(proj, "第01集")
            self.assertEqual(spec.aspect_ratio, "9:16")
            self.assertEqual((spec.width, spec.height), (1080, 1920))
            self.assertEqual(spec.source, "pref.work_style_and_cast")
            self.assertEqual(spec.warnings, [])

    def test_external_cwd_import_works_cleanly(self) -> None:
        """从工作区外临时目录导入 batch_ops / v42 均能正常解析 AspectContract。"""
        with tempfile.TemporaryDirectory() as td:
            code = (
                f"import sys; sys.path.insert(0, r'{SCRIPTS_DIR}'); "
                "import batch_ops as bo, v42_fcpxml_and_master_qc as v42; "
                "assert bo.normalize_aspect_ratio('9：16') == '9:16'; "
                "assert v42.normalize_aspect_ratio('9：16') == '9:16'; "
                "assert bo._ASPECT_CONTRACT is not None and v42._ASPECT_CONTRACT is not None; "
                "print('EXTERNAL_CWD_OK')"
            )
            res = subprocess.run(
                [sys.executable, "-B", "-c", code],
                cwd=td,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("EXTERNAL_CWD_OK", res.stdout)


class TestCloudPipelineDynamicImportAndCutsGate(unittest.TestCase):
    def test_dynamic_load_batch_ops_module_exposes_contracts(self) -> None:
        mod = cp._load_batch_ops_module()
        self.assertIsNotNone(mod)
        self.assertTrue(hasattr(mod, "verify_cuts_csv"))
        self.assertTrue(hasattr(mod, "resolve_project_aspect_preference"))
        self.assertTrue(hasattr(mod, "resolve_project_aspect_ratio"))

    def test_cmd_slice_blocks_without_colab_receipt_and_blocks_gapped_cuts_via_verify_cuts_csv(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "slice_proj"
            ep = "第01集"
            ana_dir = proj / "中间文件" / "原片分析" / ep
            ana_dir.mkdir(parents=True)
            cuts_csv = ana_dir / "cuts.csv"
            # 故意制造 5.0s-9.0s 漏秒间隙
            cuts_csv.write_text(
                "segment,shot,scene,start_sec,end_sec\n"
                "segment_01,镜头01,场景A,0.0,5.0\n"
                "segment_02,镜头02,场景B,9.0,15.0\n",
                encoding="utf-8",
            )
            _write_json(
                ana_dir / "物理切点清单.json",
                {"shots": [{"start_sec": 0.0, "end_sec": 15.0}]},
            )
            ns = argparse.Namespace(
                project_root=str(proj),
                episode=ep,
                cuts_csv=str(cuts_csv),
                source_video="",
                force_local=False,
            )

            # 1) 无 colab_cpu_verified 凭证 -> BLOCKED_BY_LOCAL_GATEKEEPER (exit=2)
            buf1 = io.StringIO()
            with redirect_stderr(buf1):
                with self.assertRaises(SystemExit) as cm1:
                    cp.cmd_slice(ns)
            self.assertEqual(cm1.exception.code, 2)
            self.assertIn("BLOCKED_BY_LOCAL_GATEKEEPER", buf1.getvalue())

            # 2) 补齐 colab_cpu_verified=true 凭证 -> 进入动态加载 batch_ops.verify_cuts_csv 并因漏秒间隙 exit=2 拦截，且不提前创建目录
            _write_json(ana_dir / "phase1_colab_done.json", {"colab_cpu_verified": True})
            buf2 = io.StringIO()
            with redirect_stderr(buf2):
                with self.assertRaises(SystemExit) as cm2:
                    cp.cmd_slice(ns)
            self.assertEqual(cm2.exception.code, 2)
            self.assertIn("VERIFY_CUTS_FAIL", buf2.getvalue())
            self.assertFalse((proj / "分集" / ep / "原视频段落").exists())
            self.assertFalse((ana_dir / "ref_clean_frames").exists())

    def test_cmd_slice_hard_fails_when_batch_ops_none_or_missing_verify_cuts_without_creating_dirs(self) -> None:
        """P1-05: _load_batch_ops_module() 返回 None 或缺少 verify_cuts_csv 时严禁静默放行，且不抢建输出目录。"""
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "slice_guard_proj"
            ep = "第01集"
            ana_dir = proj / "中间文件" / "原片分析" / ep
            work_dir = proj / "中间文件" / "在制工作区" / ep
            work_dir.mkdir(parents=True)
            _write_json(work_dir / "phase1_colab_done.json", {"colab_cpu_verified": True})
            cuts_csv = work_dir / "cuts.csv"
            cuts_csv.write_text(
                "segment,shot,scene,start_sec,end_sec\n"
                "segment_01,镜头01,场景A,0.0,5.0\n",
                encoding="utf-8",
            )
            ns = argparse.Namespace(
                project_root=str(proj),
                episode=ep,
                cuts_csv=str(cuts_csv),
                source_video="",
                force_local=False,
            )

            # Case 1: _load_batch_ops_module() returns None -> exit=2, no dirs created
            err_none = io.StringIO()
            with mock.patch.object(cp, "_load_batch_ops_module", return_value=None), redirect_stderr(err_none):
                with self.assertRaises(SystemExit) as cm_none:
                    cp.cmd_slice(ns)
            self.assertEqual(cm_none.exception.code, 2)
            self.assertIn("VERIFY_CUTS_GATE_UNAVAILABLE", err_none.getvalue())
            self.assertFalse((proj / "分集" / ep / "原视频段落").exists())
            self.assertFalse((ana_dir / "ref_clean_frames").exists())
            self.assertFalse(ana_dir.exists())

            # Case 2: _load_batch_ops_module() returns module missing verify_cuts_csv -> exit=2, no dirs created
            dummy_mod = types.ModuleType("dummy_batch_ops")
            err_missing = io.StringIO()
            with mock.patch.object(cp, "_load_batch_ops_module", return_value=dummy_mod), redirect_stderr(err_missing):
                with self.assertRaises(SystemExit) as cm_missing:
                    cp.cmd_slice(ns)
            self.assertEqual(cm_missing.exception.code, 2)
            self.assertIn("VERIFY_CUTS_GATE_UNAVAILABLE", err_missing.getvalue())
            self.assertFalse((proj / "分集" / ep / "原视频段落").exists())
            self.assertFalse((ana_dir / "ref_clean_frames").exists())

            # Case 3: _load_batch_ops_module registers sys.modules before exec_module and cleans up on failure
            sys.modules.pop("video_recreation_batch_ops", None)
            loaded_mod = cp._load_batch_ops_module()
            self.assertIsNotNone(loaded_mod)
            self.assertIs(sys.modules.get("video_recreation_batch_ops"), loaded_mod)


class TestSopLintC09ModularStateMachine(unittest.TestCase):
    def test_c09_tracks_split_state_machine_module(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            gl = Path(td) / "gl"
            sop = ws / ".agents" / "skills" / "video-recreation" / "sop"
            scripts = ws / ".agents" / "skills" / "video-recreation" / "scripts"
            for d in (sop, scripts, gl):
                d.mkdir(parents=True, exist_ok=True)
            (ws / ".agents" / "skills" / "video-recreation" / "SKILL.md").write_text(
                "# vr\nP1_START P2_END\n", encoding="utf-8",
            )
            (ws / "AGENTS.md").write_text("# AGENTS\nP1_START P2_END\n", encoding="utf-8")
            (sop / "registry.yaml").write_text(
                yaml.safe_dump(
                    {
                        "sop_version": "4.9",
                        "states": ["P1_START", "P2_END"],
                        "state_order": ["P1_START", "P2_END"],
                        "stages": [
                            {"id": "P1", "title": "P1", "enters_on": ["P1_START"]},
                            {"id": "P2", "title": "P2", "enters_on": ["P2_END"]},
                        ],
                        "skills": [
                            {"id": "video-recreation", "path": ".agents/skills/video-recreation", "role": "router", "scope": "sop", "status": "active", "triggers": ["总控"]},
                        ],
                    },
                    allow_unicode=True,
                ),
                encoding="utf-8",
            )
            (sop / "models.yaml").write_text(
                yaml.safe_dump({"schema": 1, "roles": {}, "models": {}, "retired_models": []}),
                encoding="utf-8",
            )
            (sop / "facts.yaml").write_text(yaml.safe_dump({"schema": 1, "facts": {}}), encoding="utf-8")
            (sop / "deprecated.yaml").write_text(yaml.safe_dump({"schema": 1, "terms": []}), encoding="utf-8")

            # 将状态机拆到独立模块 phase_state_machine.py，且包含未登记状态 P3_EXTRA
            (scripts / "phase_state_machine.py").write_text(
                'def resolve_next(flag):\n'
                '    if flag == 1:\n'
                '        return "P1_START"\n'
                '    if flag == 2:\n'
                '        return "P2_END"\n'
                '    return "P3_EXTRA"\n',
                encoding="utf-8",
            )
            rep = lint.run_lint(workspace_root=ws, sop_dir=sop, global_skills_dir=gl, release_dir="", as_of_date="2026-12-06")
            c09 = [f for f in rep["findings"] if f["code"] == "C09"]
            self.assertTrue(any("P3_EXTRA" in f["message"] for f in c09), msg=c09)


if __name__ == "__main__":
    unittest.main()
