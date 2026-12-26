"""sop_lint.py 单元测试：逐项覆盖 C01–C10 正反用例与 --json 输出契约。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import sop_lint as lint  # noqa: E402


def _make_clean_workspace(root: Path) -> dict[str, Path]:
    ws = root / "ws"
    gl = root / "global_skills"
    rel = root / "release"
    sop = ws / ".agents" / "skills" / "video-recreation" / "sop"
    for d in (ws / ".agents" / "skills" / "video-recreation", ws / ".agents" / "skills" / "skill-a", ws / ".agents" / "skills" / "skill-b", sop, gl, rel):
        d.mkdir(parents=True, exist_ok=True)
    for sk in ("video-recreation", "skill-a", "skill-b"):
        (ws / ".agents" / "skills" / sk / "SKILL.md").write_text(f"# {sk}\nState: P1_START -> P2_END\n", encoding="utf-8")
    (ws / "AGENTS.md").write_text("# AGENTS\nStates: `P1_START` `P2_END`\n[vr](.agents/skills/video-recreation/SKILL.md)\n", encoding="utf-8")
    (sop / "registry.yaml").write_text(
        yaml.safe_dump(
            {
                "sop_version": "4.7",
                "states": ["P1_START", "P2_END"],
                "state_order": ["P1_START", "P2_END"],
                "stages": [
                    {"id": "P1", "title": "阶段1", "enters_on": ["P1_START"]},
                    {"id": "P2", "title": "阶段2", "enters_on": ["P2_END"]},
                ],
                "trigger_exemptions": [],
                "skills": [
                    {"id": "video-recreation", "path": ".agents/skills/video-recreation", "role": "router", "scope": "sop", "status": "active", "triggers": ["总控"], "calls": ["skill-a", "skill-b"]},
                    {"id": "skill-a", "path": ".agents/skills/skill-a", "role": "stage_owner", "stage": "P1", "scope": "sop", "status": "active", "triggers": ["第一阶段"], "consumes": [], "produces": ["out/{ep}/a.json"], "uses_models": ["video.main"]},
                    {"id": "skill-b", "path": ".agents/skills/skill-b", "role": "stage_owner", "stage": "P2", "scope": "sop", "status": "active", "triggers": ["第二阶段"], "consumes": ["out/{ep}/a.json"], "produces": ["out/{ep}/b.json"], "uses_models": ["video.main"]},
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (sop / "models.yaml").write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "sunset_warn_days": 7,
                "roles": {"video.main": {"use": "omni-1.2-flash"}},
                "models": {
                    "omni-1.2-flash": {"family": "omni_12", "label": "Omni Flash 1.2", "aliases": ["omni-1.2-flash"]},
                    "omni-flash": {"family": "omni_11", "label": "Omni Flash 1.1", "aliases": ["omni-flash"], "sunset": "2026-12-05"},
                },
                "retired_models": ["imagen4"],
                "hardcode_whitelist": [".agents/skills/video-recreation/sop/**"],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (sop / "facts.yaml").write_text(yaml.safe_dump({"schema": 1, "facts": {"k": {"value": 1}}}), encoding="utf-8")
    (sop / "deprecated.yaml").write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "scan_globs": ["AGENTS.md", ".agents/skills/**/*.md"],
                "exclude_globs": [".agents/skills/video-recreation/sop/**"],
                "terms": [{"id": "latentsync", "pattern": "LatentSync", "replace": "VC", "allow_context": "停用|严禁"}],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    return {"ws": ws, "sop": sop, "gl": gl, "rel": rel}


def _codes(report: dict[str, Any], code: str) -> list[dict[str, Any]]:
    return [f for f in report["findings"] if f["code"] == code]


class TestSopLintAll10Checks(unittest.TestCase):
    def test_clean_workspace_zero_findings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_clean_workspace(Path(td))
            rep = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            self.assertEqual(rep["summary"]["total"], 0, msg=rep["findings"])

    def test_c01_duplicate_id_and_global_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_clean_workspace(Path(td))
            (p["gl"] / "skill-a").mkdir()
            reg_d = yaml.safe_load((p["sop"] / "registry.yaml").read_text(encoding="utf-8"))
            reg_d["skills"].append(dict(reg_d["skills"][1]))
            (p["sop"] / "registry.yaml").write_text(yaml.safe_dump(reg_d, allow_unicode=True), encoding="utf-8")
            rep = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            c01 = _codes(rep, "C01")
            self.assertTrue(any("重复" in f["message"] for f in c01))
            self.assertTrue(any("双份副本" in f["message"] for f in c01))

    def test_c01_allow_global_duplicate_checks_sha_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_clean_workspace(Path(td))
            (p["gl"] / "skill-a").mkdir()
            src_md = (p["ws"] / ".agents" / "skills" / "skill-a" / "SKILL.md").read_text(encoding="utf-8")
            (p["gl"] / "skill-a" / "SKILL.md").write_text(src_md, encoding="utf-8")
            reg_d = yaml.safe_load((p["sop"] / "registry.yaml").read_text(encoding="utf-8"))
            reg_d["skills"][1]["allow_global_duplicate"] = True
            (p["sop"] / "registry.yaml").write_text(yaml.safe_dump(reg_d, allow_unicode=True), encoding="utf-8")
            # 两份完全一致 -> 0 告警
            rep_same = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            self.assertEqual(_codes(rep_same, "C01"), [])
            # 全局修改内容 -> 报 SHA 漂移警告
            (p["gl"] / "skill-a" / "SKILL.md").write_text(src_md + "\nDRIFT\n", encoding="utf-8")
            rep_drift = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            self.assertTrue(any(f["severity"] == "warning" and "漂移" in f["message"] for f in _codes(rep_drift, "C01")))

    def test_c02_trigger_collision_and_priority(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_clean_workspace(Path(td))
            reg_d = yaml.safe_load((p["sop"] / "registry.yaml").read_text(encoding="utf-8"))
            reg_d["skills"][2]["triggers"].append("第一阶段")
            (p["sop"] / "registry.yaml").write_text(yaml.safe_dump(reg_d, allow_unicode=True), encoding="utf-8")
            rep = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            self.assertTrue(any(f["severity"] == "error" for f in _codes(rep, "C02")))
            # 加优先级后消除撞车
            reg_d["skills"][1]["trigger_priority"] = 10
            (p["sop"] / "registry.yaml").write_text(yaml.safe_dump(reg_d, allow_unicode=True), encoding="utf-8")
            rep2 = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            self.assertEqual(_codes(rep2, "C02"), [])

    def test_c03_and_c04_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_clean_workspace(Path(td))
            reg_d = yaml.safe_load((p["sop"] / "registry.yaml").read_text(encoding="utf-8"))
            reg_d["skills"][2]["produces"].append("out/{ep}/a.json")  # C03 overlap
            reg_d["skills"][1]["consumes"] = ["out/{ep}/missing.json", "out/{ep}/b.json"]  # C04 missing + downstream
            (p["sop"] / "registry.yaml").write_text(yaml.safe_dump(reg_d, allow_unicode=True), encoding="utf-8")
            rep = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            self.assertGreaterEqual(len(_codes(rep, "C03")), 1)
            c04 = _codes(rep, "C04")
            self.assertTrue(any("输入断供" in f["message"] for f in c04))
            self.assertTrue(any("时序倒挂" in f["message"] for f in c04))

    def test_c05_invalid_slot_and_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_clean_workspace(Path(td))
            (p["ws"] / ".agents" / "skills" / "ext-x").mkdir()
            (p["ws"] / ".agents" / "skills" / "ext-x" / "SKILL.md").write_text("# ext\n", encoding="utf-8")
            reg_d = yaml.safe_load((p["sop"] / "registry.yaml").read_text(encoding="utf-8"))
            reg_d["skills"][1]["calls"] = ["skill-b"]
            reg_d["skills"][2]["calls"] = ["skill-a"]  # cycle
            reg_d["skills"].append({"id": "ext-x", "path": ".agents/skills/ext-x", "role": "extension", "scope": "sop", "status": "active", "insert": {"after": "NO_SUCH_STATE", "before": "P1_START"}, "done_when": []})
            (p["sop"] / "registry.yaml").write_text(yaml.safe_dump(reg_d, allow_unicode=True), encoding="utf-8")
            rep = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            c05 = _codes(rep, "C05")
            self.assertTrue(any("出现环" in f["message"] for f in c05))
            self.assertTrue(any("不存在状态" in f["message"] for f in c05))
            self.assertTrue(any("done_when" in f["message"] for f in c05))

    def test_c06_model_ref_and_sunset_window(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_clean_workspace(Path(td))
            mod_d = yaml.safe_load((p["sop"] / "models.yaml").read_text(encoding="utf-8"))
            mod_d["roles"]["video.main"]["use"] = "omni-flash"  # sunset 2026-12-05
            (p["sop"] / "models.yaml").write_text(yaml.safe_dump(mod_d, allow_unicode=True), encoding="utf-8")
            # 7 天内 -> warning
            rep_w = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-30")
            self.assertTrue(any(f["severity"] == "warning" for f in _codes(rep_w, "C06")))
            # 到期当天 -> error
            rep_e = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-12-05")
            self.assertTrue(any(f["severity"] == "error" for f in _codes(rep_e, "C06")))

    def test_c07_c08_c09_c10_and_auto_block_exempt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_clean_workspace(Path(td))
            (p["ws"] / ".agents" / "skills" / "unregistered-sk").mkdir()
            (p["ws"] / ".agents" / "skills" / "skill-a" / "SKILL.md").write_text(
                "# skill-a\n"
                "<!-- SOP:BEGIN models -->\nOmni Flash 1.2\n<!-- SOP:END -->\n"
                "直接使用 Omni Flash 1.2 和 imagen4\n"
                "严禁使用 imagen4 与停用 LatentSync\n"
                "推荐使用 LatentSync 对口型\n"
                "[坏链接](./not_exist.md)\n",
                encoding="utf-8",
            )
            (p["ws"] / "AGENTS.md").write_text("# AGENTS\n`P1_START` `P2_END` `P2_BOGUS_STATE`\n", encoding="utf-8")
            rep = lint.run_lint(workspace_root=p["ws"], sop_dir=p["sop"], global_skills_dir=p["gl"], release_dir="", as_of_date="2026-11-27")
            c07 = _codes(rep, "C07")
            self.assertEqual(len([f for f in c07 if f["severity"] == "warning"]), 1)  # auto-block skipped!
            self.assertEqual(len([f for f in c07 if f["severity"] == "error"]), 1)  # imagen4 positive hit only
            self.assertEqual(len(_codes(rep, "C08")), 1)  # LatentSync positive hit only
            self.assertTrue(any("P2_BOGUS_STATE" in f["message"] for f in _codes(rep, "C09")))
            c10 = _codes(rep, "C10")
            self.assertTrue(any("未登记 Skill" in f["message"] for f in c10))
            self.assertTrue(any("断链" in f["message"] for f in c10))

    def test_cli_json_schema_on_real_workspace(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "sop_lint.py"), "--as-of", "2026-11-27", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        data = json.loads(proc.stdout)
        self.assertEqual(set(data["summary"]["by_check"].keys()), {c for c, _ in lint.CHECK_META})
        self.assertIn("findings", data)


if __name__ == "__main__":
    unittest.main()
