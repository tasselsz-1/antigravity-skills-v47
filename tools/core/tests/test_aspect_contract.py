"""tools/core/aspect_contract.py 单元测试（含外部 cwd 导入验证）。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.core.aspect_contract import (
    LockedMasterSpec,
    ProjectPreference,
    detect_project_preference,
    match_video_aspect,
    normalize_aspect_ratio,
    resolve_libtv_aspect,
)


class AspectContractTests(unittest.TestCase):
    def test_01_normalize_aspect_ratio_variants_and_none_distinction(self) -> None:
        self.assertIsNone(normalize_aspect_ratio(None))
        self.assertIsNone(normalize_aspect_ratio(""))
        self.assertIsNone(normalize_aspect_ratio("   "))
        self.assertEqual(normalize_aspect_ratio("16:9"), "16:9")
        self.assertEqual(normalize_aspect_ratio("9：16"), "9:16")
        self.assertEqual(normalize_aspect_ratio("画幅比例：9:16 | 竖屏"), "9:16")
        self.assertEqual(normalize_aspect_ratio("16x9"), "16:9")
        self.assertEqual(normalize_aspect_ratio("auto"), "auto")
        self.assertIsNone(normalize_aspect_ratio("auto", allow_auto=False))
        self.assertIsNone(normalize_aspect_ratio("4:3", strict_two=True))
        self.assertEqual(normalize_aspect_ratio("9:16", strict_two=True), "9:16")
        self.assertEqual(normalize_aspect_ratio("竖屏9：16"), "9:16")
        self.assertEqual(normalize_aspect_ratio(" 16:9 横屏"), "16:9")
        self.assertEqual(normalize_aspect_ratio("21:9"), "21:9")
        # 小数比例完整解析（严禁把 2.35:1 截断误解析成 35:1）
        self.assertEqual(normalize_aspect_ratio("2.35:1"), "2.35:1")
        self.assertEqual(normalize_aspect_ratio("1.85:1"), "1.85:1")
        self.assertEqual(normalize_aspect_ratio("2.0:1"), "2:1")
        self.assertIsNone(normalize_aspect_ratio("2.35:1", strict_two=True))
        self.assertIsNone(normalize_aspect_ratio("1.2.3:1"))
        # 数字边界反例：禁止将 4 位及以上数字粘连串误截断匹配为合法画幅
        self.assertIsNone(normalize_aspect_ratio("1016:9"))
        self.assertIsNone(normalize_aspect_ratio("1016:9", strict_two=True))
        self.assertIsNone(normalize_aspect_ratio("16:9000"))
        self.assertIsNone(normalize_aspect_ratio("16:9000", strict_two=True))
        self.assertIsNone(normalize_aspect_ratio("19200x10800"))

    def test_02_libtv_priority_and_v47_missing_vs_explicit_16x9(self) -> None:
        proj_9x16 = ProjectPreference(aspect_ratio="9:16", source="work_dir.style_and_cast")

        # 1. V4.7 总表未填（None） -> 正确回退到项目 9:16（不被提前填 '16:9' 吞掉）
        r1 = resolve_libtv_aspect(manifest_explicit_aspect=None, project_preference=proj_9x16)
        self.assertEqual(r1.aspect_ratio, "9:16")
        self.assertIn("project_preference", r1.source)
        self.assertFalse(r1.explicit_override)

        # 2. V4.7 总表显式填 '16:9' -> 显式压过项目 9:16
        r2 = resolve_libtv_aspect(manifest_explicit_aspect="16:9", project_preference=proj_9x16)
        self.assertEqual(r2.aspect_ratio, "16:9")
        self.assertEqual(r2.source, "manifest_explicit")
        self.assertTrue(r2.explicit_override)

        # 3. --aspect 压过总表与项目
        r3 = resolve_libtv_aspect(
            shortcut_aspect="9:16",
            manifest_explicit_aspect="16:9",
            project_preference=proj_9x16,
        )
        self.assertEqual(r3.aspect_ratio, "9:16")
        self.assertEqual(r3.source, "shortcut_aspect")

        # 4. --set ratio= / MCP settings 压过 --aspect 且输出显式冲突告警
        r4 = resolve_libtv_aspect(
            explicit_settings_aspect="16:9",
            shortcut_aspect="9:16",
            manifest_explicit_aspect="9:16",
            project_preference=proj_9x16,
        )
        self.assertEqual(r4.aspect_ratio, "16:9")
        self.assertEqual(r4.source, "explicit_settings")
        self.assertTrue(any("ASPECT_OVERRIDE_CONFLICT" in w for w in r4.warnings))

        # 5. 全都未填 -> 默认 16:9
        r5 = resolve_libtv_aspect()
        self.assertEqual(r5.aspect_ratio, "16:9")
        self.assertEqual(r5.source, "default")

    def test_03_detect_project_preference_and_conflict_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pr = Path(td)
            wd = pr / "中间文件" / "在制工作区" / "第01集"
            wd.mkdir(parents=True)
            (pr / "全局设定").mkdir(parents=True)
            (wd / "style_and_cast.json").write_text(
                json.dumps({"aspect_ratio": "9：16"}, ensure_ascii=False), encoding="utf-8"
            )
            (pr / "全局设定" / "全剧世界观与角色注册表.json").write_text(
                json.dumps({"project": {"aspect_ratio": "16:9"}}, ensure_ascii=False), encoding="utf-8"
            )
            pref = detect_project_preference(pr, wd)
            self.assertEqual(pref.aspect_ratio, "9:16")
            self.assertEqual(pref.source, "work_dir.style_and_cast")
            self.assertEqual(len(pref.source_chain), 2)
            self.assertTrue(any("冲突" in w for w in pref.warnings))

    def test_04_match_video_aspect_and_locked_master_spec(self) -> None:
        ok1, inf1 = match_video_aspect(1920, 1080, "16:9")
        self.assertTrue(ok1)
        self.assertEqual(inf1, "16:9")
        ok2, inf2 = match_video_aspect(1920, 1080, "9:16")
        self.assertFalse(ok2)
        self.assertEqual(inf2, "16:9")
        ok3, inf3 = match_video_aspect(1080, 1920, "9:16")
        self.assertTrue(ok3)
        self.assertEqual(inf3, "9:16")
        ok4, inf4 = match_video_aspect(2350, 1000, "2.35:1")
        self.assertTrue(ok4)
        self.assertEqual(inf4, "21:9")
        ok5, inf5 = match_video_aspect(1920, 1080, "2.35:1")
        self.assertFalse(ok5)
        self.assertEqual(inf5, "16:9")

        locked = LockedMasterSpec(aspect_ratio="16:9", width=1920, height=1080, fps=24.0, source="manifest")
        self.assertEqual(locked.width, 1920)
        self.assertEqual(locked.to_dict()["fps"], 24.0)

    def test_05_external_cwd_import_clean(self) -> None:
        """P0-4: 在外部空目录 cwd 下通过 PYTHONPATH 导入 tools.core.aspect_contract 零报错。"""
        with tempfile.TemporaryDirectory() as ext_cwd:
            env = dict(os.environ)
            env["PYTHONPATH"] = str(ROOT)
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "from tools.core.aspect_contract import resolve_libtv_aspect; "
                    "r = resolve_libtv_aspect(shortcut_aspect='9:16'); print(r.aspect_ratio, r.source)",
                ],
                cwd=ext_cwd,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertEqual(proc.stdout.strip(), "9:16 shortcut_aspect")


if __name__ == "__main__":
    unittest.main()
