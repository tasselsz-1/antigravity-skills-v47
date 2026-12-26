"""P3 专项测试：自动生成 _sop_fallback.py（SHA 漂移报错 + --fix 恢复）、Markdown 自动区块幂等与区块外零改动、Mermaid 扩展插槽渲染。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
import warnings
from pathlib import Path

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
SOP_REAL_DIR = Path(__file__).resolve().parent.parent / "sop"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import _sop_fallback as fb  # noqa: E402
import flow_plan_builder as fpb  # noqa: E402
import sop_autofix as autofix  # noqa: E402
import sop_lint as lint  # noqa: E402
import sop_registry as reg  # noqa: E402
import v41_batch_guards as guards  # noqa: E402


def _make_p3_sandbox(root: Path) -> dict[str, Path]:
    ws = root / "ws"
    gl = root / "global_skills"
    vr = ws / ".agents" / "skills" / "video-recreation"
    sop = vr / "sop"
    scripts = vr / "scripts"
    for d in (
        sop,
        scripts,
        gl,
        ws / ".agents" / "skills" / "video-recreation-p1",
        ws / ".agents" / "skills" / "video-recreation-p2",
        ws / ".agents" / "skills" / "video-recreation-p3",
        ws / ".agents" / "skills" / "video-recreation-p4",
    ):
        d.mkdir(parents=True, exist_ok=True)
    for fn in ("models.yaml", "facts.yaml", "deprecated.yaml"):
        shutil.copy2(SOP_REAL_DIR / fn, sop / fn)
    (sop / "registry.yaml").write_text(
        yaml.safe_dump(
            {
                "sop_version": reg.get_sop_version(sop_dir=sop),
                "states": [
                    "W1_COLAB_TRANSNET_SPLIT",
                    "P2_WAVE_GENERATION",
                    "P3_DELIVERY_VERIFY",
                    "WAIT_HUMAN_VIDEO_DROP",
                    "P4A_COLAB_VSR_AND_FCPXML",
                    "P4B_MASTER_VERIFY",
                    "ALL_DONE",
                ],
                "state_order": [
                    "W1_COLAB_TRANSNET_SPLIT",
                    "P2_WAVE_GENERATION",
                    "P3_DELIVERY_VERIFY",
                    "WAIT_HUMAN_VIDEO_DROP",
                    "P4A_COLAB_VSR_AND_FCPXML",
                    "P4B_MASTER_VERIFY",
                    "ALL_DONE",
                ],
                "stages": [
                    {"id": "P1", "title": "拆片与圣经", "enters_on": ["W1_COLAB_TRANSNET_SPLIT"]},
                    {"id": "P2", "title": "分波生成", "enters_on": ["P2_WAVE_GENERATION"]},
                    {"id": "P3", "title": "交付核验", "enters_on": ["P3_DELIVERY_VERIFY", "WAIT_HUMAN_VIDEO_DROP"]},
                    {"id": "P4", "title": "超分与母版", "enters_on": ["P4A_COLAB_VSR_AND_FCPXML", "P4B_MASTER_VERIFY", "ALL_DONE"]},
                ],
                "trigger_exemptions": [],
                "skills": [
                    {"id": "video-recreation", "path": ".agents/skills/video-recreation", "role": "router", "scope": "sop", "status": "active", "summary": "总控", "triggers": ["视频复刻"], "calls": ["video-recreation-p1"]},
                    {"id": "video-recreation-p1", "path": ".agents/skills/video-recreation-p1", "role": "stage_owner", "stage": "P1", "scope": "sop", "status": "active", "summary": "第一棒", "triggers": ["P1"], "consumes": [], "produces": ["a.json"]},
                    {"id": "video-recreation-p2", "path": ".agents/skills/video-recreation-p2", "role": "stage_owner", "stage": "P2", "scope": "sop", "status": "active", "summary": "第二棒", "triggers": ["P2"], "consumes": ["a.json"], "produces": ["b.json"], "uses_models": ["image.character"]},
                    {"id": "video-recreation-p3", "path": ".agents/skills/video-recreation-p3", "role": "stage_owner", "stage": "P3", "scope": "sop", "status": "active", "summary": "第三棒", "triggers": ["P3"], "consumes": ["b.json"], "produces": ["c.json"]},
                    {"id": "video-recreation-p4", "path": ".agents/skills/video-recreation-p4", "role": "stage_owner", "stage": "P4", "scope": "sop", "status": "active", "summary": "第四棒", "triggers": ["P4"], "consumes": ["c.json"], "produces": ["d.mp4"], "uses_models": ["video.main"]},
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (ws / "AGENTS.md").write_text("# 头部正文绝不改动\n\n<!-- SOP:BEGIN agents_routing -->\n<!-- SOP:END -->\n\n尾部正文绝不改动。\n", encoding="utf-8")
    (vr / "SKILL.md").write_text("# Root\r\n保留 CRLF 头部。\r\n\r\n<!-- SOP:BEGIN stage_overview -->\r\n<!-- SOP:END -->\r\n\r\n<!-- SOP:BEGIN model_capabilities -->\r\n<!-- SOP:END -->\r\n\r\n保留 CRLF 尾部。\r\n", encoding="utf-8", newline="")
    for i in range(1, 5):
        (ws / ".agents" / "skills" / f"video-recreation-p{i}" / "SKILL.md").write_text(
            f"# P{i} 正文\n\n<!-- SOP:BEGIN stage_p{i} -->\n<!-- SOP:END -->\n",
            encoding="utf-8",
        )
    return {"ws": ws, "sop": sop, "scripts": scripts, "gl": gl}


class TestP3AutofixAndFallback(unittest.TestCase):
    def test_c12_fallback_missing_sha_drift_and_fix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_p3_sandbox(Path(td))
            # 初始缺少 _sop_fallback.py -> 报 C12 error
            rep0 = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            c12_0 = [f for f in rep0["findings"] if f["code"] == "C12"]
            self.assertEqual(len(c12_0), 1)
            self.assertEqual(c12_0[0]["severity"], "error")
            self.assertIn("--fix", c12_0[0]["suggestion"])

            # 运行 --fix 生成后 -> C12 清零，C11 清零
            res1 = autofix.apply_autofix(workspace_root=p["ws"], sop_dir=p["sop"])
            self.assertTrue(any("_sop_fallback.py" in x for x in res1["updated_files"]))
            rep1 = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            self.assertEqual([f for f in rep1["findings"] if f["code"] in ("C11", "C12")], [], msg=rep1["findings"])

            # 修改 models.yaml 中的退役日而不跑 --fix -> C12 立即报 SHA 不一致 error
            mod_p = p["sop"] / "models.yaml"
            mod_data = yaml.safe_load(mod_p.read_text(encoding="utf-8"))
            mod_data["flow_sunset_date"] = "2027-01-01"
            mod_p.write_text(yaml.safe_dump(mod_data, allow_unicode=True), encoding="utf-8")
            rep2 = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            c12_2 = [f for f in rep2["findings"] if f["code"] == "C12"]
            self.assertEqual(len(c12_2), 1)
            self.assertEqual(c12_2[0]["severity"], "error")
            self.assertIn("SHA256", c12_2[0]["message"])

            # 再次运行 --fix -> 自动修复且 C12/C11 全清零
            autofix.apply_autofix(workspace_root=p["ws"], sop_dir=p["sop"])
            rep3 = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            self.assertEqual([f for f in rep3["findings"] if f["code"] in ("C11", "C12")], [])

    def test_autofix_idempotent_prose_preserved_and_extension_mermaid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_p3_sandbox(Path(td))
            res1 = autofix.apply_autofix(workspace_root=p["ws"], sop_dir=p["sop"])
            self.assertGreaterEqual(len(res1["updated_files"]), 7)
            snap_agents = (p["ws"] / "AGENTS.md").read_text(encoding="utf-8")
            snap_root_bytes = (p["ws"] / ".agents" / "skills" / "video-recreation" / "SKILL.md").read_bytes()

            # 连续第二次 --fix 零修改（幂等）
            res2 = autofix.apply_autofix(workspace_root=p["ws"], sop_dir=p["sop"])
            self.assertEqual(res2["updated_files"], [])
            self.assertEqual((p["ws"] / "AGENTS.md").read_text(encoding="utf-8"), snap_agents)
            self.assertEqual((p["ws"] / ".agents" / "skills" / "video-recreation" / "SKILL.md").read_bytes(), snap_root_bytes)

            # 验证自动区块外正文及 CRLF 一字不改，且无扩展时不含 BGM、无 HTML <br
            self.assertTrue(snap_agents.startswith("# 头部正文绝不改动\n\n<!-- SOP:BEGIN agents_routing -->\n"))
            self.assertTrue(snap_agents.endswith("<!-- SOP:END -->\n\n尾部正文绝不改动。\n"))
            self.assertIn(b"\r\n", snap_root_bytes)
            self.assertNotIn("flow-music-bgm", snap_agents)
            self.assertNotIn("<br", snap_agents)

            # 注入 extension 后跑 --fix，流程图自动渲染扩展节点
            ext_dir = p["ws"] / ".agents" / "skills" / "flow-music-bgm"
            ext_dir.mkdir()
            (ext_dir / "SKILL.md").write_text("# BGM\n", encoding="utf-8")
            reg_p = p["sop"] / "registry.yaml"
            reg_d = yaml.safe_load(reg_p.read_text(encoding="utf-8"))
            reg_d["skills"].append(
                {
                    "id": "flow-music-bgm",
                    "path": ".agents/skills/flow-music-bgm",
                    "role": "extension",
                    "scope": "sop",
                    "status": "active",
                    "summary": "生视频后配乐",
                    "insert": {"after": "P3_DELIVERY_VERIFY", "before": "P4B_MASTER_VERIFY", "optional": True, "parallel_with": "P4A"},
                    "done_when": ["分集/{ep}/bgm/bgm_manifest.md"],
                    "triggers": ["生成BGM"],
                }
            )
            reg_p.write_text(yaml.safe_dump(reg_d, allow_unicode=True), encoding="utf-8")
            autofix.apply_autofix(workspace_root=p["ws"], sop_dir=p["sop"])
            agents_ext = (p["ws"] / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn('ext_flow_music_bgm["扩展: flow-music-bgm"]', agents_ext)
            self.assertIn("可选·并行 P4A", agents_ext)

    def test_missing_yaml_fallback_matches_generated_module(self) -> None:
        old = os.environ.get("SOP_DIR")
        try:
            with tempfile.TemporaryDirectory() as td:
                os.environ["SOP_DIR"] = str(Path(td) / "missing_sop")
                reg.clear_cache()
                reg.reset_warning_cache()
                with warnings.catch_warnings(record=True):
                    warnings.simplefilter("always")
                    c = guards.classify_flow_model("omni-flash", as_of_date="2026-12-05")
                    self.assertTrue(c["is_omni_11"])
                    self.assertEqual(c["sunset_date"], fb.FLOW_SUNSET_DATE)
                    self.assertTrue(c["is_retired"])
                    self.assertEqual(fpb._map_model_alias("Omni Flash v1.2"), "omni-1.2-flash")
        finally:
            if old is None:
                os.environ.pop("SOP_DIR", None)
            else:
                os.environ["SOP_DIR"] = old
            reg.clear_cache()
            reg.reset_warning_cache()

    def test_real_workspace_c09_c11_c12_zero(self) -> None:
        rep = lint.run_lint(as_of_date="2026-11-27")
        self.assertEqual(rep["summary"]["errors"], 0, msg=[f for f in rep["findings"] if f["severity"] == "error"])
        for code in ("C09", "C11", "C12"):
            self.assertEqual(rep["summary"]["by_check"][code]["total"], 0, msg=code)


if __name__ == "__main__":
    unittest.main()
