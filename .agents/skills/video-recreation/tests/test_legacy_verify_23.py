"""将迁移入库的 23 条 V4.7 回归验证接入 unittest 发现机制。"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
VERIFY_SCRIPT = TESTS_DIR / "verify_all_fixes.py"


class TestLegacyVerifyAllFixes23(unittest.TestCase):
    def test_verify_all_fixes_23_passed(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(VERIFY_SCRIPT)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"verify_all_fixes failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("23/23 PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
