#!/usr/bin/env python3
"""Thin CLI/import forwarding wrapper for single-source audit_and_sync core.

Single source of truth:
  <WORKSPACE_ROOT>/tools/_manju_anime_core/audit_and_sync.py
"""

from __future__ import annotations

import sys
from pathlib import Path

_TOOLS_DIR = str(Path(__file__).resolve().parents[4] / "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from _manju_anime_core.audit_and_sync import (  # noqa: E402,F401
    DEFAULT_CONFIG,
    PUNCT_STRIP_RE,
    audit_project,
    build_parser,
    count_spoken_chars,
    discover_files,
    load_config,
    main,
    read_text_and_meta,
    sync_master,
)

__all__ = [
    "DEFAULT_CONFIG",
    "PUNCT_STRIP_RE",
    "audit_project",
    "build_parser",
    "count_spoken_chars",
    "discover_files",
    "load_config",
    "main",
    "read_text_and_meta",
    "sync_master",
]

if __name__ == "__main__":
    raise SystemExit(main())
