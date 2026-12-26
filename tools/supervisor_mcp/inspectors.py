"""Read-only workspace & job health inspectors across all three dispatch domains."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from .config import SupervisorConfig, ensure_safe_path, redact_secrets

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def _ensure_ext_collab_importable(workspace_root: Path) -> None:
    for candidate in (str(workspace_root), str(workspace_root / "tools")):
        if candidate not in sys.path:
            sys.path.insert(0, candidate)


def _read_json_safe(path: Path) -> dict[str, Any] | list[Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None


def _read_jsonl_records(path: Path, max_lines: int = 2000) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw in lines[-max_lines:]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _tail_text_file(path: Path, max_lines: int = 30, max_chars: int = 3000) -> str:
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    chunk = "\n".join(lines[-max_lines:])
    if len(chunk) > max_chars:
        chunk = chunk[-max_chars:]
    return redact_secrets(chunk)


def _collect_images(directory: Path, limit: int = 24) -> list[str]:
    if not directory.is_dir():
        return []
    imgs = [
        str(p)
        for p in sorted(directory.rglob("*"))
        if p.is_file() and p.suffix.lower() in _IMAGE_EXTS
    ]
    return imgs[:limit]


def list_workspace_files(
    config: SupervisorConfig,
    *,
    directory: str = "",
    pattern: str = "*",
    max_entries: int = 60,
    images_only: bool = False,
) -> dict[str, Any]:
    """Read-only directory browser strictly scoped to whitelisted workspace/Drive roots."""
    max_entries = max(1, min(int(max_entries or 60), 150))
    raw_dir = str(directory or "").strip() or str(config.workspace_root)
    target = ensure_safe_path(raw_dir, config, must_exist=True)
    if not target.is_dir():
        raise ValueError(f"目标路径不是目录: {target}")

    glob_pat = str(pattern or "*").strip() or "*"
    dirs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []

    iterator = target.glob(glob_pat)
    for item in sorted(iterator, key=lambda p: (not p.is_dir(), p.name.lower())):
        if item.name.startswith(".") and glob_pat == "*":
            continue
        try:
            st = item.stat()
        except OSError:
            continue
        if item.is_dir():
            if not images_only:
                dirs.append(
                    {
                        "name": item.name,
                        "path": str(item),
                        "mtime": int(st.st_mtime),
                    }
                )
        elif item.is_file():
            is_img = item.suffix.lower() in _IMAGE_EXTS
            if images_only and not is_img:
                continue
            files.append(
                {
                    "name": item.name,
                    "path": str(item),
                    "size_bytes": st.st_size,
                    "mtime": int(st.st_mtime),
                    "is_image": is_img,
                }
            )
        if len(dirs) + len(files) >= max_entries:
            break

    return {
        "directory": str(target),
        "pattern": glob_pat,
        "images_only": bool(images_only),
        "directories": dirs,
        "files": files,
        "total_returned": len(dirs) + len(files),
        "truncated": (len(dirs) + len(files)) >= max_entries,
    }


def _inspect_ext_collab(job: dict[str, Any], config: SupervisorConfig) -> dict[str, Any]:
    _ensure_ext_collab_importable(config.workspace_root)
    payload = job.get("payload") or {}
    raw_ep = job.get("episode_dir") or payload.get("episode_dir") or job.get("work_dir") or payload.get("work_dir")
    if not raw_ep:
        return {"health": "PENDING", "reason": "未绑定 episode_dir 或 work_dir", "recommended_action": "补充路径或检查任务 payload"}

    ep_path = ensure_safe_path(raw_ep, config, must_exist=False)
    if not ep_path.exists():
        return {"health": "ERROR", "reason": f"剧集目录不存在: {ep_path}", "recommended_action": "核对发包路径"}

    summary: dict[str, Any] = {"episode_dir": str(ep_path)}
    try:
        from ext_collab.common import resolve_episode_paths, scan_episode_state
        from ext_collab.autopilot_state import inspect_episode_lock

        paths = resolve_episode_paths(episode_dir=str(ep_path))
        ext_state = scan_episode_state(paths)
        lock_info = inspect_episode_lock(paths.handoff_dir)
        checkpoint = _read_json_safe(paths.handoff_dir / "autopilot" / "checkpoint.json") or {}
        p1_boards = _collect_images(paths.handoff_dir / "p1_audit", limit=20)
        p2_boards = _collect_images(paths.handoff_dir / "p2_qc", limit=20)
        summary.update(
            {
                "episode": ext_state.get("episode"),
                "next_stage": ext_state.get("next_stage"),
                "next_summary": ext_state.get("next_summary"),
                "next_command": ext_state.get("next_command"),
                "lock": lock_info,
                "checkpoint_stage": checkpoint.get("stage") if isinstance(checkpoint, dict) else None,
                "checkpoint_status": checkpoint.get("status") if isinstance(checkpoint, dict) else None,
                "p1_audit_boards": p1_boards,
                "p2_qc_boards": p2_boards,
            }
        )
        locked = bool(isinstance(lock_info, dict) and lock_info.get("locked") and lock_info.get("alive", True))
        if locked:
            health = "RUNNING_HEALTHY"
            rec = "本地外协进程运行中，继续定时巡检等待落盘"
        elif p1_boards or p2_boards:
            health = "READY_FOR_REVIEW"
            rec = "发现待审图板：若视觉探针支持则调用 fetch_review_images 网页端直审，否则调 ext_run_p2_qc/api_vision 兜底"
        elif str(ext_state.get("next_stage") or "").upper() in {"DONE", "P1_DONE", "P2_DONE"}:
            health = "COMPLETED"
            rec = "当前阶段已完成，核验后推进下一阶段"
        else:
            health = "READY_FOR_REVIEW"
            rec = f"按 ext_state 建议推进: {ext_state.get('next_stage') or 'check_status'}"
        summary["health"] = health
        summary["recommended_action"] = rec
    except Exception as exc:
        summary["health"] = "ERROR"
        summary["error"] = redact_secrets(str(exc))
        summary["recommended_action"] = "检查 ext_collab 目录结构或跑 ext_status"
    return summary


def _inspect_historical_9x16(job: dict[str, Any], config: SupervisorConfig) -> dict[str, Any]:
    payload = job.get("payload") or {}
    raw_dir = job.get("work_dir") or payload.get("work_dir") or job.get("episode_dir") or payload.get("episode_dir")
    if not raw_dir:
        return {"health": "PENDING", "reason": "未绑定 historical_9x16 work_dir"}

    work_dir = ensure_safe_path(raw_dir, config, must_exist=False)
    if not work_dir.exists():
        return {"health": "ERROR", "reason": f"工作目录不存在: {work_dir}"}

    manifest = _read_json_safe(work_dir / "shots_manifest.json")
    run_summary = _read_json_safe(work_dir / "run_summary.json")
    qc_summary = _read_json_safe(work_dir / "qc_summary.json")
    qc_progress = _read_jsonl_records(work_dir / "qc_progress.jsonl")

    shots_count = len(manifest.get("shots", [])) if isinstance(manifest, dict) else 0
    prod_csv = work_dir / "l3_production" / "production_sheet.csv"

    kf_qc_dir = work_dir / "qc_frames"
    kf_passed = 0
    kf_failed = 0
    failed_shots: list[str] = []
    if kf_qc_dir.is_dir():
        for fp in sorted(kf_qc_dir.glob("*.json")):
            doc = _read_json_safe(fp)
            if isinstance(doc, dict) and "overall_pass" in doc:
                if doc.get("overall_pass"):
                    kf_passed += 1
                else:
                    kf_failed += 1
                    failed_shots.append(str(doc.get("shot_id") or fp.stem))

    l4_boards = [str(p) for p in sorted(work_dir.rglob("*_l4_1_boards/*.png"))][:24]
    source_frames = _collect_images(work_dir / "source_frames_16x9", limit=16)

    video_qc_passed = 0
    video_qc_failed = 0
    if isinstance(qc_summary, dict):
        video_qc_passed = int(qc_summary.get("passed_count") or qc_summary.get("passed") or 0)
        video_qc_failed = int(qc_summary.get("failed_count") or qc_summary.get("failed") or 0)
    elif qc_progress:
        latest_by_shot = {str(r.get("shot_id", idx)): r for idx, r in enumerate(qc_progress)}
        for r in latest_by_shot.values():
            if r.get("overall_pass") or str(r.get("verdict", "")).upper() == "PASS":
                video_qc_passed += 1
            else:
                video_qc_failed += 1

    if kf_failed > 0 or video_qc_failed > 0:
        health = "GATE_FAILED"
        rec = "存在质检未过镜头，先审查缺陷明细（或看图确认）后标记 NEEDS_FIX 分流返修"
    elif isinstance(qc_summary, dict) and video_qc_passed > 0 and video_qc_failed == 0:
        health = "READY_FOR_REVIEW"
        rec = "L4 批量质检已落盘且全部通过，复核 qc_summary.json 后提交审核结论"
    elif l4_boards or (kf_qc_dir.is_dir() and (kf_passed > 0)):
        health = "READY_FOR_REVIEW"
        rec = "存在首尾帧/L4-1 审图产物，调用 fetch_review_images 或 read_review_bundle 审核"
    elif prod_csv.is_file():
        health = "READY_FOR_REVIEW"
        rec = "L3 生产总表已生成，可抽查审核后推进 P2 9:16 首尾帧生图"
    elif shots_count > 0:
        health = "IN_PROGRESS"
        rec = "已完成切镜抽帧，待跑 hist_run 拆片"
    else:
        health = "PENDING"
        rec = "待跑 hist_cut 切镜抽帧"

    return {
        "work_dir": str(work_dir),
        "shots_count": shots_count,
        "has_production_csv": prod_csv.is_file(),
        "run_summary_exists": isinstance(run_summary, dict),
        "keyframe_qc": {"passed": kf_passed, "failed": kf_failed, "failed_shots": failed_shots[:15]},
        "video_qc": {
            "has_summary": isinstance(qc_summary, dict),
            "passed": video_qc_passed,
            "failed": video_qc_failed,
            "progress_rows": len(qc_progress),
        },
        "review_boards": l4_boards,
        "source_frames_sample": source_frames[:8],
        "health": health,
        "recommended_action": rec,
    }


def _inspect_libtv(job: dict[str, Any], config: SupervisorConfig) -> dict[str, Any]:
    payload = job.get("payload") or {}
    raw_dir = job.get("work_dir") or payload.get("work_dir") or job.get("episode_dir") or payload.get("episode_dir")
    if not raw_dir:
        return {"health": "PENDING", "reason": "未绑定 libtv work_dir"}

    work_dir = ensure_safe_path(raw_dir, config, must_exist=False)
    if not work_dir.exists():
        return {"health": "ERROR", "reason": f"任务目录不存在: {work_dir}"}

    ledger_file = work_dir / ".libtv_runner_ledger.jsonl"
    records = _read_jsonl_records(ledger_file)
    by_seg: dict[str, dict[str, Any]] = {}
    for r in records:
        seg = str(r.get("segment_id") or r.get("node_id") or "")
        if seg:
            by_seg[seg] = r
    completed = sum(1 for r in by_seg.values() if r.get("status") in {"completed", "skipped"})
    failed_items = [
        {
            "segment_id": k,
            "status": r.get("status"),
            "error_code": r.get("error_code"),
            "cli_code": r.get("cli_code"),
        }
        for k, r in by_seg.items()
        if r.get("status") not in {"completed", "skipped"}
    ]
    credits_blocked = any(str(f.get("error_code") or "") == "1200000136" or f.get("cli_code") == 2 for f in failed_items)
    if credits_blocked:
        health = "ERROR"
        rec = "触发 LibTV 积分不足硬熔断(1200000136)，立即标 FAILED 并提醒人类充值"
    elif failed_items:
        health = "NEEDS_RETRY"
        rec = f"存在 {len(failed_items)} 条 LibTV 失败段，排查后决定重试或人工介入"
    elif completed > 0:
        health = "READY_FOR_REVIEW"
        rec = f"LibTV 账本已完成 {completed} 条，核对产物大小后进入审核"
    else:
        health = "PENDING"
        rec = "尚无 LibTV 账本记录，待发包启动"
    return {
        "work_dir": str(work_dir),
        "ledger_exists": ledger_file.is_file(),
        "total_segments": len(by_seg),
        "completed": completed,
        "failed": len(failed_items),
        "failed_sample": failed_items[:10],
        "credits_blocked": credits_blocked,
        "health": health,
        "recommended_action": rec,
    }


def _inspect_gpt_or_vision_job(job: dict[str, Any], config: SupervisorConfig) -> dict[str, Any]:
    payload = job.get("payload") or {}
    recent_runs = job.get("recent_runs") or []
    work_dir = job.get("work_dir") or payload.get("work_dir") or ""
    images = []
    if work_dir:
        try:
            images = _collect_images(ensure_safe_path(work_dir, config, must_exist=False), limit=16)
        except ValueError:
            images = []

    running = [r for r in recent_runs if r.get("status") in {"QUEUED", "RUNNING"}]
    failed = [r for r in recent_runs if r.get("status") == "FAILED"]
    succeeded = [r for r in recent_runs if r.get("status") == "SUCCEEDED"]
    if running:
        health = "RUNNING_HEALTHY"
        rec = f"GPT API 任务执行中（run_id={running[0]['run_id']}），调用 get_step_status 跟进"
    elif succeeded:
        health = "READY_FOR_REVIEW"
        rec = "GPT API 已返回结果，核对产物后调用 submit_review_decision 或 update_job_stage 推进"
    elif failed:
        health = "ERROR"
        rec = f"最近一次 GPT API 步骤失败: {failed[0].get('error', '')[:160]}"
    else:
        health = "PENDING"
        rec = "任务已建单，调用 submit_gpt_task / submit_gpt_vision_batch 启动执行"

    return {
        "work_dir": str(work_dir),
        "images_sample": images[:12],
        "runs_total": len(recent_runs),
        "runs_succeeded": len(succeeded),
        "runs_failed": len(failed),
        "health": health,
        "recommended_action": rec,
    }


def _inspect_codex_sol(job: dict[str, Any], config: SupervisorConfig) -> dict[str, Any]:
    payload = job.get("payload") or {}
    sol_job_id = str(payload.get("sol_job_id") or payload.get("codex_job_id") or "").strip()
    runs_root = config.workspace_root / ".agent-tasks" / "_codex_sol_runs"
    raw_dir = job.get("work_dir") or payload.get("job_dir")
    if raw_dir:
        run_dir = ensure_safe_path(raw_dir, config, must_exist=False)
    elif sol_job_id:
        run_dir = ensure_safe_path(runs_root / sol_job_id, config, must_exist=False)
    else:
        return {"health": "PENDING", "reason": "未指定 sol_job_id 或 job_dir"}

    if not run_dir.is_dir():
        return {"health": "ERROR", "reason": f"codex_sol 运行目录不存在: {run_dir}"}

    receipt = _read_json_safe(run_dir / "receipt.json")
    request_doc = _read_json_safe(run_dir / "request.json")
    last_msg = _tail_text_file(run_dir / "last_message.txt", max_lines=40, max_chars=2500)
    stderr_tail = _tail_text_file(run_dir / "stderr.log", max_lines=25, max_chars=1500)
    events_path = run_dir / "events.jsonl"
    events_age_sec = int(time.time() - events_path.stat().st_mtime) if events_path.is_file() else None

    if isinstance(receipt, dict):
        ok = bool(receipt.get("ok")) and int(receipt.get("exit_code", 1)) == 0
        health = "READY_FOR_REVIEW" if ok else "ERROR"
        rec = (
            "Codex 工单已收尾，建议依次跑 git_diff_stat / run_unittest 验收后调 submit_review_decision 放行"
            if ok
            else f"Codex 执行失败(exit_code={receipt.get('exit_code')})，请阅读 stderr 与 receipt 报错并标记 NEEDS_FIX 或 FAILED"
        )
        return {
            "run_dir": str(run_dir),
            "sol_job_id": receipt.get("job_id") or run_dir.name,
            "status": receipt.get("status"),
            "ok": ok,
            "exit_code": receipt.get("exit_code"),
            "elapsed_ms": receipt.get("elapsed_ms"),
            "errors": receipt.get("errors", []),
            "warnings": receipt.get("warnings", []),
            "last_message_tail": last_msg,
            "stderr_tail": stderr_tail,
            "health": health,
            "recommended_action": rec,
        }

    # No receipt yet -> running or stalled
    stalled = events_age_sec is not None and events_age_sec > 900
    return {
        "run_dir": str(run_dir),
        "sol_job_id": run_dir.name,
        "status": "running",
        "model": request_doc.get("model") if isinstance(request_doc, dict) else None,
        "events_idle_sec": events_age_sec,
        "stderr_tail": stderr_tail,
        "health": "STALLED" if stalled else "RUNNING_HEALTHY",
        "recommended_action": (
            "超过 15 分钟无新事件产出，疑似卡死，检查 stderr 并人工介入或重试"
            if stalled
            else "Codex 仍在执行中，继续定时巡检"
        ),
    }


def _inspect_worker_dispatch(job: dict[str, Any], config: SupervisorConfig) -> dict[str, Any]:
    _ensure_ext_collab_importable(config.workspace_root)
    payload = job.get("payload") or {}
    task_id = str(payload.get("task_id") or job.get("job_id") or "")
    out_file = payload.get("out_file") or payload.get("artifact_path")
    out_exists = False
    out_size = 0
    if out_file:
        try:
            op = ensure_safe_path(out_file, config, must_exist=False)
            out_exists = op.is_file()
            out_size = op.stat().st_size if out_exists else 0
        except ValueError:
            pass

    board_matches: list[dict[str, Any]] = []
    try:
        from ext_collab.agent_board import read_board_events

        events = read_board_events(limit=120)
        for ev in events:
            if task_id and (ev.get("task_id") == task_id or ev.get("job_id") == task_id):
                board_matches.append(ev)
    except Exception:
        pass

    latest_ev = board_matches[-1] if board_matches else None
    latest_status = str((latest_ev or {}).get("status") or "").lower()
    if latest_status in {"error", "failed", "blocked"}:
        health = "ERROR"
        rec = "看板记录到工单失败，核对错误摘要并决定重试或人工处理"
    elif out_exists and out_size > 0:
        health = "READY_FOR_REVIEW"
        rec = "产出文件已落盘，调用 read_review_bundle 审查并通过 submit_review_decision 验收"
    elif latest_status in {"running", "started", "streaming", "queued"}:
        health = "RUNNING_HEALTHY"
        rec = "外协工单执行中，继续巡检"
    else:
        health = "PENDING"
        rec = "等待外协产出落盘或看板事件更新"

    return {
        "task_id": task_id,
        "out_file": str(out_file or ""),
        "out_exists": out_exists,
        "out_size_bytes": out_size,
        "latest_board_event": latest_ev,
        "health": health,
        "recommended_action": rec,
    }


def inspect_job_health(job: dict[str, Any], config: SupervisorConfig) -> dict[str, Any]:
    """Deeply inspect disk artifacts, board telemetry, locks, and logs for a job."""
    job_type = str(job.get("job_type") or "generic")
    payload = job.get("payload") or {}

    if job_type == "ext_collab":
        detail = _inspect_ext_collab(job, config)
    elif job_type == "historical_9x16":
        detail = _inspect_historical_9x16(job, config)
    elif job_type == "libtv":
        detail = _inspect_libtv(job, config)
    elif job_type in {"gpt_task", "vision_audit"}:
        detail = _inspect_gpt_or_vision_job(job, config)
    elif job_type == "codex_sol":
        detail = _inspect_codex_sol(job, config)
    elif job_type == "worker_dispatch":
        detail = _inspect_worker_dispatch(job, config)
    else:
        work_dir = job.get("work_dir") or payload.get("work_dir") or ""
        detail = {
            "work_dir": str(work_dir),
            "health": "PENDING" if job.get("stage") == "PENDING" else "RUNNING_HEALTHY",
            "recommended_action": "查看 payload 与 recent_runs 推进步骤",
        }

    log_path_raw = payload.get("log_path")
    if log_path_raw:
        try:
            lp = ensure_safe_path(log_path_raw, config, must_exist=False)
            detail["log_tail"] = _tail_text_file(lp, max_lines=30)
        except ValueError:
            detail["log_tail"] = "[路径不在白名单内，已跳过]"

    recent_runs = job.get("recent_runs") or []
    running_steps = [r for r in recent_runs if r.get("status") in {"QUEUED", "RUNNING"}]
    if running_steps:
        detail["active_supervisor_steps"] = running_steps
        if detail.get("health") not in {"ERROR", "GATE_FAILED"}:
            detail["health"] = "RUNNING_HEALTHY"

    return {
        "job_id": job["job_id"],
        "title": job.get("title"),
        "stage": job.get("stage"),
        "job_type": job_type,
        "review_mode": job.get("review_mode", config.default_review_mode),
        "retry_count": job.get("retry_count", 0),
        "max_retries": job.get("max_retries", config.max_auto_retries),
        "inspection": detail,
    }


def list_workspace_activity(config: SupervisorConfig, limit: int = 10) -> dict[str, Any]:
    """Scan workspace activity even for dispatches not yet registered in supervisor.db."""
    limit = max(1, min(limit, 30))
    _ensure_ext_collab_importable(config.workspace_root)

    # 1. Recent codex_sol runs
    codex_runs: list[dict[str, Any]] = []
    runs_root = config.workspace_root / ".agent-tasks" / "_codex_sol_runs"
    if runs_root.is_dir():
        dirs = sorted(
            (d for d in runs_root.iterdir() if d.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:limit]
        for d in dirs:
            rc = _read_json_safe(d / "receipt.json")
            codex_runs.append(
                {
                    "sol_job_id": d.name,
                    "job_dir": str(d),
                    "finished": isinstance(rc, dict),
                    "ok": bool(rc.get("ok")) if isinstance(rc, dict) else None,
                    "exit_code": rc.get("exit_code") if isinstance(rc, dict) else None,
                    "mtime": int(d.stat().st_mtime),
                }
            )

    # 2. Local board snapshot (guard telemetry + recent events)
    board_summary: dict[str, Any] = {}
    try:
        from ext_collab.agent_board import build_board_snapshot

        snap = build_board_snapshot(limit=min(limit * 2, 30))
        board_summary = {
            "active_jobs": snap.get("active_jobs", [])[:limit],
            "guard_telemetry": snap.get("guard_telemetry", {}),
            "recent_events_count": len(snap.get("events", [])),
        }
    except Exception as exc:
        board_summary = {"error": redact_secrets(str(exc))}

    return {
        "workspace_root": str(config.workspace_root),
        "recent_codex_sol_runs": codex_runs,
        "board_summary": board_summary,
    }
