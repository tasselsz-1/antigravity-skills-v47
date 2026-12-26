#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google Flow 单波持久化浏览器会话视频生成 JSONL IPC Worker (flow_video_worker.py)

运行在 gflow-cli 所属 uv 工具虚拟环境中：
- 隔离 stdout：启动即保存真实 stdout 并重定向 sys.stdout -> sys.stderr，确保协议通道 100% 纯净
- 通过 stdin/stdout JSONL 驱动单条持久化 FlowApiClient 会话（ping / health_check / generate_video / shutdown）
- 支持 --self-test（纯静态导入与签名自检，不启 Chrome、不发网）与 --mock-ipc（离线协议测试）
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import inspect
import json
import os
import re
import secrets
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flow_traffic_guard import (
    AccountIsolationError, DAEMON_IDLE_TIMEOUT, DAEMON_PAGE_MAX_AGE, DAEMON_PAGE_MAX_MINTS,
    DEFAULT_LEDGER_PATH, EXIT_HARD_BLOCK, FLOW_SESSION_STARTUP_WAIT_MAX_SEC, FLOW_SESSION_STARTUP_WAIT_MIN_SEC,
    FLOW_RUNTIME_ENV, TrafficGovernor, UploadEventTracker, apply_flow_runtime_env,
    classify_video_media_inputs, count_local_upload_refs, dispose_rejected_page,
    enforce_worker_process_isolation, install_gflow_client_pacing, is_real_playwright_page, is_media_uuid, is_waf_failure,
    observe_sdk_upload_events, request_sent_by_exception, resolve_default_gflow_profile_offline,
    rotate_warm_page as _rotate_warm_page, supported_gflow_version, track_session_chrome, validate_chrome_profile,
    wait_client_cooldown, worker_error_fields,
)
from urllib.parse import urlparse

from flow_session_worker import (
    _WarmPageLifecycle, _check_idle_lifecycle, _handle_image_op, _handle_mock_image_op, _in_recovery, _is_image_http_403,
    _load_gflow_runtime as _load_image_runtime, _shared_sdk_signatures,
)

CAPABILITIES = ("generate_video", "upscale_video", "generate_image", "upscale_image", "create_character")
_IMAGE_AND_CHARACTER_OPS = CAPABILITIES[2:]

