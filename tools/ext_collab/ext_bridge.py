#!/usr/bin/env python3
"""Unified CLI for near-zero AGY quota video-recreation external collaboration."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlencode, urlsplit
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR.parent))

from ext_collab import __version__  # noqa: E402
from ext_collab.common import (  # noqa: E402
    render_resume_md,
    resolve_episode_paths,
    scan_episode_state,
    write_json_atomic,
    write_text_atomic,
)


def _add_episode_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--episode-dir",
        help="单集目录（支持 在制工作区/<第XX集>、分集/<第XX集> 或 原片分析/<第XX集>）",
    )
    parser.add_argument("--project-dir", help="项目根目录（与 --episode 配对使用）")
    parser.add_argument("--episode", help="分集名，如 第01集（与 --project-dir 配对或覆写集名）")
    parser.add_argument(
        "--out-dir",
        help="外协输出目录覆盖路径（默认写入 <在制工作区>/<第XX集>/_ext_handoff）",
    )


def _cmd_status(args: argparse.Namespace) -> int:
    paths = resolve_episode_paths(
        episode_dir=args.episode_dir,
        project_dir=args.project_dir,
        episode=args.episode,
        out_dir=args.out_dir,
    )
    state = scan_episode_state(paths)
    if not args.no_write:
        state_file = write_json_atomic(paths.handoff_dir / "ext_state.json", state)
        resume_file = write_text_atomic(paths.handoff_dir / "RESUME_NOW.md", render_resume_md(state))
        state["written_files"] = [str(state_file), str(resume_file)]

    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print(f"[ext_bridge {__version__}] {state['episode']} -> {state['next_stage']}")
        print(f"说明: {state['next_summary']}")
        print(f"命令: {state['next_command']}")
        if not args.no_write:
            print(f"已落盘: {paths.handoff_dir / 'ext_state.json'}")
            print(f"已落盘: {paths.handoff_dir / 'RESUME_NOW.md'}")
    return 0


def _desk_p2_call(base_url, paths, endpoint, body=None):
    """Send the machine token only to the configured local delivery console."""
    from ext_collab.ext_desk import load_desk_token

    url = urlsplit(base_url)
    if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost")
            or url.username is not None or url.password is not None or url.query
            or url.fragment or url.path not in ("", "/")):
        raise ValueError("--desk-url 必须为本机交付台的 HTTP 根地址")
    headers = {"X-Desk-Token": os.environ.get("EXT_COLLAB_DESK_TOKEN") or load_desk_token(),
               "Content-Type": "application/json"}
    connection = HTTPConnection(url.hostname, url.port, timeout=120)

    def request(path, payload=None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        connection.request("POST" if data is not None else "GET", path, body=data, headers=headers)
        response = connection.getresponse()
        value = json.loads(response.read())
        if response.status >= 400:
            detail = value.get("error", {})
            raise ValueError(f"HTTP {response.status}: {detail.get('code', 'REQUEST_FAILED')}")
        return value

    try:
        session = request("/api/episodes")
        if Path(session["project_dir"]).resolve() != paths.project_dir.resolve():
            raise ValueError("交付台当前项目与 --episode-dir 不一致")
        return request(endpoint + "?" + urlencode({"episode": paths.episode}), body)
    finally:
        connection.close()


def _cmd_p2_autopilot(args: argparse.Namespace) -> int:
    from ext_collab.runtime_core import AutopilotStop, _check_workspace
    from ext_collab.ext_desk import DeskError, safe_path
    from ext_collab.p2_desk import sanitize_text

    try:
        paths = resolve_episode_paths(args.episode_dir, args.project_dir, args.episode)
        if args.command != "p2-autopilot-status":
            _check_workspace(paths)
        if args.command == "p2-enqueue":
            source = safe_path(str(Path(args.package_path).absolute()), (paths.project_dir,))
            body = {"source_path": str(source)}
            if args.assignments_json:
                raw = args.assignments_json.strip()
                if not raw.startswith("{"):
                    raw = Path(raw).read_text(encoding="utf-8-sig")
                assignments = json.loads(raw)
                if not isinstance(assignments, dict):
                    raise ValueError("--assignments-json 须为账号分配对象或其文件路径")
                body["account_assignments"] = assignments
            if getattr(args, "auto_generate", False):
                body["auto_generate"] = True
            if args.desk_url:
                result = _desk_p2_call(args.desk_url, paths, "/api/p2/autopilot/ingest", body)
            else:
                from ext_collab.p2_autopilot import P2Autopilot
                pilot = P2Autopilot(paths)
                try:
                    result = pilot.ingest(**body)
                finally:
                    pilot.close()
        elif args.command == "p2-ledger-sync":
            from ext_collab.p2_asset_ledger import sync_episode_ledger
            result = sync_episode_ledger(paths, gflow_db_path=args.gflow_db_path)
        elif args.desk_url:
            result = _desk_p2_call(args.desk_url, paths, "/api/p2/autopilot/state")
        else:
            from ext_collab.p2_autopilot import P2Autopilot
            pilot = P2Autopilot(paths)
            try:
                result = pilot.state()
            finally:
                pilot.close()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result.get("ok") is False else 0
    except (ValueError, OSError, HTTPException, DeskError, AutopilotStop, RuntimeError) as exc:
        print(sanitize_text(exc), file=sys.stderr)
        return 1


def _try_register_module(subparsers: argparse._SubParsersAction, mod_name: str, *, isolate_syntax_error: bool = False) -> None:
    try:
        mod = importlib.import_module(f"ext_collab.{mod_name}")
    except ModuleNotFoundError as exc:
        if exc.name == f"ext_collab.{mod_name}":
            return
        raise
    except SyntaxError:
        if isolate_syntax_error:
            return
        raise
    reg = getattr(mod, "register_subcommands", None)
    if callable(reg):
        reg(subparsers)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ext_bridge.py",
        description="视频复刻近零 AGY 额度外协桥接 CLI（AI Studio / Flow / Gemini 桌面端 / 本地 Codex）",
    )
    parser.add_argument("--version", action="version", version=f"ext_bridge {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_status = subparsers.add_parser("status", help="纯磁盘扫描单集断点并生成 ext_state.json 与 RESUME_NOW.md")
    _add_episode_args(p_status)
    p_status.add_argument("--no-write", action="store_true", help="仅打印状态，不写入磁盘")
    p_status.add_argument("--json", action="store_true", help="以 JSON 格式输出完整扫描结果")
    p_status.set_defaults(func=_cmd_status)

    for name, description in (
        ("p2-enqueue", "向交付台或本地持久队列投递单集包"),
        ("p2-ledger-sync", "同步全集 P2 定稿与 P4 复用资产台账"),
        ("p2-autopilot-status", "查看当前集自动化队列和账号状态"),
    ):
        command = subparsers.add_parser(name, help=description)
        command.add_argument("--episode-dir", help="单集目录")
        command.add_argument("--project-dir", help="项目根目录，与 --episode 配合")
        command.add_argument("--episode", help="分集名称")
        if name != "p2-ledger-sync":
            command.add_argument("--desk-url", help="本机交付台 HTTP 根地址")
        else:
            command.add_argument("--gflow-db-path", help="可选，只读 gflow.db 路径")
        if name == "p2-enqueue":
            command.add_argument("--package-path", required=True, help="项目内 ZIP 或目录")
            command.add_argument("--assignments-json", help="账号分配 JSON 或其文件路径")
            command.add_argument("--auto-generate", action="store_true",
                                 help="入队时开启单号顺序 Flow 自动生图（遇错即停零绕过）")
        command.set_defaults(func=_cmd_p2_autopilot)

    _try_register_module(subparsers, "p1_ops")
    _try_register_module(subparsers, "p1_w4")
    _try_register_module(subparsers, "p2_ops")
    _try_register_module(subparsers, "runtime_core")
    _try_register_module(subparsers, "ext_desk")
    _try_register_module(subparsers, "historical_9x16", isolate_syntax_error=True)
    _try_register_module(subparsers, "ab_split_qc", isolate_syntax_error=True)
    _try_register_module(subparsers, "supervisor_bridge")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    # Keep redirected JSON machine-readable on Windows regardless of the console code page.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
