"""P4 专项测试：lint 基线过滤、sop_add_skill 冲突预检、BGM 流程图与状态机提示、sop_release 原子回滚与 --sync-global。"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
SOP_REAL_DIR = Path(__file__).resolve().parent.parent / "sop"
WS_REAL_ROOT = SOP_REAL_DIR.parent.parent.parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import sop_add_skill as add_skill  # noqa: E402
import sop_autofix as autofix  # noqa: E402
import sop_lint as lint  # noqa: E402
import sop_registry as reg  # noqa: E402
import sop_release as rel  # noqa: E402


def _make_p4_sandbox(root: Path) -> dict[str, Path]:
    ws = root / "ws"
    gl = root / "global_skills"
    vr = ws / ".agents" / "skills" / "video-recreation"
    sop = vr / "sop"
    scripts = vr / "scripts"
    for d in (sop, scripts, gl, ws / ".agents" / "skills" / "video-recreation-p1", ws / ".agents" / "skills" / "skill-ext"):
        d.mkdir(parents=True, exist_ok=True)
    for fn in ("models.yaml", "facts.yaml", "deprecated.yaml"):
        shutil.copy2(SOP_REAL_DIR / fn, sop / fn)
    # 沙箱独立固定 sop_version="4.7"，不与外部工作区升版耦合
    rel._replace_yaml_sop_version(sop / "facts.yaml", "4.7")
    (sop / "CHANGELOG.md").write_text("# CHANGELOG\n\n---\n\n## V4.7（2026-11-27）\n\n- init\n", encoding="utf-8")
    all_states = [
        "W1_COLAB_TRANSNET_SPLIT",
        "P2_WAVE_GENERATION",
        "P3_DELIVERY_VERIFY",
        "WAIT_HUMAN_VIDEO_DROP",
        "P4A_COLAB_VSR_AND_FCPXML",
        "P4B_MASTER_VERIFY",
        "ALL_DONE",
    ]
    (sop / "registry.yaml").write_text(
        yaml.safe_dump(
            {
                "sop_version": "4.7",
                "states": all_states,
                "state_order": all_states,
                "stages": [
                    {"id": "P1", "title": "拆片", "enters_on": ["W1_COLAB_TRANSNET_SPLIT"]},
                    {"id": "P2", "title": "生图", "enters_on": ["P2_WAVE_GENERATION"]},
                    {"id": "P3", "title": "核验", "enters_on": ["P3_DELIVERY_VERIFY", "WAIT_HUMAN_VIDEO_DROP"]},
                    {"id": "P4", "title": "封板", "enters_on": ["P4A_COLAB_VSR_AND_FCPXML", "P4B_MASTER_VERIFY", "ALL_DONE"]},
                ],
                "trigger_exemptions": [],
                "skills": [
                    {"id": "video-recreation", "path": ".agents/skills/video-recreation", "role": "router", "scope": "sop", "status": "active", "summary": "总控", "triggers": ["总控"]},
                    {"id": "video-recreation-p1", "path": ".agents/skills/video-recreation-p1", "role": "stage_owner", "stage": "P1", "scope": "sop", "status": "active", "summary": "第一棒", "triggers": ["第一棒"], "consumes": [], "produces": ["a.mp4"]},
                    {"id": "skill-ext", "path": ".agents/skills/skill-ext", "role": "extension", "scope": "sop", "status": "active", "allow_global_duplicate": True, "summary": "扩展", "triggers": ["跑扩展"], "insert": {"after": "P3_DELIVERY_VERIFY", "before": "P4B_MASTER_VERIFY", "optional": True}, "done_when": ["out.md"], "consumes": ["a.mp4"], "produces": ["out.md"], "uses_models": ["music.bgm"]},
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (ws / "AGENTS.md").write_text("# AGENTS\n\n<!-- SOP:BEGIN agents_routing -->\n<!-- SOP:END -->\n", encoding="utf-8")
    (vr / "SKILL.md").write_text("# Root\n\n<!-- SOP:BEGIN stage_overview -->\n<!-- SOP:END -->\n", encoding="utf-8")
    (ws / ".agents" / "skills" / "video-recreation-p1" / "SKILL.md").write_text("# P1\n旧文写 Omni Flash 1.2\n", encoding="utf-8")
    (ws / ".agents" / "skills" / "skill-ext" / "SKILL.md").write_text("---\nname: skill-ext\ndescription: 扩展，当用户说「跑扩展」时触发\n---\n# ext v2\n", encoding="utf-8")
    (gl / "skill-ext").mkdir(parents=True, exist_ok=True)
    (gl / "skill-ext" / "SKILL.md").write_text("---\nname: skill-ext\ndescription: 扩展，当用户说「跑扩展」时触发\n---\n# ext v1 OLD\n", encoding="utf-8")
    autofix.apply_autofix(workspace_root=ws, sop_dir=sop)
    return {"ws": ws, "sop": sop, "gl": gl}


class TestP4AddSkillBaselineAndRelease(unittest.TestCase):
    def test_baseline_filters_old_warnings_only_and_all_shows_full(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_p4_sandbox(Path(td))
            rep_full = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27", include_baseline=True)
            c07_full = [f for f in rep_full["findings"] if f["code"] == "C07"]
            self.assertEqual(len(c07_full), 1)

            # 写入基线后再新增一条 C07 与一条 C09 error
            lint.save_baseline_file(p["sop"], rep_full["findings"], codes=("C07",))
            p1_md = p["ws"] / ".agents" / "skills" / "video-recreation-p1" / "SKILL.md"
            p1_md.write_text("# P1\n旧文写 Omni Flash 1.2\n新增 Veo 3.1 Lite 与 `P2_BOGUS_STATE`\n", encoding="utf-8")

            rep_def = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27", include_baseline=False)
            self.assertEqual(rep_def["summary"]["suppressed_baseline"], 1)
            self.assertEqual(len([f for f in rep_def["findings"] if f["code"] == "C07"]), 1)  # 仅新增那条
            self.assertEqual(len([f for f in rep_def["findings"] if f["code"] == "C09"]), 1)  # error 绝不屏蔽

            rep_all = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27", include_baseline=True)
            self.assertEqual(rep_all["summary"]["suppressed_baseline"], 0)
            self.assertEqual(len([f for f in rep_all["findings"] if f["code"] == "C07"]), 2)

    def test_sop_add_skill_previews_conflicts_without_mutating_registry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_p4_sandbox(Path(td))
            new_sk = p["ws"] / ".agents" / "skills" / "demo-bgm"
            new_sk.mkdir()
            (new_sk / "SKILL.md").write_text("---\nname: demo-bgm\ndescription: 当用户说「跑扩展」「做BGM」时触发，使用 Lyria 3.5\n---\n# demo\n", encoding="utf-8")
            (p["gl"] / "demo-bgm").mkdir()
            (p["gl"] / "demo-bgm" / "SKILL.md").write_text("# dup\n", encoding="utf-8")

            before_reg = (p["sop"] / "registry.yaml").read_text(encoding="utf-8")
            entry = add_skill.build_draft_entry(
                new_sk, p["ws"], reg.load_models(sop_dir=p["sop"]),
                role="extension", after="P3_DELIVERY_VERIFY", before="P4B_MASTER_VERIFY",
                done_when=["bgm.md"], consumes=["no_such_upstream.mp4"],
            )
            self.assertIn("music.bgm", entry["uses_models"])
            self.assertIn("做BGM", entry["triggers"])
            chk = add_skill.preview_conflicts(entry, p["ws"], p["sop"], global_skills_dir=p["gl"], as_of="2026-11-27")
            codes = {f["code"] for f in chk["findings"]}
            self.assertIn("C01", codes)  # 全局双份副本
            self.assertIn("C02", codes)  # 触发词“跑扩展”撞车
            self.assertIn("C04", codes)  # 输入断供
            self.assertEqual((p["sop"] / "registry.yaml").read_text(encoding="utf-8"), before_reg)

    def test_sop_release_dry_run_rollback_and_sync_global(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_p4_sandbox(Path(td))
            # 1. dry-run 不建目录不写盘
            dry = rel.run_release(
                version="4.9", dry_run=True, workspace_root=p["ws"], sop_dir=p["sop"],
                global_skills_dir=p["gl"], as_of="2026-11-27", skip_43=True, skip_23=True, skip_tests=True,
            )
            self.assertTrue(dry["dry_run"])
            self.assertFalse((p["ws"] / "release" / "antigravity-skills-v49").exists())

            # 2. 注入 error 触发中止与全量原子回滚（不留半成品 release，不改版本文件）
            p1_md = p["ws"] / ".agents" / "skills" / "video-recreation-p1" / "SKILL.md"
            orig_p1 = p1_md.read_text(encoding="utf-8")
            p1_md.write_text(orig_p1 + "\n`P2_INVALID_STATE`\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                rel.run_release(
                    version="4.9", dry_run=False, no_commit=True, workspace_root=p["ws"], sop_dir=p["sop"],
                    global_skills_dir=p["gl"], as_of="2026-11-27", skip_43=True, skip_23=True, skip_tests=True,
                )
            self.assertFalse((p["ws"] / "release" / "antigravity-skills-v49").exists())
            self.assertFalse((p["ws"] / "release" / ".staging-antigravity-skills-v49").exists())
            self.assertEqual(reg.get_sop_version(sop_dir=p["sop"]), "4.7")

            # 3. 修复后正式发布：默认 sync_global=False 不改全局；再显式 sync_global=True 同步全局
            p1_md.write_text(orig_p1, encoding="utf-8")
            res1 = rel.run_release(
                version="4.9", sync_global=False, no_commit=True, workspace_root=p["ws"], sop_dir=p["sop"],
                global_skills_dir=p["gl"], as_of="2026-11-27", skip_43=True, skip_23=True, skip_tests=True,
            )
            v49 = p["ws"] / "release" / "antigravity-skills-v49"
            self.assertTrue((v49 / "SHA256_MANIFEST.json").is_file())
            self.assertTrue((v49 / ".agents" / "skills" / "video-recreation" / "sop" / "registry.yaml").is_file())
            self.assertEqual(res1["synced_global"], [])
            self.assertIn("OLD", (p["gl"] / "skill-ext" / "SKILL.md").read_text(encoding="utf-8"))

            res2 = rel.run_release(
                version="4.9", sync_global=True, no_commit=True, workspace_root=p["ws"], sop_dir=p["sop"],
                global_skills_dir=p["gl"], as_of="2026-11-27", skip_43=True, skip_23=True, skip_tests=True,
            )
            self.assertEqual(res2["synced_global"], ["skill-ext"])
            self.assertIn("v2", (p["gl"] / "skill-ext" / "SKILL.md").read_text(encoding="utf-8"))

    def test_real_workspace_bgm_mermaid_and_changelog_migration(self) -> None:
        agents_txt = (WS_REAL_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        routing_txt = (SOP_REAL_DIR / "ROUTING_TABLE.md").read_text(encoding="utf-8")
        root_txt = (WS_REAL_ROOT / ".agents" / "skills" / "video-recreation" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("ROUTING_TABLE.md", agents_txt)
        self.assertIn('ext_flow_music_bgm["扩展: flow-music-bgm"]', routing_txt)
        self.assertIn('ext_flow_music_bgm["扩展: flow-music-bgm"]', root_txt)
        self.assertTrue((SOP_REAL_DIR / "ADD_SKILL.md").is_file())
        self.assertTrue((SOP_REAL_DIR / "CHANGELOG.md").is_file())
        self.assertTrue((SOP_REAL_DIR / "lint_baseline.json").is_file())
        for vh in (
            WS_REAL_ROOT / ".agents" / "skills" / "character-scene-style" / "references" / "version-history.md",
            WS_REAL_ROOT / ".agents" / "skills" / "video-prompt-writer" / "references" / "version-history.md",
        ):
            self.assertIn("已迁移至", vh.read_text(encoding="utf-8").splitlines()[0])


if __name__ == "__main__":
    unittest.main()
