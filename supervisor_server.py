#!/usr/bin/env python3
"""Gemini 网页端 Supervisor MCP 顶层兼容启动入口（`supervisor_server.py`）。

直接委托本分支 `tools.supervisor_mcp.server:main` 启动 OAuth 2.1 StreamableHTTP MCP 服务：
- 自动以本代码树根目录作为默认 `SUPERVISOR_WORKSPACE_ROOT`（可用环境变量覆盖）；
- `gflow` 生图/生视频保留在本地执行，不由本服务远程托管；
- 默认以 Gemini 网页端原生视觉（`web_vision_first`）与白名单本地脚本为主。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SUPERVISOR_WORKSPACE_ROOT", str(ROOT))

from tools.supervisor_mcp.server import build_app, main  # noqa: E402

__all__ = ["build_app", "main"]

if __name__ == "__main__":
    main()
