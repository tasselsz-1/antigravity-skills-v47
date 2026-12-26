"""Isolate official Gemini accounting for test modules using mock clients."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def isolate_official_ledger():
    directory = unittest.enterModuleContext(tempfile.TemporaryDirectory())
    unittest.enterModuleContext(patch.dict(os.environ, {
        "OFFICIAL_GEMINI_USAGE_LEDGER": str(Path(directory) / "official_gemini_usage.jsonl"),
        "OFFICIAL_GEMINI_DAILY_BUDGET_USD": "10",
        "OFFICIAL_GEMINI_EPISODE_BUDGET_USD": "4",
        "OFFICIAL_GEMINI_BUDGET_OVERRIDE": "0",
    }))
