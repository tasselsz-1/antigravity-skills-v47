"""ext_bridge.py subcommand module to submit & inspect web-side Supervisor jobs."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:
    from supervisor_mcp.client import get_job_status, submit_job  # noqa: E402
except ImportError:
    def get_job_status(*_a, **_kw):
        raise RuntimeError("supervisor_mcp is only bundled in the gemini-web branch")
    def submit_job(*_a, **_kw):
        raise RuntimeError("supervisor_mcp is only bundled in the gemini-web branch")


def _cmd_supervise_submit(args: argparse.Namespace) -> int:
    work_dir = args.work_dir or ""
    episode_dir = args.episode_dir or ""
    if not (work_dir or episode_dir):
        print("[错误] 必须提供 --episode-dir 或 --work-dir", file=sys.stderr)
        return 2
    target_name = Path(work_dir or episode_dir).name
    job_type = args.job_type
    job_id = args.job_id or f"{job_type}_{target_name}_{int(time.time())}"
    payload = {
        "source": "ext_bridge",
        "log_path": args.log_path or "",
        "notes": args.notes or "",
    }
    res = submit_job(
        job_id=job_id,
        title=args.title or f"[{job_type}] {target_name} 网页端自动审核与监察",
        payload=payload,
        job_type=job_type,
        work_dir=work_dir,
        episode_dir=episode_dir,
        review_mode=args.review_mode,
        require_review_gate=not args.no_review_gate,
        stage=args.stage,
        url=args.url,
        key=args.key,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_supervise_status(args: argparse.Namespace) -> int:
    res = get_job_status(args.job_id, url=args.url, key=args.key)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def register_subcommands(subparsers: argparse._SubParsersAction) -> None:
    p_sub = subparsers.add_parser(
        "supervise-submit",
        help="将当前剧集/工作目录发包注册到本机 Supervisor MCP，交由 Gemini 网页端自动审核与监察",
    )
    p_sub.add_argument("--episode-dir", default="", help="0agy 单集目录")
    p_sub.add_argument("--work-dir", default="", help="historical_9x16 或跑批工作目录")
    p_sub.add_argument(
        "--job-type",
        default="ext_collab",
        choices=["ext_collab", "historical_9x16", "libtv", "vision_audit", "gpt_task"],
    )
    p_sub.add_argument("--job-id", default="", help="自定义任务 ID（留空自动生成）")
    p_sub.add_argument("--title", default="", help="任务标题")
    p_sub.add_argument(
        "--review-mode",
        default="web_vision_first",
        choices=["web_vision_first", "api_vision_only", "text_only"],
    )
    p_sub.add_argument("--stage", default="IN_PROGRESS")
    p_sub.add_argument("--no-review-gate", action="store_true", help="关闭硬门禁（默认开启）")
    p_sub.add_argument("--log-path", default="", help="可选附加日志路径供网页端读取")
    p_sub.add_argument("--notes", default="", help="可选补充说明")
    p_sub.add_argument("--url", default="", help="Supervisor 基址（默认 SUPERVISOR_URL 或 http://127.0.0.1:8000）")
    p_sub.add_argument("--key", default="", help="X-AGY-Key（默认环境变量 AGY_INGEST_KEY）")
    p_sub.set_defaults(func=_cmd_supervise_submit)

    p_stat = subparsers.add_parser(
        "supervise-status",
        help="拉取 Gemini 网页端对指定任务的最新监察状态与审核结论",
    )
    p_stat.add_argument("--job-id", required=True)
    p_stat.add_argument("--url", default="")
    p_stat.add_argument("--key", default="")
    p_stat.set_defaults(func=_cmd_supervise_status)
