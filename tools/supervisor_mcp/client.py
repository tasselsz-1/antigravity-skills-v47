#!/usr/bin/env python3
"""Zero-quota unified Supervisor dispatch & status client (stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_LOCAL_SUPERVISOR_URL = "http://127.0.0.1:8000"


def resolve_endpoint(url: str = "", key: str = "") -> tuple[str, str]:
    resolved_url = (
        url.strip()
        or os.environ.get("SUPERVISOR_URL", "").strip()
        or os.environ.get("SUPERVISOR_LOCAL_URL", "").strip()
        or DEFAULT_LOCAL_SUPERVISOR_URL
    ).rstrip("/")
    resolved_key = key.strip() or os.environ.get("AGY_INGEST_KEY", "").strip()
    return resolved_url, resolved_key


def http_json(
    method: str,
    url: str,
    api_key: str,
    data: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    body = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-AGY-Key"] = api_key
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def submit_job(
    *,
    job_id: str,
    title: str = "",
    payload: dict[str, Any] | None = None,
    job_type: str = "generic",
    work_dir: str = "",
    episode_dir: str = "",
    review_mode: str = "web_vision_first",
    require_review_gate: bool = False,
    max_retries: int = 2,
    stage: str = "PENDING",
    url: str = "",
    key: str = "",
    timeout: float = 20.0,
) -> dict[str, Any]:
    base, api_key = resolve_endpoint(url, key)
    if not api_key:
        raise ValueError("缺少 AGY_INGEST_KEY（请通过 --key 或环境变量 AGY_INGEST_KEY 提供）")
    body = {
        "job_id": job_id,
        "title": title or job_id,
        "job_type": job_type,
        "work_dir": work_dir,
        "episode_dir": episode_dir,
        "review_mode": review_mode,
        "require_review_gate": bool(require_review_gate),
        "max_retries": int(max_retries),
        "stage": stage,
        "payload": payload or {},
    }
    return http_json("POST", f"{base}/api/jobs", api_key, body, timeout=timeout)


def get_job_status(job_id: str, *, url: str = "", key: str = "", timeout: float = 20.0) -> dict[str, Any]:
    base, api_key = resolve_endpoint(url, key)
    if not api_key:
        raise ValueError("缺少 AGY_INGEST_KEY")
    encoded = urllib.parse.quote(job_id, safe="")
    return http_json("GET", f"{base}/api/jobs/{encoded}", api_key, timeout=timeout)


def list_jobs(
    *,
    include_closed: bool = False,
    job_type: str = "",
    limit: int = 20,
    url: str = "",
    key: str = "",
    timeout: float = 20.0,
) -> dict[str, Any]:
    base, api_key = resolve_endpoint(url, key)
    if not api_key:
        raise ValueError("缺少 AGY_INGEST_KEY")
    qs = urllib.parse.urlencode(
        {
            "include_closed": "1" if include_closed else "0",
            "job_type": job_type,
            "limit": str(limit),
        }
    )
    return http_json("GET", f"{base}/api/jobs?{qs}", api_key, timeout=timeout)


def send_heartbeat(
    job_id: str,
    *,
    summary: str | None = None,
    stage: str | None = None,
    url: str = "",
    key: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    base, api_key = resolve_endpoint(url, key)
    if not api_key:
        raise ValueError("缺少 AGY_INGEST_KEY")
    encoded = urllib.parse.quote(job_id, safe="")
    body: dict[str, Any] = {}
    if summary is not None:
        body["summary"] = summary
    if stage is not None:
        body["stage"] = stage
    return http_json("POST", f"{base}/api/jobs/{encoded}/heartbeat", api_key, body, timeout=timeout)


def notify_supervisor_job(
    *,
    job_id: str,
    title: str,
    job_type: str,
    payload: dict[str, Any] | None = None,
    work_dir: str = "",
    episode_dir: str = "",
    review_mode: str = "web_vision_first",
    require_review_gate: bool = True,
    stage: str = "READY_FOR_QC",
    url: str = "",
    key: str = "",
    best_effort: bool = True,
) -> dict[str, Any]:
    """Best-effort dispatch hook used by local runners so offline Supervisor never breaks primary work."""
    resolved_url, resolved_key = resolve_endpoint(url, key)
    if not resolved_key:
        if best_effort:
            return {"skipped": True, "reason": "AGY_INGEST_KEY 未配置"}
        raise ValueError("AGY_INGEST_KEY 未配置")
    try:
        return submit_job(
            job_id=job_id,
            title=title,
            payload=payload or {},
            job_type=job_type,
            work_dir=work_dir,
            episode_dir=episode_dir,
            review_mode=review_mode,
            require_review_gate=require_review_gate,
            stage=stage,
            url=resolved_url,
            key=resolved_key,
            timeout=10.0,
        )
    except Exception as exc:
        if best_effort:
            return {"skipped": True, "reason": f"Supervisor 暂不可达: {exc}"}
        raise


def _load_payload(payload_str: str | None, payload_file: str | None) -> dict[str, Any]:
    if payload_file:
        p = Path(payload_file)
        if not p.is_file():
            raise FileNotFoundError(f"payload 文件不存在: {p}")
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    elif payload_str:
        data = json.loads(payload_str)
    else:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("payload 必须是 JSON 对象")
    return data


def _add_conn_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--url", default="", help="Supervisor 基址（默认 SUPERVISOR_URL 或 http://127.0.0.1:8000）")
    parser.add_argument("--key", default="", help="X-AGY-Key（默认环境变量 AGY_INGEST_KEY）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AGY / 本地脚本统一 0 额度发包与网页端监察回流客户端")
    sub = parser.add_subparsers(dest="action", required=True)

    # 1. Generic submit (compatible with supervisor.md --payload-file)
    p_sub = sub.add_parser("submit", help="通用任务发包（支持 --payload 与 --payload-file）")
    _add_conn_args(p_sub)
    p_sub.add_argument("--job-id", required=True)
    p_sub.add_argument("--title", default="")
    p_sub.add_argument("--payload", default=None, help="JSON 字符串")
    p_sub.add_argument("--payload-file", default=None, help="UTF-8 JSON 文件路径（推荐，避免 Windows 引号转义）")
    p_sub.add_argument("--job-type", default="generic")
    p_sub.add_argument("--work-dir", default="")
    p_sub.add_argument("--episode-dir", default="")
    p_sub.add_argument("--review-mode", default="web_vision_first", choices=["web_vision_first", "api_vision_only", "text_only"])
    p_sub.add_argument("--require-review-gate", action="store_true", help="开启审核硬门禁（须通过 submit_review_decision 方可 DONE）")
    p_sub.add_argument("--max-retries", type=int, default=2)
    p_sub.add_argument("--stage", default="PENDING")

    # 2. Video recreation 0agy / historical_9x16 dispatch
    p_ext = sub.add_parser("dispatch-ext", help="视频复刻 0agy / historical_9x16 发包并交网页端监察审核")
    _add_conn_args(p_ext)
    p_ext.add_argument("--job-id", default="", help="留空自动生成")
    p_ext.add_argument("--title", default="")
    p_ext.add_argument("--episode-dir", default="")
    p_ext.add_argument("--work-dir", default="")
    p_ext.add_argument("--profile", default="ext_collab", choices=["ext_collab", "historical_9x16"])
    p_ext.add_argument("--review-mode", default="web_vision_first", choices=["web_vision_first", "api_vision_only", "text_only"])
    p_ext.add_argument("--stage", default="IN_PROGRESS")
    p_ext.add_argument("--no-review-gate", action="store_true", help="关闭硬门禁（默认开启）")
    p_ext.add_argument("--log-path", default="")

    # 3. Batch runner dispatch (libtv)
    p_bat = sub.add_parser("dispatch-batch", help="批量跑批（libtv）发包监察（gflow 保留在本地运行）")
    _add_conn_args(p_bat)
    p_bat.add_argument("--runner", required=True, choices=["libtv"])
    p_bat.add_argument("--work-dir", required=True)
    p_bat.add_argument("--job-id", default="")
    p_bat.add_argument("--title", default="")
    p_bat.add_argument("--review-mode", default="web_vision_first", choices=["web_vision_first", "api_vision_only", "text_only"])
    p_bat.add_argument("--stage", default="IN_PROGRESS")
    p_bat.add_argument("--log-path", default="")

    # 4. Codex / worker_dispatch code delivery dispatch
    p_cdx = sub.add_parser("dispatch-codex", help="后端/代码工单（codex_sol / worker_dispatch）发包并交网页端自动验收")
    _add_conn_args(p_cdx)
    p_cdx.add_argument("--kind", default="codex_sol", choices=["codex_sol", "worker_dispatch"])
    p_cdx.add_argument("--sol-job-id", default="", help="codex_sol 运行 ID（如 sol_run_...）")
    p_cdx.add_argument("--work-dir", default="", help="codex_sol 目录或工单工作目录")
    p_cdx.add_argument("--out-file", default="", help="worker_dispatch 产物文件路径")
    p_cdx.add_argument("--test-dir", default="", help="建议网页端触发 run_unittest 验收的测试目录")
    p_cdx.add_argument("--job-id", default="")
    p_cdx.add_argument("--title", default="")
    p_cdx.add_argument("--stage", default="IN_PROGRESS")

    # 5. Status / list / heartbeat
    p_stat = sub.add_parser("status", help="查询任务阶段、步骤日志与网页端审核结论")
    _add_conn_args(p_stat)
    p_stat.add_argument("--job-id", required=True)

    p_list = sub.add_parser("list", help="列出任务队列")
    _add_conn_args(p_list)
    p_list.add_argument("--include-closed", action="store_true")
    p_list.add_argument("--job-type", default="")
    p_list.add_argument("--limit", type=int, default=20)

    p_hb = sub.add_parser("heartbeat", help="上报长任务心跳与摘要")
    _add_conn_args(p_hb)
    p_hb.add_argument("--job-id", required=True)
    p_hb.add_argument("--summary", default=None)
    p_hb.add_argument("--stage", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.action == "submit":
            payload = _load_payload(args.payload, args.payload_file)
            res = submit_job(
                job_id=args.job_id,
                title=args.title or args.job_id,
                payload=payload,
                job_type=args.job_type,
                work_dir=args.work_dir,
                episode_dir=args.episode_dir,
                review_mode=args.review_mode,
                require_review_gate=args.require_review_gate,
                max_retries=args.max_retries,
                stage=args.stage,
                url=args.url,
                key=args.key,
            )
        elif args.action == "dispatch-ext":
            if not (args.episode_dir or args.work_dir):
                raise ValueError("dispatch-ext 至少需提供 --episode-dir 或 --work-dir")
            target_name = Path(args.work_dir or args.episode_dir).name
            jid = args.job_id or f"{args.profile}_{target_name}_{int(time.time())}"
            res = submit_job(
                job_id=jid,
                title=args.title or f"[{args.profile}] {target_name} 自动监察与审核",
                job_type=args.profile,
                work_dir=args.work_dir,
                episode_dir=args.episode_dir,
                review_mode=args.review_mode,
                require_review_gate=not args.no_review_gate,
                stage=args.stage,
                payload={"profile": args.profile, "log_path": args.log_path},
                url=args.url,
                key=args.key,
            )
        elif args.action == "dispatch-batch":
            target_name = Path(args.work_dir).name
            jid = args.job_id or f"{args.runner}_{target_name}_{int(time.time())}"
            res = submit_job(
                job_id=jid,
                title=args.title or f"[{args.runner}] {target_name} 批量跑批监察",
                job_type=args.runner,
                work_dir=args.work_dir,
                review_mode=args.review_mode,
                require_review_gate=True,
                stage=args.stage,
                payload={"runner": args.runner, "log_path": args.log_path},
                url=args.url,
                key=args.key,
            )
        elif args.action == "dispatch-codex":
            ident = args.sol_job_id or Path(args.work_dir or args.out_file or "delivery").name
            jid = args.job_id or f"{args.kind}_{ident}"
            res = submit_job(
                job_id=jid,
                title=args.title or f"[{args.kind}] {ident} 代码交付自动验收",
                job_type=args.kind,
                work_dir=args.work_dir,
                review_mode="text_only",
                require_review_gate=True,
                stage=args.stage,
                payload={
                    "sol_job_id": args.sol_job_id,
                    "out_file": args.out_file,
                    "test_dir": args.test_dir,
                },
                url=args.url,
                key=args.key,
            )
        elif args.action == "status":
            res = get_job_status(args.job_id, url=args.url, key=args.key)
        elif args.action == "list":
            res = list_jobs(
                include_closed=args.include_closed,
                job_type=args.job_type,
                limit=args.limit,
                url=args.url,
                key=args.key,
            )
        elif args.action == "heartbeat":
            res = send_heartbeat(
                args.job_id,
                summary=args.summary,
                stage=args.stage,
                url=args.url,
                key=args.key,
            )
        else:
            raise ValueError(f"未知子命令: {args.action}")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        print(f"[HTTP {exc.code}] {err_body}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"[网络错误] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
