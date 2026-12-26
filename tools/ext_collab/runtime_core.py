"""Shared runtime primitives and active channel doctor CLIs for tools.ext_collab.

Extracted from the archived Gen-2 P1 autopilot (`_archive_legacy/ext_autopilot.py`)
so live modules (`ext_bridge`, `ext_desk`, `multi_episode`, `p2_autopilot`) remain
completely decoupled from retired Chrome CDP / Gemini-relay / Gen-2 P1 automation.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from ext_collab.adapters.base import AdapterStopError
from ext_collab.autopilot_state import Checkpoint

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BRIDGE = HERE / "ext_bridge.py"
BATCH_OPS = ROOT / ".agents" / "skills" / "video-recreation" / "scripts" / "batch_ops.py"
PILOT = ROOT / "pilot_test" / "pilot_v46_p1p2"

GEMINI_RELAY_DEPRECATED = (
    "DEPRECATED: gemini_relay 已停用，请使用 --qc-backend openai_api "
    "· gpt-6.3-astra（openai-compatible-gateway 私有配置共享并发池与单工作区预算）"
)
CHROME_AUTOMATION_ARCHIVED = (
    "ARCHIVED: chrome_gemini / chrome_aistudio 浏览器自动操控已归档至 "
    "tools/ext_collab/_archive_legacy/，请使用 openai_api 或 desktop_assist。"
)
GEN2_AUTOPILOT_ARCHIVED = (
    "ARCHIVED: 二代 P1 ext_autopilot / autopilot-repair 已归档至 "
    "tools/ext_collab/_archive_legacy/；历史片双流派请走 V2 hist-cut/hist-run/hist-patch，"
    "常规改名短剧请走一代手工打包 pack-w2/pack-w3/validate-p1/build-w4。"
)


class AutopilotStop(RuntimeError):
    """Structured operational stop exception shared across ext_collab CLIs."""

    def __init__(self, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.code = str(code)
        self.details = details


def main_python() -> str:
    """Use the installed main-chain Python, not an isolated venv wrapper."""
    return os.environ.get("EXT_COLLAB_MAIN_PYTHON") or getattr(sys, "_base_executable", sys.executable)


def run_command(argv) -> subprocess.CompletedProcess[str]:
    """Run a child command under the repo root with deterministic UTF-8 env."""
    return subprocess.run(
        [str(arg) for arg in argv],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"},
    )


def _contains(directory: Path, path: Path) -> bool:
    resolved = path.resolve()
    return directory == resolved or directory in resolved.parents


def _check_workspace(paths) -> None:
    if any(_contains(PILOT.resolve(), path) for path in (paths.work_dir, paths.handoff_dir, paths.project_dir)):
        raise AutopilotStop("READ_ONLY_PILOT", "保护样例只允许使用 --dry-run")


def _checkpoint(paths) -> Checkpoint:
    return Checkpoint(paths.handoff_dir / "autopilot" / "checkpoint.json", str(paths.work_dir))


def _emit(args, payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=True, indent=2) if getattr(args, "json", False) else payload)


def _cmd_doctor_api(args) -> int:
    from ext_collab.adapters.gemini_api_adapter import GeminiApiAdapter

    try:
        payload = GeminiApiAdapter(args.api_model, proxy_server=args.api_proxy).doctor()
    except (AdapterStopError, OSError, ValueError) as exc:
        payload = {
            "passed": False,
            "backend": "gemini_api",
            "code": str(getattr(exc, "code", type(exc).__name__)),
            "reason": str(exc),
        }
    _emit(args, payload)
    return 0 if payload["passed"] else 1


def _cmd_doctor_openai(args) -> int:
    from ext_collab.adapters.openai_api_adapter import OpenAIApiAdapter

    try:
        payload = OpenAIApiAdapter(args.qc_model).doctor()
    except (AdapterStopError, OSError, ValueError) as exc:
        payload = {
            "passed": False,
            "backend": "openai_api",
            "code": str(getattr(exc, "code", type(exc).__name__)),
            "reason": str(exc),
        }
    _emit(args, payload)
    return 0 if payload["passed"] else 1


def _cmd_doctor_secondary_api(args) -> int:
    from ext_collab.adapters.secondary_api_adapter import SecondaryApiAdapter

    try:
        payload = SecondaryApiAdapter(args.qc_model).doctor()
    except (AdapterStopError, OSError, ValueError) as exc:
        payload = {
            "passed": False,
            "backend": "secondary_api",
            "code": str(getattr(exc, "code", type(exc).__name__)),
            "reason": str(exc),
        }
    _emit(args, payload)
    return 0 if payload["passed"] else 1


def register_subcommands(subparsers) -> None:
    """Register active API channel doctor subcommands on ext_bridge.py."""
    openai_doc = subparsers.add_parser(
        "doctor-openai",
        help="巡检 GPT 中转 API（OPENAI_API_KEY，openai-compatible-gateway 私有配置共享并发池与单工作区预算）与模型可用性",
    )
    openai_doc.add_argument("--qc-model", default=os.environ.get("EXT_COLLAB_OPENAI_MODEL"))
    openai_doc.add_argument("--json", action="store_true")
    openai_doc.set_defaults(func=_cmd_doctor_openai)

    secondary_api_doc = subparsers.add_parser(
        "doctor-secondary",
        help="巡检 SecondaryAPI 独立 API（SECONDARY_API_KEY，api.secondary-gateway.example Responses 协议 + 独立并发池（私有配置））与模型可用性",
    )
    secondary_api_doc.add_argument("--qc-model", default=os.environ.get("EXT_COLLAB_SECONDARY_MODEL"))
    secondary_api_doc.add_argument("--json", action="store_true")
    secondary_api_doc.set_defaults(func=_cmd_doctor_secondary_api)

    api_doc = subparsers.add_parser(
        "doctor-api",
        help="巡检官方 Gemini API（GEMINI_API_KEY，仅用作原生动态视频拆分，含 FPS 与分辨率）",
    )
    api_doc.add_argument("--api-model", help="官方 Gemini 视频分析模型名（默认 gemini-4-neon / 环境变量 EXT_COLLAB_GEMINI_API_MODEL）")
    api_doc.add_argument("--api-proxy", help="官方 Gemini API 专用代理（可选，默认直连以避免 Windows 代理断连）")
    api_doc.add_argument("--json", action="store_true")
    api_doc.set_defaults(func=_cmd_doctor_api)