# 立即劫持标准输出，隔离 click / rich / structlog 杂音，仅 _emit 写入 _REAL_STDOUT
_REAL_STDOUT = sys.stdout
if __name__ == "__main__":
    for _stream in (_REAL_STDOUT, sys.stderr, sys.stdin):
        reconf = getattr(_stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass
    sys.stdout = sys.stderr

_MOCK_SCRIPT_CALL_IDX = 0


def _current_browser_engine(fallback: str = "auto") -> str:
    val = (os.environ.get("GFLOW_CLI_BROWSER_ENGINE") or fallback or "auto").strip().lower()
    return val or "auto"


def _emit(obj: dict[str, Any]) -> None:
    _REAL_STDOUT.write(json.dumps(obj, ensure_ascii=False) + "\n")
    _REAL_STDOUT.flush()


def _make_mock_mp4_bytes(size: int = 4096) -> bytes:
    """生成大于 2048 B 的模拟 MP4 占位字节，供 --mock-ipc 离线测试。"""
    header = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    pad_len = max(2049, size) - len(header)
    return header + (b"\x00" * pad_len)


def _compute_upload_tokens(cmd: dict[str, Any]) -> int:
    start_image = str(cmd.get("start_image") or "").strip()
    end_image = str(cmd.get("end_image") or "").strip()
    ref_images = [str(r).strip() for r in (cmd.get("reference_images") or []) if str(r).strip()]
    local_uploads, _ = classify_video_media_inputs(start_image, end_image, ref_images)
    return local_uploads


def _is_waf_403_payload(payload: dict[str, Any]) -> bool:
    return _is_image_http_403(payload) or not payload.get("ok") and is_waf_failure(
        int(payload.get("exit_code") or 1), stderr=str(payload.get("stderr") or ""), ipc=payload,
    )


def _rotation_reason(cmd: dict[str, Any], lifecycle: _WarmPageLifecycle) -> str | None:
    reason = lifecycle.rotation_reason(recent_waf_recovery=_in_recovery(cmd))
    if "page_max_mints" in cmd and lifecycle.page_mints >= max(1, int(cmd["page_max_mints"])):
        return reason or "page_mint_limit"
    if "page_max_age_sec" in cmd and lifecycle.page_age_sec() >= max(1.0, float(cmd["page_max_age_sec"])):
        return reason or "page_age_limit"
    return reason


def _apply_mock_pre_lifecycle(cmd: dict[str, Any], lifecycle: _WarmPageLifecycle) -> None:
    rot_reason = _rotation_reason(cmd, lifecycle)
    if rot_reason:
        lifecycle.reset(rotated=True)


def _apply_mock_post_lifecycle(payload: dict[str, Any], lifecycle: _WarmPageLifecycle, *, mint: bool = True) -> dict[str, Any]:
    if _is_waf_403_payload(payload):
        payload.update(page_disposed_on_403=True, session_dead=True)
    elif mint and payload.get("request_sent", True) is not False:
        lifecycle.record_mint()
    payload.update(lifecycle.status_fields())
    return payload


async def _apply_real_pre_lifecycle(
    cmd: dict[str, Any], client: Any, lifecycle: _WarmPageLifecycle
) -> None:
    rot_reason = _rotation_reason(cmd, lifecycle)
    if rot_reason:
        rot_res = await _rotate_warm_page(client, reason=rot_reason)
        if not rot_res.get("rotated"):
            raise RuntimeError("热页签未能安全轮换，停止会话")
        lifecycle.reset(rotated=True)


async def _apply_real_post_lifecycle(
    payload: dict[str, Any], client: Any, lifecycle: _WarmPageLifecycle, *, mint: bool = True
) -> dict[str, Any]:
    if _is_waf_403_payload(payload):
        payload["page_disposed_on_403"] = await dispose_rejected_page(client)
        payload["session_dead"] = True
    elif mint and payload.get("request_sent", True) is not False:
        lifecycle.record_mint()
    payload.update(lifecycle.status_fields())
    return payload


def _handle_mock_generate_video(
    cmd: dict[str, Any],
    out_root: Path,
    mp4_bytes: bytes | None = None,
) -> tuple[dict[str, Any], bool]:
    """共享的离线 mock generate_video 处理器，供 stdin/stdout 与 --serve-tcp 共用。"""
    t0 = time.monotonic()
    job_id = str(cmd.get("job_id") or "")
    start_image = str(cmd.get("start_image") or "").strip()
    end_image = str(cmd.get("end_image") or "").strip()
    ref_images = [str(r).strip() for r in (cmd.get("reference_images") or []) if str(r).strip()]
    upload_tokens, invalid_uuid_refs = classify_video_media_inputs(start_image, end_image, ref_images)
    if invalid_uuid_refs:
        return (
            {
                "ok": False,
                "exit_code": 2,
                "job_id": job_id,
                "error_type": "ValueError",
                "stderr": f"视频 reference_images (--ref) 仅支持本地文件路径，不支持站内媒体 UUID: {invalid_uuid_refs}",
                "request_sent": False,
                "upload_tokens": 0,
                "uploads_sent": False,
                "upload_uncertain": False,
                "elapsed_sec": round(time.monotonic() - t0, 3),
            },
            False,
        )
    project_id = str(cmd.get("project_id") or "").strip() or "proj_mock_video_001"
    media_id = f"mock_video_media_{job_id or 'vid'}"
    workflow_id = f"mock_wf_{job_id or 'vid'}"
    flow_op_id = f"mock_op_{job_id or 'vid'}"

    mock_err = cmd.get("mock_error")
    if isinstance(mock_err, dict):
        payload: dict[str, Any] = {
            "ok": False,
            "exit_code": int(mock_err.get("exit_code", 1)),
            "job_id": job_id,
            "error_type": str(mock_err.get("error_type", "RuntimeError")),
            "stderr": str(mock_err.get("stderr", "mock error")),
            "request_sent": bool(mock_err.get("request_sent", True)),
            "upload_tokens": upload_tokens,
            "elapsed_sec": round(time.monotonic() - t0, 3),
        }
        for opt_key in ("charged", "retryable", "next_action", "media_id", "incident_id"):
            if opt_key in mock_err:
                payload[opt_key] = mock_err[opt_key]
        session_dead = bool(mock_err.get("session_dead"))
        if session_dead or payload.get("session_dead"):
            payload["session_dead"] = True
        return payload, session_dead

    behavior = str(cmd.get("mock_behavior") or cmd.get("mock_outcome") or "ok").strip().lower()
    check_health = bool(cmd.get("check_health", False))
    elapsed = round(time.monotonic() - t0, 3)

    if behavior == "session_dead":
        if check_health:
            return (
                {
                    "ok": False,
                    "exit_code": 15,
                    "job_id": job_id,
                    "error_type": "BrowserSessionClosedError",
                    "stderr": "health_check failed before submit",
                    "charged": "no",
                    "retryable": True,
                    "next_action": "retry",
                    "request_sent": False,
                    "session_dead": True,
                    "upload_tokens": upload_tokens,
                    "elapsed_sec": elapsed,
                },
                True,
            )
        return (
            {
                "ok": False,
                "exit_code": 15,
                "job_id": job_id,
                "error_type": "BrowserSessionClosedError",
                "stderr": "Browser session closed: mock session dead",
                "charged": "maybe",
                "retryable": True,
                "next_action": "retry",
                "request_sent": True,
                "session_dead": True,
                "upload_tokens": upload_tokens,
                "elapsed_sec": elapsed,
            },
            True,
        )

    if behavior == "pre_submit_error":
        return (
            {
                "ok": False,
                "exit_code": 11,
                "job_id": job_id,
                "error_type": "ConfigurationError",
                "stderr": "Configuration error: mock pre-submit validation failure",
                "charged": "no",
                "retryable": False,
                "next_action": "fix_input",
                "request_sent": False,
                "upload_tokens": upload_tokens,
                "elapsed_sec": elapsed,
            },
            False,
        )

    if behavior == "waf":
        return (
            {
                "ok": False,
                "exit_code": 10,
                "job_id": job_id,
                "error_type": "WafRejectionError",
                "stderr": "WAF rejection (HTTP 403): mock WAF rejection",
                "charged": "maybe",
                "retryable": True,
                "next_action": "retry",
                "request_sent": True,
                "upload_tokens": upload_tokens,
                "elapsed_sec": elapsed,
            },
            False,
        )

    if behavior == "content_policy":
        return (
            {
                "ok": False,
                "exit_code": 5,
                "job_id": job_id,
                "error_type": "ContentPolicyError",
                "stderr": "Content policy rejection: PUBLIC_ERROR_UNSAFE_GENERATION",
                "charged": "maybe",
                "retryable": False,
                "next_action": "fix_input",
                "request_sent": True,
                "upload_tokens": upload_tokens,
                "elapsed_sec": elapsed,
            },
            False,
        )

    if behavior == "media_download_error":
        return (
            {
                "ok": False,
                "exit_code": 6,
                "job_id": job_id,
                "error_type": "MediaDownloadError",
                "stderr": "Generated media could not be downloaded: mock signed-media download error",
                "charged": "yes",
                "retryable": False,
                "next_action": "reconcile",
                "media_id": media_id,
                "request_sent": True,
                "upload_tokens": upload_tokens,
                "elapsed_sec": elapsed,
            },
            False,
        )

    if behavior == "failed_status":
        return (
            {
                "ok": False,
                "exit_code": 1,
                "job_id": job_id,
                "error_type": "VideoGenerationFailed",
                "stderr": "PUBLIC_ERROR_DANGER_FILTER | mock terminal failed status",
                "failure_reasons": ["PUBLIC_ERROR_DANGER_FILTER"],
                "media_id": media_id,
                "workflow_id": workflow_id,
                "project_id": project_id,
                "request_sent": True,
                "charged": "maybe",
                "upload_tokens": upload_tokens,
                "elapsed_sec": elapsed,
            },
            False,
        )

    if behavior != "ok":
        return (
            {
                "ok": False,
                "exit_code": 2,
                "job_id": job_id,
                "error_type": "ValueError",
                "stderr": f"Unknown mock_behavior: {behavior!r}",
                "request_sent": False,
                "upload_tokens": upload_tokens,
                "elapsed_sec": elapsed,
            },
            False,
        )

    output_file_str = str(cmd.get("output_file") or "").strip()
    cmd_out_dir = Path(str(cmd.get("out_dir") or out_root))
    target = Path(output_file_str) if output_file_str else (cmd_out_dir / f"{job_id or media_id}.mp4")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(mp4_bytes if mp4_bytes is not None else _make_mock_mp4_bytes())

    credits_used = cmd.get("mock_credits_used")
    if credits_used is None:
        credits_used = 20

    return (
        {
            "ok": True,
            "exit_code": 0,
            "job_id": job_id,
            "media_id": media_id,
            "workflow_id": workflow_id,
            "flow_operation_id": flow_op_id,
            "project_id": project_id,
            "local_path": str(target),
            "credits_used": credits_used,
            "upload_tokens": upload_tokens,
            "request_sent": True,
            "elapsed_sec": round(time.monotonic() - t0, 3),
        },
        False,
    )


def _load_mock_script_entry(op: str, job_id: str, media_id: str) -> dict[str, Any] | None:
    global _MOCK_SCRIPT_CALL_IDX
    raw = (os.environ.get("FLOW_WORKER_MOCK_SCRIPT") or "").strip()
    if not raw:
        return None
    parsed: Any = None
    try:
        p = Path(raw)
        if p.is_file():
            parsed = json.loads(p.read_text(encoding="utf-8"))
        else:
            parsed = json.loads(raw)
    except Exception:
        return None

    if isinstance(parsed, dict):
        if job_id and isinstance(parsed.get(job_id), dict):
            return parsed[job_id]
        if media_id and isinstance(parsed.get(media_id), dict):
            return parsed[media_id]
        if op in parsed:
            sub = parsed[op]
            if isinstance(sub, dict):
                return sub
            if isinstance(sub, list) and sub:
                idx = min(_MOCK_SCRIPT_CALL_IDX, len(sub) - 1)
                _MOCK_SCRIPT_CALL_IDX += 1
                return sub[idx] if isinstance(sub[idx], dict) else None
        return parsed
    if isinstance(parsed, list) and parsed:
        idx = min(_MOCK_SCRIPT_CALL_IDX, len(parsed) - 1)
        _MOCK_SCRIPT_CALL_IDX += 1
        return parsed[idx] if isinstance(parsed[idx], dict) else None
    return None


def _check_mock_profile_mismatch(cmd: dict[str, Any], session_profile: str) -> str | None:
    req_profile = str(cmd.get("profile") or "").strip()
    if not req_profile:
        return None
    sess = str(session_profile or "").strip()
    if sess == "mock" and req_profile == "default":
        return None
    eff_sess = sess or "default"
    if req_profile != eff_sess:
        return f"Worker profile mismatch: session={session_profile!r}, job={req_profile!r}"
    return None


def _handle_mock_upscale_video(
    cmd: dict[str, Any],
    out_root: Path,
    *,
    session_profile: str = "mock",
    mp4_bytes: bytes | None = None,
) -> tuple[dict[str, Any], bool]:
    """离线 mock upscale_video 处理器，支持 FLOW_WORKER_MOCK_SCRIPT 与常规模拟成功/错误。"""
    t0 = time.monotonic()
    job_id = str(cmd.get("job_id") or "")
    media_id = str(cmd.get("media_id") or "").strip()
    project_id = str(cmd.get("project_id") or "").strip()
    scale = str(cmd.get("scale") or "1080p").strip() or "1080p"
    output_file_str = str(cmd.get("output_file") or "").strip()

    mismatch = _check_mock_profile_mismatch(cmd, session_profile)
    if mismatch:
        return (
            {
                "ok": False,
                "op": "upscale_video",
                "exit_code": 11,
                "job_id": job_id,
                "media_id": media_id or None,
                "project_id": project_id or None,
                "scale": scale,
                "error_type": "ConfigurationError",
                "error_class": "ConfigurationError",
                "error_detail": mismatch,
                "stderr": mismatch,
                "stdout": "",
                "charged": "no",
                "retryable": False,
                "next_action": "fix_input",
                "request_sent": False,
                "session_dead": False,
                "elapsed_sec": round(time.monotonic() - t0, 3),
            },
            False,
        )

    script_entry = _load_mock_script_entry("upscale_video", job_id, media_id)
    if isinstance(script_entry, dict):
        if isinstance(script_entry.get("mock_error"), dict):
            cmd = {**cmd, "mock_error": script_entry["mock_error"]}
        elif script_entry.get("ok") is False or script_entry.get("error_type"):
            session_dead = bool(script_entry.get("session_dead", False))
            err_cls = str(script_entry.get("error_type") or script_entry.get("error_class") or "RuntimeError")
            err_msg = str(script_entry.get("stderr") or script_entry.get("error_detail") or "scripted upscale error")
            return (
                {
                    "ok": False,
                    "op": "upscale_video",
                    "exit_code": int(script_entry.get("exit_code", 1)),
                    "job_id": job_id,
                    "media_id": media_id or None,
                    "project_id": project_id or None,
                    "scale": scale,
                    "error_type": err_cls,
                    "error_class": err_cls,
                    "error_detail": err_msg,
                    "stderr": err_msg,
                    "stdout": str(script_entry.get("stdout") or ""),
                    "charged": script_entry.get("charged", "maybe"),
                    "retryable": bool(script_entry.get("retryable", False)),
                    "next_action": str(script_entry.get("next_action") or "none"),
                    "request_sent": bool(script_entry.get("request_sent", True)),
                    "session_dead": session_dead,
                    "elapsed_sec": round(time.monotonic() - t0, 3),
                },
                session_dead,
            )
        elif script_entry.get("mock_behavior"):
            cmd = {**cmd, "mock_behavior": script_entry["mock_behavior"]}

    mock_err = cmd.get("mock_error")
    if isinstance(mock_err, dict):
        session_dead = bool(mock_err.get("session_dead", False))
        err_cls = str(mock_err.get("error_type") or mock_err.get("error_class") or "RuntimeError")
        err_msg = str(mock_err.get("stderr") or mock_err.get("error_detail") or "mock upscale error")
        return (
            {
                "ok": False,
                "op": "upscale_video",
                "exit_code": int(mock_err.get("exit_code", 1)),
                "job_id": job_id,
                "media_id": media_id or None,
                "project_id": project_id or None,
                "scale": scale,
                "error_type": err_cls,
                "error_class": err_cls,
                "error_detail": err_msg,
                "stderr": err_msg,
                "stdout": str(mock_err.get("stdout") or ""),
                "charged": mock_err.get("charged", "maybe"),
                "retryable": bool(mock_err.get("retryable", False)),
                "next_action": str(mock_err.get("next_action") or "none"),
                "request_sent": bool(mock_err.get("request_sent", True)),
                "session_dead": session_dead,
                "elapsed_sec": round(time.monotonic() - t0, 3),
            },
            session_dead,
        )

    behavior = str(cmd.get("mock_behavior") or cmd.get("mock_outcome") or "ok").strip().lower()
    if behavior != "ok":
        fake_res, session_dead = _handle_mock_generate_video(cmd, out_root, mp4_bytes=mp4_bytes)
        fake_res["op"] = "upscale_video"
        fake_res.setdefault("error_class", fake_res.get("error_type", "RuntimeError"))
        fake_res.setdefault("error_detail", fake_res.get("stderr", ""))
        fake_res.setdefault("stdout", "")
        fake_res.setdefault("session_dead", session_dead)
        return fake_res, session_dead

    for field_name, field_val in (("media_id", media_id), ("project_id", project_id), ("output_file", output_file_str)):
        if not field_val:
            msg = f"upscale_video command requires non-empty {field_name!r}"
            return (
                {
                    "ok": False,
                    "op": "upscale_video",
                    "exit_code": 2,
                    "job_id": job_id,
                    "media_id": media_id or None,
                    "project_id": project_id or None,
                    "scale": scale,
                    "error_type": "ValueError",
                    "error_class": "ValueError",
                    "error_detail": msg,
                    "stderr": msg,
                    "stdout": "",
                    "charged": "no",
                    "retryable": False,
                    "next_action": "fix_input",
                    "request_sent": False,
                    "session_dead": False,
                    "elapsed_sec": round(time.monotonic() - t0, 3),
                },
                False,
            )

    target = Path(output_file_str)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = mp4_bytes if mp4_bytes is not None else _make_mock_mp4_bytes()
    target.write_bytes(raw_bytes)
    size = target.stat().st_size
    return (
        {
            "ok": True,
            "op": "upscale_video",
            "job_id": job_id,
            "media_id": media_id,
            "project_id": project_id,
            "scale": scale,
            "output_file": str(target),
            "size": size,
            "request_sent": True,
            "exit_code": 0,
            "charged": "yes",
            "session_dead": False,
            "elapsed_sec": round(time.monotonic() - t0, 3),
        },
        False,
    )


def _run_mock_ipc(args: argparse.Namespace) -> int:
    """纯离线 JSONL IPC 自测模式：不依赖 gflow_cli、不启动 Chrome。"""
    session_profile = args.profile or resolve_default_gflow_profile_offline("") or "mock"
    engine_val = _current_browser_engine(args.browser_engine)
    lifecycle = _WarmPageLifecycle(
        max_mints=getattr(args, "page_max_mints", DAEMON_PAGE_MAX_MINTS),
        max_age_sec=getattr(args, "page_max_age_sec", DAEMON_PAGE_MAX_AGE),
    )
    if getattr(args, "launch_id", ""):
        TrafficGovernor(Path(args.ledger_path)).record_chrome_launch(args.launch_id, "warm_init")
    _emit({
        "ok": True,
        "event": "ready",
        "profile": session_profile,
        "browser_engine": engine_val,
        "gflow_version": "mock",
    })
    mp4_bytes = _make_mock_mp4_bytes()
    jobs_run = 0
    out_root = Path(args.out_dir)

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            cmd = json.loads(line)
        except json.JSONDecodeError as exc:
            _emit({
                "ok": False,
                "exit_code": 2,
                "error_type": "JSONDecodeError",
                "stderr": str(exc),
                "request_sent": False,
            })
            continue

        op = str(cmd.get("op") or "").strip().lower()
        if op == "ping":
            _emit({
                "ok": True,
                "event": "pong",
                "page_open": True,
                "browser_engine": _current_browser_engine(args.browser_engine),
                **lifecycle.status_fields(),
            })
            continue
        if op == "health_check":
            healthy = cmd.get("mock_healthy")
            _emit({
                "ok": True,
                "event": "health_check",
                "healthy": True if healthy is None else bool(healthy),
                "url": "about:blank",
                "detail": "mock_parked",
                "browser_engine": _current_browser_engine(args.browser_engine),
                **lifecycle.status_fields(),
            })
            continue
        if op == "rotate_page":
            reason = str(cmd.get("reason") or "manual_rotate")
            lifecycle.reset(rotated=True)
            _emit({
                "ok": True,
                "event": "page_rotated",
                "rotated": True,
                "reason": reason,
                "closed_old_pages": 1,
                **lifecycle.status_fields(),
            })
            continue
        if op == "shutdown":
            _emit({"ok": True, "event": "bye"})
            break
        if op == "generate_video":
            mismatch = _check_mock_profile_mismatch(cmd, session_profile)
            if mismatch:
                _emit({
                    "ok": False,
                    "exit_code": 11,
                    "job_id": str(cmd.get("job_id") or ""),
                    "error_type": "ConfigurationError",
                    "stderr": mismatch,
                    "charged": "no",
                    "retryable": False,
                    "next_action": "fix_input",
                    "request_sent": False,
                    **lifecycle.status_fields(),
                })
                continue
            _apply_mock_pre_lifecycle(cmd, lifecycle)
            payload, session_dead = _handle_mock_generate_video(cmd, out_root, mp4_bytes=mp4_bytes)
            payload.setdefault("profile", session_profile)
            _apply_mock_post_lifecycle(payload, lifecycle)
            _emit(payload)
            if session_dead or payload.get("session_dead"):
                break
            continue
        if op == "upscale_video":
            _apply_mock_pre_lifecycle(cmd, lifecycle)
            payload, session_dead = _handle_mock_upscale_video(
                cmd,
                out_root,
                session_profile=session_profile,
                mp4_bytes=mp4_bytes,
            )
            payload.setdefault("profile", session_profile)
            _apply_mock_post_lifecycle(payload, lifecycle)
            _emit(payload)
            if session_dead or payload.get("session_dead"):
                break
            continue
        if op in _IMAGE_AND_CHARACTER_OPS:
            payload, session_dead = _dispatch_mock_new_op(op, cmd, out_root, session_profile, lifecycle)
            payload.setdefault("profile", session_profile)
            jobs_run += 1
            _emit({**payload, "jobs_run": jobs_run, "is_first_job_in_session": jobs_run == 1,
                   "browser_engine": engine_val})
            if session_dead or payload.get("session_dead"):
                break
            continue
        _emit({
            "ok": False,
            "exit_code": 2,
            "error_type": "ValueError",
            "stderr": f"Unknown op: {op!r}",
            "request_sent": False,
        })
    return 0


def _dispatch_mock_new_op(op, cmd, out_dir, profile_name, lifecycle):
    mismatch = _check_mock_profile_mismatch(cmd, profile_name)
    if mismatch:
        return {"ok": False, "exit_code": 11, "error_type": "ConfigurationError",
                "stderr": mismatch, "request_sent": False, **lifecycle.status_fields()}, False
    try:
        _apply_mock_pre_lifecycle(cmd, lifecycle)
    except (TypeError, ValueError, OverflowError) as exc:
        return {"ok": False, "exit_code": 2, "stderr": str(exc), "request_sent": False}, False
    payload, session_dead = _handle_mock_image_op(op, cmd, out_dir)
    payload.setdefault("profile", profile_name)
    _apply_mock_post_lifecycle(payload, lifecycle, mint=op != "create_character")
    return payload, session_dead


async def _dispatch_real_new_op(op, cmd, out_dir, profile_name, profile_dir, lifecycle, client, recorder, rt):
    try:
        _validate_request_profile(cmd, profile_name, rt)
    except rt["ConfigurationError"] as exc:
        return {
            "ok": False, "exit_code": _exit_code_for_exception(exc, rt), **worker_error_fields(exc, rt),
            "stderr": str(exc), "request_sent": False, **lifecycle.status_fields(),
        }, False
    try:
        await _apply_real_pre_lifecycle(cmd, client, lifecycle)
    except (TypeError, ValueError, OverflowError) as exc:
        return {"ok": False, "exit_code": 2, "stderr": str(exc), "request_sent": False}, False
    except RuntimeError as exc:
        return {"ok": False, "exit_code": 15, "stderr": str(exc), "request_sent": False,
                "session_dead": True}, True
    payload, session_dead = await _handle_image_op(
        op, cmd, client=client, recorder=recorder, profile_name=profile_name,
        profile_dir=profile_dir, default_out_dir=out_dir, rt=rt["image_runtime"],
    )
    payload.setdefault("profile", profile_name)
    await _apply_real_post_lifecycle(payload, client, lifecycle, mint=op != "create_character")
    return payload, session_dead


def _load_gflow_runtime() -> dict[str, Any]:
    """延迟加载 gflow_cli 运行时符号，供 --self-test 与真实会话共用。"""
    import click
    import gflow_cli
    import structlog
    from gflow_cli._cli_helpers import _make_provider_dir, _resolve_profile
    from gflow_cli.api._flow_session import RelaunchFailed
    from gflow_cli.api.submit_policy import BrowserVisibility
    from gflow_cli.api.client import FlowApiClient
    from gflow_cli.api.credit_cap import resolve_max_credits
    from gflow_cli.api.dto import AssetInfo, ProjectInfo
    from gflow_cli.api.video import (
        I2V_DEFAULT_MODEL,
        Aspect,
        GenerateVideoRequest,
        Mode,
        VideoModel,
        VideoResult,
        VideoStarted,
        is_media_uuid,
    )
    from gflow_cli.api.image import recorded_in_project
    from gflow_cli.refresh_resolver import wire_refresh_resolver
    from gflow_cli.cli_video import _media_picker_metadata
    from gflow_cli.services.reference_uploads import _recorded_upload as recorded_in_place_upload
    from gflow_cli.config import UiMode, get_settings, reset_settings
    from gflow_cli.data.models import OperationKind
    from gflow_cli.data.recorder import OperationRecorder, record_failed_operation_safe
    from gflow_cli.errors import (
        AuthMissingError,
        BrowserEngineUnavailableError,
        BrowserSessionClosedError,
        ConfigurationError,
        ContentPolicyError,
        CreditCapExceededError,
        DataStoreError,
        FlowAccessUnavailableError,
        FlowAccountChooserError,
        FlowHostMigratedError,
        GFlowError,
        InsufficientCreditsError,
        MediaDownloadError,
        MediaUploadRejectedError,
        MentionIndexUnavailableError,
        ProfileAccessError,
        ProfileEngineDowngradeError,
        ProfileLockedError,
        RateLimitError,
        RecaptchaError,
        ReferenceNotFoundError,
        SecurityError,
        UiModeUnavailableError,
        UiSelectorDriftError,
        WafRejectionError,
        RpcResponseUnavailableError,
        exit_code_for,
        legacy_exit_code_for,
        is_retryable,
    )
    from gflow_cli.paths import relocate_video_output
    from gflow_cli.services.mentions import resolve_and_apply
    from gflow_cli.storage import cloud_info_from_path

    pre_submit_error_types = (
        ValueError,
        FileNotFoundError,
        click.ClickException,
        ConfigurationError,
        ProfileLockedError,
        ProfileAccessError,
        ProfileEngineDowngradeError,
        BrowserEngineUnavailableError,
        SecurityError,
        AuthMissingError,
        MentionIndexUnavailableError,
        RecaptchaError,
        FlowHostMigratedError,
        FlowAccountChooserError,
        FlowAccessUnavailableError,
        UiModeUnavailableError,
        ReferenceNotFoundError,
        MediaUploadRejectedError,
        InsufficientCreditsError,
        CreditCapExceededError,
    )

    return {
        "click": click,
        "gflow_cli": gflow_cli,
        "structlog": structlog,
        "logger": structlog.get_logger("flow_video_worker"),
        "_make_provider_dir": _make_provider_dir,
        "_resolve_profile": _resolve_profile,
        "FlowApiClient": FlowApiClient,
        "AssetInfo": AssetInfo,
        "ProjectInfo": ProjectInfo,
        "recorded_in_place_upload": recorded_in_place_upload,
        "image_runtime": _load_image_runtime(),
        "resolve_max_credits": resolve_max_credits,
        "I2V_DEFAULT_MODEL": I2V_DEFAULT_MODEL,
        "Aspect": Aspect,
        "GenerateVideoRequest": GenerateVideoRequest,
        "Mode": Mode,
        "VideoModel": VideoModel,
        "VideoResult": VideoResult,
        "VideoStarted": VideoStarted,
        "is_media_uuid": is_media_uuid,
        "wire_refresh_resolver": wire_refresh_resolver,
        "recorded_in_project": recorded_in_project,
        "_media_picker_metadata": _media_picker_metadata,
        "UiMode": UiMode,
        "get_settings": get_settings,
        "reset_settings": reset_settings,
        "OperationKind": OperationKind,
        "OperationRecorder": OperationRecorder,
        "record_failed_operation_safe": record_failed_operation_safe,
        "BrowserSessionClosedError": BrowserSessionClosedError,
        "ConfigurationError": ConfigurationError,
        "DataStoreError": DataStoreError,
        "GFlowError": GFlowError,
        "MediaDownloadError": MediaDownloadError,
        "WafRejectionError": WafRejectionError,
        "exit_code_for": exit_code_for,
        "is_retryable": is_retryable,
        "relocate_video_output": relocate_video_output,
        "resolve_and_apply": resolve_and_apply,
        "cloud_info_from_path": cloud_info_from_path,
        "pre_submit_error_types": pre_submit_error_types,
        "BrowserVisibility": BrowserVisibility,
        "legacy_exit_code_for": legacy_exit_code_for,
        "UiSelectorDriftError": UiSelectorDriftError,
        "RelaunchFailed": RelaunchFailed,
        "RpcResponseUnavailableError": RpcResponseUnavailableError,
    }


def _load_settings_with_engine(rt: dict[str, Any], browser_engine: str) -> Any:
    if browser_engine in ("auto", "playwright"):
        os.environ["GFLOW_CLI_BROWSER_ENGINE"] = "playwright"
    apply_flow_runtime_env(os.environ)
    rt["reset_settings"]()
    if not supported_gflow_version(rt["gflow_cli"].__version__):
        raise rt["GFlowError"]("需要 gflow-cli 0.110.0+")
    return rt["get_settings"]()


def _determine_request_sent(
    exc: BaseException, rt: dict[str, Any], **checkpoint: Any,
) -> bool | None:
    return request_sent_by_exception(exc, rt["pre_submit_error_types"], **checkpoint)


def _exit_code_for_exception(exc: BaseException, rt: dict[str, Any]) -> int:
    if isinstance(exc, rt["GFlowError"]):
        return int(rt["exit_code_for"](exc))
    if isinstance(exc, rt["click"].ClickException):
        return int(getattr(exc, "exit_code", 2))
    return 1


def _format_exception_stderr(exc: BaseException) -> str:
    base = str(exc).strip() or type(exc).__name__
    detail = getattr(exc, "detail", None)
    if isinstance(detail, str) and detail.strip() and detail.strip() not in base:
        base = f"{base} ({detail.strip()})"
    hint = getattr(exc, "remediation_hint", None)
    if isinstance(hint, str) and hint.strip():
        base = f"{base} | hint: {hint.strip()}"
    return base


def _classify_frame_input(value: str | None, param_hint: str, rt: dict[str, Any]) -> tuple[Path | None, str | None]:
    """拆分首尾帧输入：UUID 返回 (None, uuid)，本地文件返回 (resolved_path, None)。"""
    if not value:
        return None, None
    if rt["is_media_uuid"](value):
        return None, value
    resolved = Path(value).resolve(strict=True)
    if not resolved.is_file():
        raise FileNotFoundError(f"{param_hint} is not a file: {value}")
    return resolved, None


def _run_self_test(args: argparse.Namespace) -> int:
    """纯静态校验 gflow_cli 视频运行时导入、关键签名与本地配置读取，绝不启动 Chrome 或发网。"""
    rt = _load_gflow_runtime()
    settings = _load_settings_with_engine(rt, args.browser_engine)
    explicit_profile = args.profile or getattr(settings, "profile", None) or None

    targets: list[tuple[str, Any, tuple[str, ...]]] = [
        ("FlowApiClient.__init__", rt["FlowApiClient"].__init__, ("profile_dir", "visibility", "transport", "settings", "out_dir", "measured_ui_surface")),
        ("FlowApiClient.create_project", rt["FlowApiClient"].create_project, ("title",)),
        ("FlowApiClient.upload_reference_in_place", rt["FlowApiClient"].upload_reference_in_place, ("project_id", "path")),
        ("FlowApiClient.health_check", rt["FlowApiClient"].health_check, ("self",)),
        (
            "FlowApiClient.generate_video",
            rt["FlowApiClient"].generate_video,
            ("req", "project_id", "out_dir", "poll_timeout_s", "download", "on_started", "name_resolver"),
        ),
        (
            "FlowApiClient.upsample_video",
            rt["FlowApiClient"].upsample_video,
            ("media_id", "project_id", "scale", "out_path"),
        ),
        ("OperationRecorder.open", rt["OperationRecorder"].open, ("settings",)),
        (
            "OperationRecorder.record_started_video",
            rt["OperationRecorder"].record_started_video,
            ("profile_name", "profile_dir", "request", "started"),
        ),
        (
            "OperationRecorder.record_completed_video",
            rt["OperationRecorder"].record_completed_video,
            ("profile_name", "_profile_dir", "request", "result", "cloud_storage_info"),
        ),
        ("resolve_and_apply", rt["resolve_and_apply"], ("client", "req", "path", "project_id", "tool_specs", "quiet")),
        ("wire_refresh_resolver", rt["wire_refresh_resolver"], ("client", "profile_name", "project_id")),
        ("relocate_video_output", rt["relocate_video_output"], ("result", "output_file")),
        ("cloud_info_from_path", rt["cloud_info_from_path"], ("target",)),
        ("_media_picker_metadata", rt["_media_picker_metadata"], ("media_ids", "profile_name")),
        ("resolve_max_credits", rt["resolve_max_credits"], ("cli_value", "configured")),
        ("_resolve_profile", rt["_resolve_profile"], ("profile",)),
        ("_make_provider_dir", rt["_make_provider_dir"], ("profile_name",)),
        ("exit_code_for", rt["exit_code_for"], ("exc",)),
        ("is_retryable", rt["is_retryable"], ("exc",)),
    ]

    inspect.signature(rt["FlowApiClient"]).bind(
        profile_dir=Path("."), visibility=rt["BrowserVisibility"].HEADED,
        transport="ui_automation", settings=settings, out_dir=Path("."),
    )
    inspect.signature(rt["OperationRecorder"].open).bind(settings=settings)
    sig_checks = _shared_sdk_signatures(rt["image_runtime"])
    for label, fn, required_params in targets:
        params = list(inspect.signature(fn).parameters.keys())
        missing = [p for p in required_params if p not in params]
        if missing:
            raise RuntimeError(f"Signature mismatch on {label}: missing {missing} (got {params})")
        sig_checks[label] = params

    names, files, projects = rt["_media_picker_metadata"]([], "self-test")
    if (names, files, projects) != ({}, {}, {}) or not rt["recorded_in_project"]("p", "p"):
        raise RuntimeError("UUID frame metadata contract mismatch")
    dto_fields = set(rt["GenerateVideoRequest"].__dataclass_fields__)
    required_dto = {
        "prompt",
        "mode",
        "aspect",
        "model",
        "duration",
        "count",
        "max_credits",
        "start_image",
        "start_image_ref_id",
        "end_image",
        "end_image_ref_id",
        "reference_images",
        "reference_entities",
        "reference_entity_names",
        "ui_mode",
        "resolution",
        "start_image_ref_in_project", "end_image_ref_in_project",
        "start_image_ref_display_name", "end_image_ref_display_name",
        "start_image_ref_local_path", "end_image_ref_local_path",
        "start_image_ref_local_sha256", "end_image_ref_local_sha256",
    }
    missing_dto = sorted(required_dto - dto_fields)
    if missing_dto:
        raise RuntimeError(f"GenerateVideoRequest missing fields: {missing_dto}")

    _emit({
        "ok": True,
        "event": "self_test",
        "page_max_idle_sec": _check_idle_lifecycle(),
        "gflow_version": getattr(rt["gflow_cli"], "__version__", "unknown"),
        "api_symbols_ok": True,
        "browser_engine": str(settings.browser_engine),
        "explicit_profile": explicit_profile,
        "i2v_default_model": rt["I2V_DEFAULT_MODEL"].value,
        "signature_checks": sig_checks,
        "chrome_launched": False,
        "network_requests": 0,
    })
    return 0


async def _check_page_alive(page: Any) -> tuple[bool, str, str]:
    """检查单个 Playwright Page 是否存活且停泊在合法页面。"""
    try:
        if page.is_closed():
            return False, "", "page_closed"
        href = str(await page.evaluate("() => String(document.location.href || '')"))
        if href.startswith("about:blank"):
            return True, href, "parked_about_blank"
        hostname = (urlparse(href).hostname or "").lower()
        if hostname == "google.com" or hostname.endswith((".google", ".google.com")):
            return True, href, "google_domain"
        return False, href, f"unexpected_url:{href[:80]}"
    except Exception as exc:
        return False, "", f"eval_error:{type(exc).__name__}"


async def _check_client_alive(client: Any) -> tuple[bool, str, str]:
    """兼容 migrated (flow.google.com) 停泊 about:blank 的浏览器会话探活。

    返回 (healthy, current_url, detail)。
    """
    gate = getattr(client, "_relaunch_gate", None)
    if getattr(client, "_unusable", False) or gate is not None and not gate.is_set():
        return False, "", "client_unavailable"
    has_queue = getattr(client, "_page_queue", None) is not None
    checkout_fn = getattr(client, "_checkout_page", None)
    checkin_fn = getattr(client, "_checkin_page", None)
    if has_queue and callable(checkout_fn) and callable(checkin_fn):
        try:
            page = await asyncio.wait_for(checkout_fn(), timeout=3.0)
        except Exception as exc:
            return False, "", f"eval_error:{type(exc).__name__}"
        try:
            return await asyncio.wait_for(_check_page_alive(page), timeout=3.0)
        except TimeoutError:
            return False, "", "eval_error:TimeoutError"
        finally:
            try:
                checkin_fn(page)
            except Exception:
                pass

    direct_page = getattr(client, "page", None)
    if direct_page is not None:
        try:
            return await asyncio.wait_for(_check_page_alive(direct_page), timeout=3.0)
        except TimeoutError:
            return False, "", "eval_error:TimeoutError"

    try:
        healthy = bool(await asyncio.wait_for(client.health_check(), timeout=3.0))
    except Exception as exc:
        return False, "", f"eval_error:{type(exc).__name__}"
    return healthy, "", "fallback_health_check" if healthy else "fallback_health_check_failed"


def _validate_request_profile(cmd: dict[str, Any], profile_name: str, rt: dict[str, Any]) -> None:
    req_profile = str(cmd.get("profile") or "").strip()
    if not req_profile:
        return
    session_profile = str(profile_name or "").strip() or "default"
    if req_profile != session_profile:
        raise rt["ConfigurationError"](
            f"Worker profile mismatch: session={profile_name!r}, job={req_profile!r}"
        )


def _summarize_video_upload_receipt(
    est_local_uploads: int,
    fallback_candidate_count: int,
    upload_phase_entered: bool,
    tracker: UploadEventTracker,
    *,
    in_place_succeeded: int = 0,
    in_place_uncertain: int = 0,
    in_place_reused: int = 0,
) -> dict[str, Any]:
    """根据真实观测到的 SDK 上传/复用事件与本地回退候选计算诚实上传回执（无证据时保留待对账语义）。"""
    if not upload_phase_entered:
        return {
            "upload_tokens": 0,
            "uploads_sent": False,
            "upload_uncertain": False,
            "observed_uploads": 0,
            "fallback_upload_candidates": int(fallback_candidate_count),
            "fallback_uploads_triggered": 0,
            "in_place_frame_uploads": int(in_place_succeeded),
            "in_place_frame_reused": int(in_place_reused),
        }
    confirmed = int(tracker.confirmed_uploads) + int(in_place_succeeded)
    fb_triggered = int(tracker.fallback_upload_triggers)
    fb_existing = int(tracker.existing_frame_selections)
    confirmed_from_fb = min(int(tracker.confirmed_uploads), fb_triggered)
    confirmed_from_local = max(0, int(tracker.confirmed_uploads) - confirmed_from_fb)
    unverified_local = max(0, int(est_local_uploads) - confirmed_from_local)
    unresolved_fb_slots = max(
        0,
        int(fallback_candidate_count) - min(int(fallback_candidate_count), fb_existing + fb_triggered),
    )
    inflight_fb = max(0, fb_triggered - confirmed_from_fb)
    uncertain_count = (
        max(unverified_local + inflight_fb, int(tracker.incomplete_uploads))
        + unresolved_fb_slots
        + int(in_place_uncertain)
    )
    total_tokens = confirmed + uncertain_count
    return {
        "upload_tokens": total_tokens,
        "uploads_sent": confirmed > 0,
        "upload_uncertain": uncertain_count > 0,
        "observed_uploads": confirmed,
        "fallback_upload_candidates": int(fallback_candidate_count),
        "fallback_uploads_triggered": fb_triggered,
        "in_place_frame_uploads": int(in_place_succeeded),
        "in_place_frame_reused": int(in_place_reused),
    }


async def _resolve_i2v_frame_via_in_place_upload(
    *,
    frame_path: Path,
    client: Any,
    recorder: Any,
    profile_name: str,
    profile_dir: Path,
    project_id: str,
    project_name: str | None,
    rt: dict[str, Any],
) -> tuple[Any | None, bool]:
    """复用 gflow image upload 同款 upload_reference_in_place 路径（含同项目 gflow.db 去重与落库）。

    返回 (ImageRef | None, reused_from_db)。当 host 不支持站内上传（返回 None，如 labs）时返回 (None, False) 回退原路径。
    """
    recorded_lookup = rt.get("recorded_in_place_upload")
    if callable(recorded_lookup):
        cached = recorded_lookup(recorder, profile_name, frame_path, project_id)
        if cached is not None and getattr(cached, "name", None) and getattr(cached, "display_name", None):
            return cached, True

    ref = await client.upload_reference_in_place(project_id, frame_path)
    if ref is None:
        return None, False

    asset_cls = rt.get("AssetInfo")
    project_cls = rt.get("ProjectInfo")
    record_upload_fn = getattr(recorder, "record_upload_image", None)
    if callable(asset_cls) and callable(project_cls) and callable(record_upload_fn):
        project_obj = project_cls(project_id=project_id, title=project_name or "")
        asset_obj = asset_cls(
            name=ref.name,
            project_id=project_id,
            workflow_id="",
            display_name=ref.display_name,
            width=0,
            height=0,
        )
        ds_err_cls = rt.get("DataStoreError", Exception)
        try:
            record_upload_fn(
                profile_name=profile_name,
                profile_dir=profile_dir,
                project=project_obj,
                asset=asset_obj,
                image_path=frame_path,
            )
        except ds_err_cls as ds_exc:
            rt["logger"].warning(
                "video.in_place_frame_record_failed",
                error_class=type(ds_exc).__name__,
                detail=getattr(ds_exc, "detail", None) or str(ds_exc),
                flow_media_id=ref.name,
            )
    return ref, False


async def _handle_generate_video(
    cmd: dict[str, Any],
    *,
    client: Any,
    recorder: Any,
    settings: Any,
    profile_name: str,
    profile_dir: Path,
    default_out_dir: Path,
    rt: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    t0 = time.monotonic()
    job_id = str(cmd.get("job_id") or "")
    mode_str = str(cmd.get("mode") or "t2v").strip().lower()
    upload_tokens = _compute_upload_tokens(cmd)
    fallback_candidate_count = 0
    up_tracker = UploadEventTracker()
    in_place_succeeded = 0
    in_place_uncertain = 0
    in_place_reused = 0
    preuploaded_frame_ids: dict[str, str] = {}

    project_id: str | None = str(cmd.get("project_id") or "").strip() or None
    project_name: str | None = str(cmd.get("project_name") or "").strip() or None
    req: Any = None
    started_media_ids: list[str] = []
    started_meta: dict[str, str | None] = {
        "media_id": None,
        "workflow_id": None,
        "flow_operation_id": None,
        "project_id": project_id,
    }
    op_kind_str = mode_str if mode_str in ("t2v", "i2v", "r2v") else "t2v"
    phase = "preflight"
    attempted = False
    upload_phase_entered = False

    def on_checkpoint(checkpoint: Any) -> None:
        nonlocal attempted
        attempted |= checkpoint.phase == "submit_attempted"

    try:
        _validate_request_profile(cmd, profile_name, rt)

        if "min_available_credits" in cmd:
            minimum = float(cmd["min_available_credits"])
            try:
                credits = (await asyncio.wait_for(client.get_credits(), timeout=60)).credits
            except rt["WafRejectionError"]:
                raise
            except Exception as exc:
                return {"ok": False, "exit_code": 45, "request_sent": False,
                        "upload_tokens": 0, "uploads_sent": False, "upload_uncertain": False,
                        "stderr": f"积分实时探测失败: {exc}"}, False
            if credits < minimum:
                return {"ok": False, "exit_code": 45, "request_sent": False,
                        "upload_tokens": 0, "uploads_sent": False, "upload_uncertain": False,
                        "stderr": f"账号剩余积分 {credits} 不满足保留底线或本波预算 {minimum:g}"}, False

        if cmd.get("check_health"):
            healthy, current_url, health_detail = await _check_client_alive(client)
            if not healthy:
                return (
                    {
                        "ok": False,
                        "exit_code": 15,
                        "job_id": job_id,
                        "error_type": "BrowserSessionClosedError",
                        "stderr": f"health_check failed before submit ({health_detail})",
                        "url": current_url,
                        "detail": health_detail,
                        "request_sent": False,
                        "session_dead": True,
                        "upload_tokens": 0,
                        "uploads_sent": False,
                        "upload_uncertain": False,
                        "elapsed_sec": round(time.monotonic() - t0, 3),
                    },
                    True,
                )

        if mode_str not in ("t2v", "i2v", "r2v"):
            raise ValueError(f"Unsupported video mode {mode_str!r}; expected 't2v', 'i2v', or 'r2v'")

        prompt = str(cmd.get("prompt") or "")
        if not prompt.strip():
            raise ValueError("generate_video command requires non-empty 'prompt'")

        mode_enum = rt["Mode"](mode_str)
        aspect_enum = rt["Aspect"].from_cli(str(cmd.get("aspect") or "16:9").strip())

        raw_model = cmd.get("model")
        model_str = str(raw_model).strip() if raw_model is not None and str(raw_model).strip() else None
        model_enum = rt["VideoModel"].from_cli(model_str)
        if mode_enum is rt["Mode"].I2V and model_enum is None:
            model_enum = rt["I2V_DEFAULT_MODEL"]

        raw_duration = cmd.get("duration")
        if raw_duration is None or (isinstance(raw_duration, str) and not raw_duration.strip()):
            duration_val: int | None = None
        elif isinstance(raw_duration, bool):
            raise ValueError(f"duration must be an integer, got {raw_duration!r}")
        else:
            duration_val = int(raw_duration)

        raw_resolution = cmd.get("resolution")
        resolution_val = (
            str(raw_resolution).strip()
            if raw_resolution is not None and str(raw_resolution).strip()
            else None
        )

        count = int(cmd.get("count") if cmd.get("count") is not None else 1)
        if not 1 <= count <= 4:
            raise ValueError(f"count must be 1..4, got {count}")

        raw_max_credits = cmd.get("max_credits")
        cli_max_credits = int(raw_max_credits) if raw_max_credits is not None else None
        effective_max_credits = rt["resolve_max_credits"](cli_max_credits, settings.max_credits)

        ui_mode_raw = str(cmd.get("ui_mode") or "").strip().lower()
        ui_mode_val = rt["UiMode"](ui_mode_raw) if ui_mode_raw else None

        start_raw = str(cmd.get("start_image") or "").strip() or None
        end_raw = str(cmd.get("end_image") or "").strip() or None
        start_path, start_ref_id = _classify_frame_input(start_raw, "start_image", rt)
        end_path, end_ref_id = _classify_frame_input(end_raw, "end_image", rt)

        project_ids: dict[str, str] = {}
        display_names: dict[str, str] = {}
        local_files: dict[str, tuple[Path, str]] = {}
        if start_ref_id or end_ref_id:
            display_names, local_files, project_ids = rt["_media_picker_metadata"](
                [start_ref_id, end_ref_id], profile_name
            )
        start_local = local_files.get(start_ref_id or "")
        end_local = local_files.get(end_ref_id or "")
        fallback_candidate_count = int(bool(start_ref_id and start_local and start_local[0] is not None)) + int(
            bool(end_ref_id and end_local and end_local[0] is not None)
        )

        ref_img_strs = [str(r).strip() for r in (cmd.get("reference_images") or []) if str(r).strip()]
        ref_img_paths: list[Path] = []
        for r in ref_img_strs:
            if is_media_uuid(r):
                raise ValueError(f"视频 reference_images (--ref) 仅支持本地文件路径，不支持站内媒体 UUID: {r}")
            rp = Path(r).resolve(strict=True)
            if not rp.is_file():
                raise FileNotFoundError(f"reference_image is not a file: {r}")
            ref_img_paths.append(rp)

        reference_entities = tuple(str(x).strip() for x in (cmd.get("reference_entities") or []) if str(x).strip())
        raw_v_enames = [str(x or "").strip() for x in (cmd.get("reference_entity_names") or [])]
        while raw_v_enames and not raw_v_enames[-1]:
            raw_v_enames.pop()
        reference_entity_names = tuple(raw_v_enames)

        output_file_str = str(cmd.get("output_file") or "").strip()
        output_file_path = Path(output_file_str) if output_file_str else None
        cmd_out_dir_str = str(cmd.get("out_dir") or "").strip()
        effective_out_dir = Path(cmd_out_dir_str) if cmd_out_dir_str else default_out_dir
        effective_out_dir.mkdir(parents=True, exist_ok=True)

        raw_poll_timeout = cmd.get("poll_timeout_s")
        poll_timeout_s = float(raw_poll_timeout) if raw_poll_timeout is not None else 600.0

        if project_id is None and project_name is not None:
            p_info = await client.create_project(title=project_name)
            project_id = p_info.project_id
            started_meta["project_id"] = project_id

        # i2v 本地首尾帧优先复用 gflow image upload 同款 upload_reference_in_place 路径：
        # 先在干净编辑器态完成站内上传并落库 gflow.db（同文件同项目自动去重 0 上传），
        # 再以站内 UUID + display_name 走 0 上传 i2v 提交流程，避开视频编辑态内联上传挂死。
        if (
            mode_enum is rt["Mode"].I2V
            and project_id is not None
            and (start_path is not None or end_path is not None)
            and callable(getattr(client, "upload_reference_in_place", None))
        ):
            for slot_name, frame_path in (("start", start_path), ("end", end_path)):
                if frame_path is None:
                    continue
                phase = "upload"
                upload_phase_entered = True
                try:
                    pre_ref, was_reused = await _resolve_i2v_frame_via_in_place_upload(
                        frame_path=frame_path,
                        client=client,
                        recorder=recorder,
                        profile_name=profile_name,
                        profile_dir=profile_dir,
                        project_id=project_id,
                        project_name=project_name,
                        rt=rt,
                    )
                except (ValueError, FileNotFoundError):
                    upload_tokens = 0
                    if in_place_succeeded == 0 and in_place_uncertain == 0:
                        upload_phase_entered = False
                    raise
                except BaseException:
                    in_place_uncertain += 1
                    upload_tokens = 0
                    raise
                if pre_ref is None:
                    continue
                if was_reused:
                    in_place_reused += 1
                else:
                    in_place_succeeded += 1
                upload_tokens = max(0, upload_tokens - 1)
                preuploaded_frame_ids[slot_name] = pre_ref.name
                display_names[pre_ref.name] = pre_ref.display_name
                project_ids[pre_ref.name] = project_id
                if slot_name == "start":
                    start_path = None
                    start_ref_id = pre_ref.name
                    start_local = None
                else:
                    end_path = None
                    end_ref_id = pre_ref.name
                    end_local = None

        req_kwargs: dict[str, Any] = {
            "prompt": prompt,
            "mode": mode_enum,
            "aspect": aspect_enum,
            "model": model_enum,
            "duration": duration_val,
            "resolution": resolution_val,
            "count": count,
            "start_image": start_path,
            "start_image_ref_id": start_ref_id,
            "end_image": end_path,
            "end_image_ref_id": end_ref_id,
            "start_image_ref_display_name": display_names.get(start_ref_id or "", ""),
            "end_image_ref_display_name": display_names.get(end_ref_id or "", ""),
            "start_image_ref_local_path": start_local[0] if start_local else None,
            "end_image_ref_local_path": end_local[0] if end_local else None,
            "start_image_ref_local_sha256": start_local[1] if start_local else "",
            "end_image_ref_local_sha256": end_local[1] if end_local else "",
            "start_image_ref_in_project": bool(start_ref_id and rt["recorded_in_project"](project_ids.get(start_ref_id), project_id)),
            "end_image_ref_in_project": bool(end_ref_id and rt["recorded_in_project"](project_ids.get(end_ref_id), project_id)),
            "project_name": project_name,
            "reference_images": tuple(ref_img_paths),
            "reference_entities": reference_entities,
            "reference_entity_names": reference_entity_names,
            "ui_mode": ui_mode_val,
            "max_credits": effective_max_credits,
        }
        req = rt["GenerateVideoRequest"](**req_kwargs)

        req = await rt["resolve_and_apply"](
            client,
            req,
            path="video",
            project_id=project_id,
            tool_specs=(),
            quiet=True,
        )

        def on_started(started: Any) -> None:
            started_media_ids.append(started.media_id)
            started_meta["media_id"] = started.media_id
            started_meta["workflow_id"] = started.workflow_id
            started_meta["flow_operation_id"] = started.flow_operation_id
            if started.project_id:
                started_meta["project_id"] = started.project_id
            try:
                recorder.record_started_video(
                    profile_name=profile_name,
                    profile_dir=profile_dir,
                    request=req,
                    started=started,
                )
            except rt["DataStoreError"] as ds_exc:
                rt["logger"].warning(
                    "data.persistence_failed_after_success",
                    error_class=type(ds_exc).__name__,
                    detail=getattr(ds_exc, "detail", None) or str(ds_exc),
                    flow_media_id=started.media_id,
                )

        name_resolver = rt["wire_refresh_resolver"](
            client, profile_name=profile_name, project_id=project_id
        )
        resolver_kw: dict[str, Any] = (
            {} if name_resolver is None else {"name_resolver": name_resolver}
        )

        phase = "submit"
        upload_phase_entered = True
        with observe_sdk_upload_events(rt.get("structlog")) as observed_tracker:
            up_tracker = observed_tracker
            result = await client.generate_video(
                req=req,
                project_id=project_id,
                out_dir=effective_out_dir,
                poll_timeout_s=poll_timeout_s,
                download=True,
                on_started=on_started,
                on_checkpoint=on_checkpoint,
                **resolver_kw,
            )

        if output_file_path is not None:
            result = rt["relocate_video_output"](result, output_file_path)

        try:
            recorder.record_completed_video(
                profile_name=profile_name,
                _profile_dir=profile_dir,
                request=req,
                result=result,
                cloud_storage_info=(
                    rt["cloud_info_from_path"](result.local_path)
                    if result.local_path is not None
                    else None
                ),
            )
        except rt["DataStoreError"] as ds_exc:
            rt["logger"].warning(
                "data.persistence_failed_after_success",
                error_class=type(ds_exc).__name__,
                detail=getattr(ds_exc, "detail", None) or str(ds_exc),
                flow_media_id=result.status.media_id,
                local_path=str(result.local_path) if result.local_path is not None else None,
            )

        res_media_id = result.status.media_id or started_meta["media_id"]
        res_workflow_id = result.workflow_id or started_meta["workflow_id"]
        res_flow_op_id = result.flow_operation_id or started_meta["flow_operation_id"]
        res_project_id = result.project_id or project_id or started_meta["project_id"]

        up_receipt = _summarize_video_upload_receipt(
            upload_tokens,
            fallback_candidate_count,
            upload_phase_entered,
            up_tracker,
            in_place_succeeded=in_place_succeeded,
            in_place_uncertain=in_place_uncertain,
            in_place_reused=in_place_reused,
        )
        if not result.status.succeeded:
            reasons = list(result.status.failure_reasons or ())
            parts = list(reasons)
            if result.status.error_message:
                parts.append(str(result.status.error_message))
            stderr_msg = " | ".join(p for p in parts if p) or "Video generation failed with unknown reason"
            return (
                {
                    "ok": False,
                    "exit_code": 1,
                    "job_id": job_id,
                    "profile": profile_name,
                    "error_type": "VideoGenerationFailed",
                    "stderr": stderr_msg,
                    "failure_reasons": reasons,
                    "media_id": res_media_id,
                    "workflow_id": res_workflow_id,
                    "project_id": res_project_id,
                    "request_sent": True,
                    "charged": "maybe",
                    **up_receipt,
                    "elapsed_sec": round(time.monotonic() - t0, 3),
                },
                False,
            )

        return (
            {
                "ok": True,
                "exit_code": 0,
                "job_id": job_id,
                "profile": profile_name,
                "media_id": res_media_id,
                "workflow_id": res_workflow_id,
                "flow_operation_id": res_flow_op_id,
                "project_id": res_project_id,
                "local_path": str(result.local_path) if result.local_path is not None else "",
                "quoted_credits": result.quoted_credits,
                "route": result.route,
                "visibility": result.visibility,
                "retried": result.retried,
                **({"preuploaded_frame_ids": preuploaded_frame_ids} if preuploaded_frame_ids else {}),
                **up_receipt,
                "request_sent": True,
                "elapsed_sec": round(time.monotonic() - t0, 3),
            },
            False,
        )
    except Exception as exc:
        rc = _exit_code_for_exception(exc, rt)
        request_sent = _determine_request_sent(exc, rt, phase=phase, remote_started=bool(started_media_ids or started_meta["media_id"]), attempted=attempted)
        op_kind_enum = rt["OperationKind"](op_kind_str)
        rt["record_failed_operation_safe"](
            recorder,
            logger=rt["logger"],
            profile_name=profile_name,
            profile_dir=profile_dir,
            command=f"video {op_kind_enum.value}",
            mode=op_kind_enum,
            exc=exc,
            request=req,
            flow_project_id=project_id,
            flow_media_ids=started_media_ids,
        )
        session_dead = isinstance(exc, (rt["BrowserSessionClosedError"], rt["RelaunchFailed"]))
        is_gflow_err = isinstance(exc, rt["GFlowError"])
        charged = getattr(exc, "charged", None) if is_gflow_err else None
        retryable = bool(rt["is_retryable"](exc)) if is_gflow_err else False
        next_action = exc.resolved_next_action() if is_gflow_err else "none"
        media_id = (
            getattr(exc, "media_id", None)
            or getattr(exc, "operation_id", None)
            or (started_media_ids[0] if started_media_ids else None)
            or None
        )
        incident_ref = getattr(exc, "incident_ref", None)
        incident_id = getattr(incident_ref, "id", None) if incident_ref is not None else None

        fail_receipt = _summarize_video_upload_receipt(
            upload_tokens,
            fallback_candidate_count,
            upload_phase_entered,
            up_tracker,
            in_place_succeeded=in_place_succeeded,
            in_place_uncertain=in_place_uncertain,
            in_place_reused=in_place_reused,
        )
        payload: dict[str, Any] = {
            "ok": False,
            "exit_code": rc,
            "job_id": job_id,
            "profile": profile_name,
            "error_type": type(exc).__name__,
            "stderr": _format_exception_stderr(exc),
            "charged": charged,
            "retryable": retryable,
            "next_action": next_action,
            "media_id": media_id if media_id else None,
            **({"preuploaded_frame_ids": preuploaded_frame_ids} if preuploaded_frame_ids else {}),
            **worker_error_fields(exc, rt),
            "request_sent": request_sent,
            **fail_receipt,
            "elapsed_sec": round(time.monotonic() - t0, 3),
        }
        if session_dead or payload.get("session_dead"):
            payload["session_dead"] = True
        return payload, session_dead


async def _handle_upscale_video(
    cmd: dict[str, Any],
    *,
    client: Any,
    profile_name: str,
    rt: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    t0 = time.monotonic()
    job_id = str(cmd.get("job_id") or "")
    media_id = str(cmd.get("media_id") or "").strip()
    project_id = str(cmd.get("project_id") or "").strip()
    scale = str(cmd.get("scale") or "1080p").strip() or "1080p"
    output_file_str = str(cmd.get("output_file") or "").strip()
    out_dir_str = str(cmd.get("out_dir") or "").strip()
    phase = "preflight"

    try:
        _validate_request_profile(cmd, profile_name, rt)
        if scale not in ("1080p", "4k"):
            raise ValueError("MP4 覆盖仅支持 1080p/4k")
        if not media_id:
            raise ValueError("upscale_video command requires non-empty 'media_id'")
        if not project_id:
            raise ValueError("upscale_video command requires non-empty 'project_id'")
        if not output_file_str:
            raise ValueError("upscale_video command requires non-empty 'output_file'")

        if cmd.get("check_health"):
            healthy, current_url, health_detail = await _check_client_alive(client)
            if not healthy:
                return (
                    {
                        "ok": False,
                        "op": "upscale_video",
                        "exit_code": 15,
                        "job_id": job_id,
                        "media_id": media_id,
                        "project_id": project_id,
                        "scale": scale,
                        "error_type": "BrowserSessionClosedError",
                        "error_class": "BrowserSessionClosedError",
                        "error_detail": f"health_check failed before submit ({health_detail})",
                        "stderr": f"health_check failed before submit ({health_detail})",
                        "stdout": "",
                        "url": current_url,
                        "detail": health_detail,
                        "charged": "no",
                        "request_sent": False,
                        "session_dead": True,
                        "elapsed_sec": round(time.monotonic() - t0, 3),
                    },
                    True,
                )

        if out_dir_str:
            Path(out_dir_str).mkdir(parents=True, exist_ok=True)
        out_path = Path(output_file_str)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        phase = "upscale"
        target = await client.upsample_video(
            media_id=media_id,
            project_id=project_id,
            scale=scale,
            out_path=out_path,
        )
        final_path = Path(target) if target is not None else out_path
        if not final_path.is_file() and out_path.is_file():
            final_path = out_path
        if not final_path.is_file():
            raise RuntimeError(f"Upscaled video output missing: {final_path}")
        size = final_path.stat().st_size

        return (
            {
                "ok": True,
                "op": "upscale_video",
                "job_id": job_id,
                "profile": profile_name,
                "media_id": media_id,
                "project_id": project_id,
                "scale": scale,
                "output_file": str(final_path),
                "size": size,
                "request_sent": True,
                "exit_code": 0,
                "charged": "no" if scale == "1080p" else "maybe",
                "route": client.upscale_route.value,
                "visibility": client.visibility.value,
                "retried": False,
                "session_dead": False,
                "elapsed_sec": round(time.monotonic() - t0, 3),
            },
            False,
        )
    except Exception as exc:
        rc = _exit_code_for_exception(exc, rt)
        request_sent = _determine_request_sent(exc, rt, phase=phase)
        session_dead = isinstance(exc, (rt["BrowserSessionClosedError"], rt["RelaunchFailed"]))
        is_gflow_err = isinstance(exc, rt["GFlowError"])
        charged = getattr(exc, "charged", None) if is_gflow_err else None
        retryable = bool(rt["is_retryable"](exc)) if is_gflow_err else False
        next_action = exc.resolved_next_action() if is_gflow_err else "none"
        err_media_id = (
            getattr(exc, "media_id", None)
            or getattr(exc, "operation_id", None)
            or media_id
            or None
        )
        incident_ref = getattr(exc, "incident_ref", None)
        incident_id = getattr(incident_ref, "id", None) if incident_ref is not None else None
        err_cls = type(exc).__name__
        err_msg = _format_exception_stderr(exc)
        rt["logger"].warning(
            "upscale_video.failed",
            job_id=job_id,
            media_id=media_id,
            project_id=project_id,
            scale=scale,
            error_class=err_cls,
            detail=err_msg,
        )
        payload: dict[str, Any] = {
            "ok": False,
            "op": "upscale_video",
            "exit_code": rc,
            "job_id": job_id,
            "media_id": err_media_id,
            "project_id": project_id or None,
            "scale": scale,
            "error_type": err_cls,
            "error_class": err_cls,
            "error_detail": err_msg,
            "stderr": err_msg,
            "stdout": "",
            "charged": charged,
            "retryable": retryable,
            "next_action": next_action,
            **worker_error_fields(exc, rt),
            "request_sent": request_sent,
            "session_dead": session_dead,
            "elapsed_sec": round(time.monotonic() - t0, 3),
        }
        return payload, session_dead


async def _run_session(args: argparse.Namespace) -> int:
    if (blocked := TrafficGovernor(Path(args.ledger_path)).network_block()) is not None:
        rc, detail = blocked
        _emit({"ok": False, "exit_code": rc, "stderr": detail, "request_sent": False})
        return rc
    rt = _load_gflow_runtime()
    settings = _load_settings_with_engine(rt, args.browser_engine)
    explicit_profile = args.profile or getattr(settings, "profile", None) or None
    try:
        profile_name = rt["_resolve_profile"](explicit_profile)
        iso_meta = enforce_worker_process_isolation(profile_name, verify_egress=True)
        if iso_meta.get("isolated"):
            settings = _load_settings_with_engine(rt, args.browser_engine)
        profile_dir = rt["_make_provider_dir"](profile_name)
        validate_chrome_profile(profile_dir, settings)
        install_gflow_client_pacing()
    except AccountIsolationError as exc:
        _emit({
            "ok": False,
            "exit_code": EXIT_HARD_BLOCK,
            "error_type": "AccountIsolationError",
            "stderr": str(exc),
            "request_sent": False,
        })
        return EXIT_HARD_BLOCK
    except rt["GFlowError"] as exc:
        rc = _exit_code_for_exception(exc, rt)
        _emit({"ok": False, "exit_code": rc, "stderr": str(exc), "request_sent": False, **worker_error_fields(exc, rt)})
        return rc
    except SystemExit as exc:
        rc = int(exc.code) if isinstance(exc.code, int) else 2
        _emit({
            "ok": False,
            "exit_code": rc,
            "error_type": "ConfigurationError",
            "stderr": f"Profile resolution failed (exit={rc})",
            "request_sent": False,
        })
        return rc

    out_dir = Path(args.out_dir)
    recorder = rt["OperationRecorder"].open(settings)
    lifecycle = _WarmPageLifecycle(
        max_mints=getattr(args, "page_max_mints", DAEMON_PAGE_MAX_MINTS),
        max_age_sec=getattr(args, "page_max_age_sec", DAEMON_PAGE_MAX_AGE),
    )
    try:
        api_client = rt["FlowApiClient"](
            profile_dir=profile_dir,
            visibility=rt["BrowserVisibility"].HEADED,
            transport="ui_automation",
            settings=settings,
            out_dir=out_dir,
        )
        async with track_session_chrome(
            api_client, Path(args.ledger_path), getattr(args, "launch_id", ""), "warm_init",
        ) as client:
            if is_real_playwright_page(getattr(client, "_page", None)):
                await wait_client_cooldown(
                    FLOW_SESSION_STARTUP_WAIT_MIN_SEC,
                    FLOW_SESSION_STARTUP_WAIT_MAX_SEC,
                    event="session_startup_cooldown",
                    reason="video_warm_session_init",
                )
            _emit({
                "ok": True,
                "event": "ready",
                "profile": profile_name,
                "browser_engine": str(settings.browser_engine),
                "gflow_version": rt["gflow_cli"].__version__,
                "visibility": client.visibility.value,
                "transport": client.transport.name,
                "chrome_channel": "chrome",
            })
            while True:
                raw_line = await asyncio.to_thread(sys.stdin.readline)
                if raw_line == "":
                    break
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    cmd = json.loads(line)
                except json.JSONDecodeError as exc:
                    _emit({
                        "ok": False,
                        "exit_code": 2,
                        "error_type": "JSONDecodeError",
                        "stderr": str(exc),
                        "request_sent": False,
                    })
                    continue

                op = str(cmd.get("op") or "").strip().lower()
                if op in (*CAPABILITIES, "health_check", "rotate_page") and (blocked := TrafficGovernor(Path(args.ledger_path)).network_block()) is not None:
                    rc, detail = blocked
                    _emit({"ok": False, "exit_code": rc, "stderr": detail, "request_sent": False})
                    break
                if op == "ping":
                    try:
                        page_open = bool(not client.page.is_closed())
                    except Exception:
                        page_open = False
                    _emit({
                        "ok": True,
                        "event": "pong",
                        "page_open": page_open,
                        "browser_engine": _current_browser_engine(str(settings.browser_engine)),
                        **lifecycle.status_fields(),
                    })
                elif op == "health_check":
                    healthy, current_url, detail = await _check_client_alive(client)
                    _emit({
                        "ok": True,
                        "event": "health_check",
                        "healthy": healthy,
                        "url": current_url,
                        "detail": detail,
                        "browser_engine": _current_browser_engine(str(settings.browser_engine)),
                        **lifecycle.status_fields(),
                    })
                elif op == "rotate_page":
                    reason = str(cmd.get("reason") or "manual_rotate")
                    rot = await _rotate_warm_page(client, reason=reason)
                    if rot.get("rotated"):
                        lifecycle.reset(rotated=True)
                    _emit({
                        "ok": bool(rot.get("rotated")),
                        "event": "page_rotated",
                        **rot,
                        **lifecycle.status_fields(),
                    })
                elif op == "shutdown":
                    _emit({"ok": True, "event": "bye"})
                    break
                elif op in _IMAGE_AND_CHARACTER_OPS:
                    payload, session_dead = await _dispatch_real_new_op(
                        op, cmd, out_dir, profile_name, profile_dir, lifecycle, client, recorder, rt,
                    )
                    _emit(payload)
                    if session_dead or payload.get("session_dead"):
                        break
                elif op == "generate_video":
                    await _apply_real_pre_lifecycle(cmd, client, lifecycle)
                    payload, session_dead = await _handle_generate_video(
                        cmd,
                        client=client,
                        recorder=recorder,
                        settings=settings,
                        profile_name=profile_name,
                        profile_dir=profile_dir,
                        default_out_dir=out_dir,
                        rt=rt,
                    )
                    await _apply_real_post_lifecycle(payload, client, lifecycle)
                    _emit(payload)
                    if session_dead or payload.get("session_dead"):
                        break
                elif op == "upscale_video":
                    await _apply_real_pre_lifecycle(cmd, client, lifecycle)
                    payload, session_dead = await _handle_upscale_video(
                        cmd,
                        client=client,
                        profile_name=profile_name,
                        rt=rt,
                    )
                    await _apply_real_post_lifecycle(payload, client, lifecycle)
                    _emit(payload)
                    if session_dead or payload.get("session_dead"):
                        break
                else:
                    _emit({
                        "ok": False,
                        "exit_code": 2,
                        "error_type": "ValueError",
                        "stderr": f"Unknown op: {op!r}",
                        "request_sent": False,
                    })
    except Exception as exc:
        rc = _exit_code_for_exception(exc, rt)
        _emit({
            "ok": False,
            "exit_code": rc,
            "error_type": type(exc).__name__,
            "stderr": _format_exception_stderr(exc),
            "request_sent": False,
            **worker_error_fields(exc, rt),
        })
        return rc
    finally:
        recorder.close()
    return 0


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _emit_safe(obj: dict[str, Any]) -> None:
    try:
        _emit(obj)
    except OSError:
        pass


def _write_daemon_state_atomic(state_path: Path, state: dict[str, Any]) -> None:
    payload = dict(state)
    payload.setdefault("browser_engine", _current_browser_engine())
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_name(f"{state_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, state_path)


def _cleanup_daemon_state(state_path: Path, owner_pid: int) -> None:
    try:
        if not state_path.exists():
            return
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("pid") == owner_pid:
            state_path.unlink(missing_ok=True)
    except Exception:
        pass


def _resolve_state_file_path(raw_state_file: str, profile: str) -> Path:
    stripped = str(raw_state_file or "").strip()
    if stripped:
        return Path(stripped)
    safe_profile = re.sub(r"[^A-Za-z0-9._-]+", "_", profile or "default")
    return Path.home() / ".gemini" / f"gflow_video_daemon_{safe_profile}.json"


@asynccontextmanager
async def _open_daemon_runtime(args: argparse.Namespace, out_dir: Path):
    """按 mock/真实模式初始化并返回常驻守护所需的运行时上下文。"""
    if args.mock_ipc:
        eff_mock_profile = args.profile or resolve_default_gflow_profile_offline("") or "mock"
        yield {
            "client": None,
            "recorder": None,
            "settings": None,
            "profile_name": eff_mock_profile,
            "profile_dir": Path("."),
            "engine": str(args.browser_engine),
            "gflow_version": "mock",
            "isolation": {"isolated": False, "reason": "mock_ipc"},
            "rt": None,
        }
        return

    rt = _load_gflow_runtime()
    settings = _load_settings_with_engine(rt, args.browser_engine)
    explicit_profile = args.profile or getattr(settings, "profile", None) or None
    profile_name = rt["_resolve_profile"](explicit_profile)
    iso_meta = enforce_worker_process_isolation(profile_name, verify_egress=True)
    if iso_meta.get("isolated"):
        settings = _load_settings_with_engine(rt, args.browser_engine)
        print(
            f"[Flow账号隔离] {json.dumps({'event': 'daemon_isolation_locked', 'profile': profile_name, 'proxy': iso_meta.get('proxy'), 'verified_exit_ip': iso_meta.get('verified_exit_ip')}, ensure_ascii=False, separators=(',', ':'))}",
            file=sys.stderr,
            flush=True,
        )
    profile_dir = rt["_make_provider_dir"](profile_name)
    validate_chrome_profile(profile_dir, settings)
    install_gflow_client_pacing()
    recorder = rt["OperationRecorder"].open(settings)
    try:
        api_client = rt["FlowApiClient"](
            profile_dir=profile_dir,
            visibility=rt["BrowserVisibility"].HEADED,
            transport="ui_automation",
            settings=settings,
            out_dir=out_dir,
        )
        async with track_session_chrome(
            api_client, Path(args.ledger_path), getattr(args, "launch_id", ""), "daemon_init",
        ) as client:
            yield {
                "client": client,
                "recorder": recorder,
                "settings": settings,
                "profile_name": profile_name,
                "profile_dir": profile_dir,
                "engine": str(settings.browser_engine),
                "gflow_version": getattr(rt["gflow_cli"], "__version__", "unknown"),
                "isolation": iso_meta,
                "rt": rt,
            }
    finally:
        recorder.close()


async def _serve_tcp_daemon(args: argparse.Namespace) -> int:
    """本机环回常驻热会话 TCP JSONL 守护模式（支持真 FlowApiClient 与 --mock-ipc）。"""
    out_dir = Path(args.out_dir)
    token = (
        args.auth_token.strip()
        if getattr(args, "auth_token", None) and str(args.auth_token).strip()
        else secrets.token_hex(24)
    )
    idle_timeout_sec = float(args.idle_timeout_sec)
    if not (0 < idle_timeout_sec <= DAEMON_IDLE_TIMEOUT
            and 0 < args.page_max_mints <= 30 and 0 < args.page_max_age_sec <= 3600):
        _emit_safe({"ok": False, "exit_code": 2, "stderr": "daemon 热窗必须有界", "request_sent": False})
        return 2
    governor = TrafficGovernor(Path(args.ledger_path))
    if not args.mock_ipc and (blocked := governor.network_block()) is not None:
        rc, detail = blocked
        _emit_safe({"ok": False, "exit_code": rc, "stderr": detail, "request_sent": False})
        return rc

    state_path: Path | None = None
    try:
        async with _open_daemon_runtime(args, out_dir) as ctx:
            if args.mock_ipc and args.launch_id:
                governor.record_chrome_launch(args.launch_id, "daemon_init")
            client = ctx["client"]
            if not args.mock_ipc and is_real_playwright_page(getattr(client, "_page", None)):
                await wait_client_cooldown(
                    FLOW_SESSION_STARTUP_WAIT_MIN_SEC,
                    FLOW_SESSION_STARTUP_WAIT_MAX_SEC,
                    event="session_startup_cooldown",
                    reason="daemon_init",
                )
            recorder = ctx["recorder"]
            settings = ctx["settings"]
            profile_name = ctx["profile_name"]
            profile_dir = ctx["profile_dir"]
            engine_name = ctx["engine"]
            rt = ctx["rt"]
            capabilities = {
                "requested_profile": args.profile or "",
                "profile": profile_name,
                "visibility": "headed" if args.mock_ipc else client.visibility.value,
                "transport": "ui_automation" if args.mock_ipc else client.transport.name,
                "chrome_channel": "chrome",
                "gflow_version": ctx["gflow_version"],
                "engine": engine_name,
                "idle_timeout_sec": idle_timeout_sec,
                "page_max_mints": args.page_max_mints,
                "page_max_age_sec": args.page_max_age_sec,
                "capabilities": list(CAPABILITIES),
                "chrome_launch_id": args.launch_id,
                "ledger_path": str(governor.ledger_path.resolve()),
                "isolation_proxy": str((ctx.get("isolation") or {}).get("proxy") or ""),
                "verified_exit_ip": str((ctx.get("isolation") or {}).get("verified_exit_ip") or ""),
            }

            state_path = _resolve_state_file_path(args.state_file, args.profile)

            started_at = time.time()
            started_iso = _iso_utc(started_at)
            last_active_at = started_at
            last_active_iso = started_iso
            jobs_run = 0
            actual_port = 0
            op_lock = asyncio.Lock()
            shutdown_event = asyncio.Event()
            accepting_jobs = True
            lifecycle = _WarmPageLifecycle(
                max_mints=getattr(args, "page_max_mints", DAEMON_PAGE_MAX_MINTS),
                max_age_sec=getattr(args, "page_max_age_sec", DAEMON_PAGE_MAX_AGE),
            )

            def _build_state() -> dict[str, Any]:
                return {
                    "pid": os.getpid(),
                    "host": args.host,
                    "port": actual_port,
                    "token": token,
                    "profile": profile_name,
                    "engine": engine_name,
                    "browser_engine": _current_browser_engine(engine_name),
                    "started_at": started_at,
                    "started_iso": started_iso,
                    "last_active_at": last_active_at,
                    "last_active_iso": last_active_iso,
                    "jobs_run": jobs_run,
                    "idle_timeout_sec": idle_timeout_sec,
                    "mock_ipc": bool(args.mock_ipc),
                    **capabilities,
                    **lifecycle.status_fields(),
                }

            async def _write_json_line(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
                writer.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                await writer.drain()

            async def _handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                nonlocal jobs_run, last_active_at, last_active_iso, accepting_jobs
                trigger_shutdown = False
                try:
                    try:
                        raw_line = await asyncio.wait_for(reader.readline(), timeout=30.0)
                    except asyncio.TimeoutError:
                        return
                    if not raw_line:
                        return
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        return

                    try:
                        req = json.loads(line)
                    except json.JSONDecodeError as exc:
                        await _write_json_line(writer, {
                            "ok": False,
                            "exit_code": 2,
                            "error_type": "JSONDecodeError",
                            "stderr": str(exc),
                            "request_sent": False,
                        })
                        return

                    if not isinstance(req, dict):
                        await _write_json_line(writer, {
                            "ok": False,
                            "exit_code": 2,
                            "error_type": "ValueError",
                            "stderr": "Request must be a JSON object",
                            "request_sent": False,
                        })
                        return

                    raw_token = req.get("token")
                    if not (isinstance(raw_token, str) and hmac.compare_digest(raw_token, token)):
                        await _write_json_line(writer, {
                            "ok": False,
                            "error_kind": "Unauthorized",
                            "error": "invalid token",
                        })
                        return

                    op = str(req.get("op") or "").strip().lower()
                    if op == "ping":
                        resp = {
                            "ok": True,
                            "event": "pong",
                            "pid": os.getpid(),
                            "profile": profile_name,
                            "browser_engine": _current_browser_engine(engine_name),
                            "host": args.host,
                            "port": actual_port,
                            "jobs_run": jobs_run,
                            "uptime_sec": round(time.time() - started_at, 3),
                            "last_active_at": last_active_at,
                            "last_active_iso": last_active_iso,
                            "idle_timeout_sec": idle_timeout_sec,
                            "mock_ipc": bool(args.mock_ipc),
                            **capabilities,
                            **lifecycle.status_fields(),
                        }
                    elif op in (*CAPABILITIES, "health_check", "rotate_page") and (
                        not accepting_jobs or not args.mock_ipc and governor.network_block() is not None
                    ):
                        resp = {"ok": False, "exit_code": 43, "request_sent": False, "stderr": "Flow 会话已停机或账本熔断"}
                    elif op == "health_check":
                        async with op_lock:
                            if args.mock_ipc:
                                mock_healthy = req.get("mock_healthy")
                                resp = {
                                    "ok": True,
                                    "healthy": True if mock_healthy is None else bool(mock_healthy),
                                    "url": "about:blank",
                                    "detail": "mock_parked",
                                    "browser_engine": _current_browser_engine(engine_name),
                                    "jobs_run": jobs_run,
                                    **lifecycle.status_fields(),
                                }
                            else:
                                healthy, current_url, detail = await _check_client_alive(client)
                                resp = {
                                    "ok": True,
                                    "healthy": healthy,
                                    "url": current_url,
                                    "detail": detail,
                                    "browser_engine": _current_browser_engine(engine_name),
                                    "jobs_run": jobs_run,
                                    **lifecycle.status_fields(),
                                }
                    elif op == "rotate_page":
                        async with op_lock:
                            reason = str(req.get("reason") or "manual_rotate")
                            if args.mock_ipc:
                                lifecycle.reset(rotated=True)
                                resp = {
                                    "ok": True,
                                    "event": "page_rotated",
                                    "rotated": True,
                                    "reason": reason,
                                    "closed_old_pages": 1,
                                    **lifecycle.status_fields(),
                                }
                            else:
                                rot = await _rotate_warm_page(client, reason=reason)
                                if rot.get("rotated"):
                                    lifecycle.reset(rotated=True)
                                resp = {
                                    "ok": bool(rot.get("rotated")),
                                    "event": "page_rotated",
                                    **rot,
                                    **lifecycle.status_fields(),
                                }
                            last_active_at = time.time()
                            last_active_iso = _iso_utc(last_active_at)
                            _write_daemon_state_atomic(state_path, _build_state())
                    elif op in CAPABILITIES:
                        async with op_lock:
                            if not accepting_jobs or not args.mock_ipc and governor.network_block() is not None:
                                await _write_json_line(writer, {"ok": False, "exit_code": 43, "request_sent": False, "stderr": "Flow 会话已停机或账本熔断"})
                                return
                            is_first_job = jobs_run == 0
                            page_rotations = lifecycle.page_rotations
                            if op in _IMAGE_AND_CHARACTER_OPS:
                                if args.mock_ipc:
                                    payload, session_dead = _dispatch_mock_new_op(op, req, out_dir, profile_name, lifecycle)
                                else:
                                    payload, session_dead = await _dispatch_real_new_op(
                                        op, req, out_dir, profile_name, profile_dir, lifecycle, client, recorder, rt,
                                    )
                            elif op == "upscale_video":
                                if args.mock_ipc:
                                    _apply_mock_pre_lifecycle(req, lifecycle)
                                    payload, session_dead = _handle_mock_upscale_video(
                                        req,
                                        out_dir,
                                        session_profile=profile_name,
                                    )
                                    _apply_mock_post_lifecycle(payload, lifecycle)
                                else:
                                    await _apply_real_pre_lifecycle(req, client, lifecycle)
                                    payload, session_dead = await _handle_upscale_video(
                                        req,
                                        client=client,
                                        profile_name=profile_name,
                                        rt=rt,
                                    )
                                    await _apply_real_post_lifecycle(payload, client, lifecycle)
                            else:
                                if args.mock_ipc:
                                    mismatch = _check_mock_profile_mismatch(req, profile_name)
                                    if mismatch:
                                        payload, session_dead = (
                                            {
                                                "ok": False,
                                                "exit_code": 11,
                                                "job_id": str(req.get("job_id") or ""),
                                                "error_type": "ConfigurationError",
                                                "stderr": mismatch,
                                                "charged": "no",
                                                "retryable": False,
                                                "next_action": "fix_input",
                                                "request_sent": False,
                                                **lifecycle.status_fields(),
                                            },
                                            False,
                                        )
                                    else:
                                        _apply_mock_pre_lifecycle(req, lifecycle)
                                        payload, session_dead = _handle_mock_generate_video(req, out_dir)
                                        _apply_mock_post_lifecycle(payload, lifecycle)
                                else:
                                    await _apply_real_pre_lifecycle(req, client, lifecycle)
                                    payload, session_dead = await _handle_generate_video(
                                        req,
                                        client=client,
                                        recorder=recorder,
                                        settings=settings,
                                        profile_name=profile_name,
                                        profile_dir=profile_dir,
                                        default_out_dir=out_dir,
                                        rt=rt,
                                    )
                                    await _apply_real_post_lifecycle(payload, client, lifecycle)
                            jobs_run += 1
                            last_active_at = time.time()
                            last_active_iso = _iso_utc(last_active_at)
                            payload.setdefault("profile", profile_name)
                            payload["daemon_jobs_run"] = jobs_run
                            payload["jobs_run"] = jobs_run
                            payload["browser_engine"] = _current_browser_engine(engine_name)
                            payload["page_rotated"] = lifecycle.page_rotations > page_rotations
                            payload.setdefault("upload_tokens", 0)
                            payload["is_first_job_in_session"] = is_first_job
                            _write_daemon_state_atomic(state_path, _build_state())
                            if session_dead or payload.get("session_dead"):
                                accepting_jobs = False
                                trigger_shutdown = True
                            resp = payload
                    elif op == "shutdown":
                        resp = {
                            "ok": True,
                            "event": "shutdown",
                            "jobs_run": jobs_run,
                        }
                        trigger_shutdown = True
                    else:
                        resp = {
                            "ok": False,
                            "exit_code": 2,
                            "error_type": "ValueError",
                            "stderr": f"Unknown op: {op!r}",
                            "request_sent": False,
                        }

                    await _write_json_line(writer, resp)
                finally:
                    if trigger_shutdown:
                        shutdown_event.set()
                    try:
                        writer.close()
                        await writer.wait_closed()
                    except Exception:
                        pass

            async def _idle_watchdog() -> None:
                while not shutdown_event.is_set():
                    try:
                        await asyncio.wait_for(shutdown_event.wait(), timeout=5.0)
                        break
                    except asyncio.TimeoutError:
                        if (time.time() - last_active_at) >= idle_timeout_sec and not op_lock.locked():
                            shutdown_event.set()
                            break

            server = await asyncio.start_server(
                _handle_conn,
                host=args.host,
                port=args.port,
                limit=1024 * 1024,
            )
            actual_port = int(server.sockets[0].getsockname()[1])
            _write_daemon_state_atomic(state_path, _build_state())
            _emit_safe({
                "ok": True,
                "event": "ready",
                "mode": "serve_tcp",
                "pid": os.getpid(),
                "host": args.host,
                "port": actual_port,
                "state_file": str(state_path),
                "profile": profile_name,
                "browser_engine": engine_name,
                **capabilities,
                "mock_ipc": bool(args.mock_ipc),
            })

            watchdog_task = asyncio.create_task(_idle_watchdog()) if idle_timeout_sec > 0 else None
            try:
                await shutdown_event.wait()
            finally:
                if watchdog_task is not None:
                    watchdog_task.cancel()
                    try:
                        await watchdog_task
                    except asyncio.CancelledError:
                        pass
                server.close()
                async with op_lock:
                    pass
                try:
                    await asyncio.wait_for(server.wait_closed(), timeout=5.0)
                except Exception:
                    pass
    except SystemExit as exc:
        rc = int(exc.code) if isinstance(exc.code, int) else 2
        _emit_safe({
            "ok": False,
            "exit_code": rc,
            "error_type": "ConfigurationError",
            "stderr": f"Profile resolution failed (exit={rc})",
            "request_sent": False,
        })
        return rc
    except Exception as exc:
        if args.mock_ipc:
            _emit_safe({
                "ok": False,
                "exit_code": 1,
                "error_type": type(exc).__name__,
                "stderr": _format_exception_stderr(exc),
                "request_sent": False,
            })
            return 1
        rt = _load_gflow_runtime()
        rc = _exit_code_for_exception(exc, rt)
        _emit_safe({
            "ok": False,
            "exit_code": rc,
            "error_type": type(exc).__name__,
            "stderr": _format_exception_stderr(exc),
            "request_sent": _determine_request_sent(exc, rt),
        })
        return rc
    finally:
        if state_path is not None:
            _cleanup_daemon_state(state_path, os.getpid())
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Google Flow persistent video generation JSONL IPC worker")
    parser.add_argument("--profile", default="", help="Flow profile name (default: auto/settings)")
    parser.add_argument(
        "--browser-engine",
        choices=("auto", "playwright"),
        default="auto",
        help="Browser engine override",
    )
    parser.add_argument("--ledger-path", default=os.environ.get("FLOW_WORKSPACE_LEDGER_PATH", str(DEFAULT_LEDGER_PATH)))
    parser.add_argument("--out-dir", default=".", help="Default output directory")
    parser.add_argument("--launch-id", default="", help=argparse.SUPPRESS)
    parser.add_argument("--self-test", action="store_true", help="Static import & signature self-test only")
    parser.add_argument("--mock-ipc", action="store_true", help="Offline JSONL IPC mock mode")
    parser.add_argument("--serve-tcp", action="store_true", default=False, help="Run loopback TCP JSONL daemon")
    parser.add_argument("--host", default="127.0.0.1", help="TCP daemon bind host")
    parser.add_argument("--port", type=int, default=0, help="TCP daemon bind port (0 for ephemeral)")
    parser.add_argument("--state-file", default="", help="TCP daemon state JSON path")
    parser.add_argument("--auth-token", default="", help="TCP daemon shared auth token")
    parser.add_argument(
        "--idle-timeout-sec",
        type=float,
        default=DAEMON_IDLE_TIMEOUT,
        help="Idle auto-shutdown timeout in seconds (default: 1500)",
    )
    parser.add_argument(
        "--page-max-mints",
        type=int,
        default=DAEMON_PAGE_MAX_MINTS,
        help="Max mints per warm browser tab before proactive rotation (default: 24 for ui_automation)",
    )
    parser.add_argument(
        "--page-max-age-sec",
        type=float,
        default=DAEMON_PAGE_MAX_AGE,
        help=f"Max age in seconds per warm browser tab before proactive rotation (default: {DAEMON_PAGE_MAX_AGE})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if getattr(args, "browser_engine", "auto") == "playwright":
        os.environ["GFLOW_CLI_BROWSER_ENGINE"] = str(args.browser_engine)
    if args.self_test:
        return _run_self_test(args)
    if args.serve_tcp:
        return asyncio.run(_serve_tcp_daemon(args))
    if args.mock_ipc:
        return _run_mock_ipc(args)
    return asyncio.run(_run_session(args))


if __name__ == "__main__":
    raise SystemExit(main())
