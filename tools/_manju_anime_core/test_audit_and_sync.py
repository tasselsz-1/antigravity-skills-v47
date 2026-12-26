#!/usr/bin/env python3
"""Offline regression tests for single-source _manju_anime_core.audit_and_sync
and both skill forwarding wrappers (kids-science-script & anime-s1-script).
"""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[1]
WORKSPACE_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from _manju_anime_core import audit_and_sync as core_mod  # noqa: E402

KIDS_WRAPPER = WORKSPACE_ROOT / ".agents" / "skills" / "kids-science-script" / "scripts" / "audit_and_sync.py"
S1_WRAPPER = WORKSPACE_ROOT / ".agents" / "skills" / "anime-s1-script" / "scripts" / "audit_and_sync.py"


def _load_module_from_path(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_valid_episode_md() -> str:
    """Build a minimal 1-episode, 12x15s V2-compliant kids science script."""
    lines = [
        "# 第一卷（EP01）",
        "",
        "## 第 1 集：为什么冰块会浮在水面上",
        "- **出场角色**：示例主角A、示例吉祥物小问",
        "",
    ]
    for seg in range(1, 13):
        if seg == 4:
            lines.extend([
                "**【第 4 段 0:45-1:00】提出问题与召唤**",
                "- **【画面/动作】** 纯实景无卡通图卡：示例主角A指着透明水杯里浮在顶端的冰块，好奇眨眼面向镜头。",
                "- **【对白】** 示例主角A：“奇怪，同样都是水变出来的冰块，为什么会稳稳浮在水面上不沉下去呢？让我们请出——示例吉祥物小问！”",
                "- **【音效/互动】** 轻快木琴上扬音。",
                "",
            ])
        elif seg == 5:
            lines.extend([
                "**【第 5 段 1:00-1:15】互动猜想时刻**",
                "- **【画面/动作】** ① 直接切偏近景（暖白背景只有示例吉祥物小问，无人类），小问伴随“小问！”魔法星光从最左侧飞入，眨眨大眼环顾四周；② 小问悬停轻晃闪烁星光，空中“啵啵啵”依次跳出三张圆角卡通图卡（每张卡片下方附带清晰选项标 A / B / C：A 冰块变胖变轻 / B 水杯里有磁铁 / C 冰块长了翅膀）向观众互动；③ 切入并锁定固定机位——三张大号 A/B/C 卡片居中横向放大占视觉主位、小小问缩小退居底角不占主位，锁定画面配合口播依次呈现 A 发光-变暗 → B 发光-变暗 → C 发光-变暗。",
                "- **【对白】** 示例吉祥物小问：“小朋友，你觉得冰块浮起来是因为什么呢？大声说出来！A，冰块变胖变轻！B，水杯里有磁铁！C，冰块长了翅膀！”",
                "- **【音效/互动】** **【问号小精灵互动时刻 · A/B/C 依次发光】** 魔法星光“小问！” + 弹出图卡“啵啵啵” + A、B、C 卡片依次发光-变暗三声清脆提示音。",
                "",
            ])
        elif seg == 6:
            lines.extend([
                "**【第 6 段 1:15-1:30】逐一验证猜想**",
                "- **【画面/动作】** ① 示例主角A拿起透明水杯左右看没有磁铁；② 放大看冰块边角光滑没有翅膀；③ 对比结冰前后的刻度线发现冰块膨胀；④ 三画面汇合锁定正确答案。",
                "- **【对白】** 示例主角A：“你看水杯里没有磁铁，冰块也没有翅膀，但是水结成冰以后体积变大了，相同大小比水更轻！”",
                "- **【音效/互动】** 清脆答对叮声与欢呼声。",
                "",
            ])
        else:
            lines.extend([
                f"**【第 {seg} 段】正常剧情段**",
                f"- **【画面/动作】** 示例主角A在阳光明亮的桌前仔细观察水杯里的冰块变化（第 {seg} 段动作）。",
                f"- **【对白】** 示例主角A：“大家快看透明水杯里的冰块，它正稳稳浮在水面上轻轻晃动，我们一起量量它的水位高度吧！”",
                "- **【音效/互动】** 轻快背景音乐与清脆水声。",
                "",
            ])
    return "\n".join(lines) + "\n"


def _make_valid_bible_md() -> str:
    return (
        "# 00_项目策划与设定总纲\n\n"
        "- 主角：示例主角A\n"
        "- 吉祥物：示例吉祥物小问\n"
        "- 安全守则：严禁毒气、爆炸、暴力词汇。\n"
    )


class TestAuditAndSyncSingleSource(unittest.TestCase):
    def test_wrappers_delegate_to_single_source_core(self) -> None:
        self.assertTrue(KIDS_WRAPPER.is_file(), f"Missing {KIDS_WRAPPER}")
        self.assertTrue(S1_WRAPPER.is_file(), f"Missing {S1_WRAPPER}")

        # Verify thin wrapper size (< 60 lines, no duplicated business logic)
        for wrapper in (KIDS_WRAPPER, S1_WRAPPER):
            lines = wrapper.read_text(encoding="utf-8").splitlines()
            self.assertLess(len(lines), 60, f"Wrapper too large (possible duplicated logic): {wrapper}")
            self.assertIn("_manju_anime_core.audit_and_sync", "\n".join(lines))

        kids_mod = _load_module_from_path("_test_kids_wrapper", KIDS_WRAPPER)
        s1_mod = _load_module_from_path("_test_s1_wrapper", S1_WRAPPER)

        for sym in (
            "DEFAULT_CONFIG",
            "PUNCT_STRIP_RE",
            "load_config",
            "discover_files",
            "read_text_and_meta",
            "count_spoken_chars",
            "sync_master",
            "audit_project",
            "build_parser",
            "main",
        ):
            self.assertIs(getattr(kids_mod, sym), getattr(core_mod, sym), f"kids wrapper mismatch for {sym}")
            self.assertIs(getattr(s1_mod, sym), getattr(core_mod, sym), f"s1 wrapper mismatch for {sym}")

    def test_count_spoken_chars_and_load_config(self) -> None:
        dlg = "示例主角A：“小朋友，快看！A、B、C！”"
        self.assertEqual(core_mod.count_spoken_chars(dlg), 8)

        with tempfile.TemporaryDirectory() as td:
            proj = Path(td)
            (proj / ".script_audit.json").write_text(
                json.dumps({"protagonist": "周小宇", "normal_max_chars": 60}, ensure_ascii=False),
                encoding="utf-8",
            )
            parser = core_mod.build_parser()
            args = parser.parse_args(["audit", str(proj), "--max-chars", "50", "--team-callers", "周小宇,示例主角A"])
            cfg = core_mod.load_config(proj, args)
            self.assertEqual(cfg["protagonist"], "周小宇")
            self.assertEqual(cfg["normal_max_chars"], 50)
            self.assertEqual(cfg["team_callers"], ["周小宇", "示例主角A"])

    def test_sync_and_audit_clean_project_via_both_wrappers_cli(self) -> None:
        for wrapper in (KIDS_WRAPPER, S1_WRAPPER):
            with tempfile.TemporaryDirectory() as td:
                proj = Path(td)
                (proj / "00_项目策划与设定总纲.md").write_text(_make_valid_bible_md(), encoding="utf-8")
                (proj / "01_第一卷.md").write_text(_make_valid_episode_md(), encoding="utf-8")

                proc_sync = subprocess.run(
                    [sys.executable, "-B", str(wrapper), "sync", str(proj)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.assertEqual(
                    proc_sync.returncode,
                    0,
                    f"sync failed for {wrapper}:\nSTDOUT:\n{proc_sync.stdout}\nSTDERR:\n{proc_sync.stderr}",
                )
                master = proj / "完整合集_1集剧本总稿.md"
                self.assertTrue(master.is_file())
                raw_master = master.read_bytes()
                self.assertFalse(raw_master.startswith(b"\xef\xbb\xbf"))
                self.assertIn(b"\r\n", raw_master)

                proc_audit = subprocess.run(
                    [sys.executable, "-B", str(wrapper), "audit", str(proj)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.assertEqual(
                    proc_audit.returncode,
                    0,
                    f"audit failed for {wrapper}:\nSTDOUT:\n{proc_audit.stdout}\nSTDERR:\n{proc_audit.stderr}",
                )
                self.assertIn("Hard Errors: 0", proc_audit.stdout)

    def test_audit_detects_missing_master_stale_and_controversial_words(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td)
            (proj / "00_项目策划与设定总纲.md").write_text(_make_valid_bible_md(), encoding="utf-8")
            bad_ep = _make_valid_episode_md().replace("好奇眨眼面向镜头", "看着思考墙并且拿出炸弹")
            (proj / "01_第一卷.md").write_text(bad_ep, encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = core_mod.main(["audit", str(proj)])
            out = buf.getvalue()
            self.assertEqual(rc, 1)
            self.assertIn("未找到 完整合集_*剧本总稿.md", out)
            self.assertIn("旧思考墙称呼", out)
            self.assertIn("毒害/生化/爆炸联想词", out)

    def test_audit_detects_missing_spoken_abc_in_s05(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td)
            (proj / "00_项目策划与设定总纲.md").write_text(_make_valid_bible_md(), encoding="utf-8")
            bad_ep = _make_valid_episode_md().replace(
                "A，冰块变胖变轻！B，水杯里有磁铁！C，冰块长了翅膀！",
                "大家仔细看看图卡猜猜看吧！",
            )
            (proj / "01_第一卷.md").write_text(bad_ep, encoding="utf-8")
            core_mod.sync_master(proj)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = core_mod.main(["audit", str(proj)])
            out = buf.getvalue()
            self.assertEqual(rc, 1)
            self.assertIn("对白未口头念出 A/B/C 选项", out)


if __name__ == "__main__":
    unittest.main()
