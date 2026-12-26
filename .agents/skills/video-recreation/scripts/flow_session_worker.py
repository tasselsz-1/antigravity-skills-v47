#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google Flow 单波持久化浏览器会话 JSONL IPC Worker (flow_session_worker.py)

运行在 gflow-cli 所属 uv 工具虚拟环境中：
- 隔离 stdout：启动即保存真实 stdout 并重定向 sys.stdout -> sys.stderr，确保协议通道 100% 纯净
- 通过 stdin/stdout JSONL 驱动单条持久化 FlowApiClient 会话（ping / generate / shutdown）
- 支持 --self-test（纯静态导入与签名自检，不启 Chrome、不发网）与 --mock-ipc（离线协议测试）
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import math
import os
import random
import struct
import sys
import time
import zlib
from pathlib import Path
from typing import Any

from flow_traffic_guard import (
    AccountIsolationError, DAEMON_PAGE_MAX_AGE, DAEMON_PAGE_MAX_IDLE, DAEMON_PAGE_MAX_MINTS, DEFAULT_LEDGER_PATH,
    EXIT_HARD_BLOCK, FLOW_RUNTIME_ENV, TrafficGovernor, UploadEventTracker, apply_flow_runtime_env,
    dispose_rejected_page, enforce_worker_process_isolation,
    install_gflow_client_pacing, is_real_playwright_page, is_media_uuid, is_waf_failure, observe_sdk_upload_events,
    request_sent_by_exception, resolve_default_gflow_profile_offline, rotate_warm_page as _rotate_warm_page,
    supported_gflow_version, track_session_chrome, validate_chrome_profile, worker_error_fields,
)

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


def _emit(obj: dict[str, Any]) -> None:
    _REAL_STDOUT.write(json.dumps(obj, ensure_ascii=False) + "\n")
    _REAL_STDOUT.flush()


def _make_tiny_png_bytes() -> bytes:
    """不依赖第三方库生成最小合法 1x1 RGB PNG，供 --mock-ipc 离线测试。"""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x80\xa0\xc0")
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _numbered_local_path(path: Path, number: int) -> Path:
    return path.parent / f"{path.stem}_{number}{path.suffix}"


class _WarmPageLifecycle:
    """热页签生命周期跟踪器（带随机抖动阈值与 WAF 恢复期收紧）。"""

    def __init__(
        self,
        *,
        max_mints: int = DAEMON_PAGE_MAX_MINTS,
        max_age_sec: float = DAEMON_PAGE_MAX_AGE,
        max_idle_sec: float = DAEMON_PAGE_MAX_IDLE,
        recovery_max_mints: int = 12,
        recovery_max_age_sec: float = 2700.0,
    ) -> None:
        self.max_mints = max(1, int(max_mints))
        self.max_age_sec = max(1.0, float(max_age_sec))
        self.recovery_max_mints = max(1, int(recovery_max_mints))
        self.recovery_max_age_sec = max(1.0, float(recovery_max_age_sec))
        self.max_idle_sec = float(max_idle_sec)
        self.last_mint_monotonic = 0.0
        self.last_mint_wall = 0.0
        self.page_mints: int = 0
        self.page_rotations: int = 0
        self.page_created_ts: float = time.monotonic()
        self.target_mints: int = self.max_mints
        self.target_age_sec: float = self.max_age_sec
        self._recovery_target_mints: int = self.recovery_max_mints
        self._recovery_target_age_sec: float = self.recovery_max_age_sec
        self._sample_targets()

    def _sample_targets(self) -> None:
        mint_span = 4 if self.max_mints >= 12 else 2
        rec_span = 2 if self.recovery_max_mints >= 10 else 1
        self.target_mints = random.randint(max(1, self.max_mints - mint_span), self.max_mints)
        self.target_age_sec = random.uniform(self.max_age_sec * 0.83, self.max_age_sec)
        self._recovery_target_mints = random.randint(
            max(1, self.recovery_max_mints - rec_span), self.recovery_max_mints
        )
        self._recovery_target_age_sec = random.uniform(
            self.recovery_max_age_sec * 0.833, self.recovery_max_age_sec
        )

    def page_age_sec(self) -> float:
        return max(0.0, time.monotonic() - self.page_created_ts)

    def effective_limits(self, recent_waf_recovery: bool = False) -> tuple[int, float]:
        if recent_waf_recovery:
            return (
                min(self.target_mints, self._recovery_target_mints, self.recovery_max_mints),
                min(self.target_age_sec, self._recovery_target_age_sec, self.recovery_max_age_sec),
            )
        return self.target_mints, self.target_age_sec

    def page_idle_sec(self) -> float:
        if self.page_mints == 0 or self.last_mint_monotonic <= 0:
            return 0.0
        return max(0.0, time.monotonic() - self.last_mint_monotonic, time.time() - self.last_mint_wall)

    def rotation_reason(self, recent_waf_recovery: bool = False) -> str | None:
        idle = self.page_idle_sec()
        if self.max_idle_sec > 0 and idle >= self.max_idle_sec:
            return f"idle_rearm_required({round(idle, 1)}s/{round(self.max_idle_sec, 1)}s)"
        eff_mints, eff_age = self.effective_limits(recent_waf_recovery=recent_waf_recovery)
        if self.page_mints >= eff_mints:
            return f"max_mints_reached({self.page_mints}/{eff_mints})"
        age = self.page_age_sec()
        if age >= eff_age:
            return f"max_age_reached({round(age, 1)}s/{round(eff_age, 1)}s)"
        return None

    def reset(self, *, rotated: bool = True) -> None:
        self.page_mints = 0
        self.last_mint_monotonic = self.last_mint_wall = 0.0
        self.page_created_ts = time.monotonic()
        self._sample_targets()
        if rotated:
            self.page_rotations += 1

    def record_mint(self) -> None:
        self.page_mints += 1
        self.last_mint_monotonic = time.monotonic()
        self.last_mint_wall = time.time()

    def status_fields(self) -> dict[str, Any]:
        return {
            "page_mints": self.page_mints,
            "page_age_sec": round(self.page_age_sec(), 1),
            "page_idle_sec": round(self.page_idle_sec(), 1),
            "page_max_idle_sec": self.max_idle_sec,
            "page_rotations": self.page_rotations,
        }


def _check_idle_lifecycle() -> float:
    lifecycle = _WarmPageLifecycle()
    lifecycle.record_mint()
    lifecycle.last_mint_wall -= lifecycle.max_idle_sec
    if not (lifecycle.rotation_reason() or "").startswith("idle_rearm_required("):
        raise RuntimeError("idle timeout self-test failed")
    return lifecycle.max_idle_sec


def _is_image_http_403(payload: dict[str, Any]) -> bool:
    return not payload.get("ok") and payload.get("http_status") == 403


def _is_waf_403_payload(payload: dict[str, Any]) -> bool:
    return _is_image_http_403(payload) or not payload.get("ok") and is_waf_failure(
        int(payload.get("exit_code") or 1), stderr=str(payload.get("stderr") or ""), ipc=payload,
    )


def _run_mock_ipc(args: argparse.Namespace) -> int:
    """纯离线 JSONL IPC 自测模式：不导入 gflow_cli、不启动 Chrome。"""
    lifecycle = _WarmPageLifecycle(
        max_mints=getattr(args, "page_max_mints", DAEMON_PAGE_MAX_MINTS),
        max_age_sec=getattr(args, "page_max_age_sec", DAEMON_PAGE_MAX_AGE),
    )
    if getattr(args, "launch_id", ""):
        TrafficGovernor(Path(args.ledger_path)).record_chrome_launch(args.launch_id, "warm_init")
    session_profile = args.profile or resolve_default_gflow_profile_offline("") or "mock"
    _emit({
        "ok": True,
        "event": "ready",
        "profile": session_profile,
        "browser_engine": args.browser_engine,
        "gflow_version": "mock",
    })
    out_root = Path(args.out_dir)
    jobs_run = 0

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
            _emit({"ok": True, "event": "pong", "page_open": True, **lifecycle.status_fields()})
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
        if op not in {"generate", "generate_image", "upscale_image"}:
            _emit({
                "ok": False,
                "exit_code": 2,
                "error_type": "ValueError",
                "stderr": f"Unknown op: {op!r}",
                "request_sent": False,
            })
            continue

        req_profile = str(cmd.get("profile") or "").strip()
        if req_profile and not (session_profile == "mock" and req_profile == "default") and req_profile != session_profile:
            _emit({
                "ok": False,
                "exit_code": 11,
                "job_id": str(cmd.get("job_id") or ""),
                "profile": session_profile,
                "error_type": "ConfigurationError",
                "stderr": f"Worker profile mismatch: session={session_profile!r}, job={req_profile!r}",
                "request_sent": False,
                **lifecycle.status_fields(),
            })
            continue
        previous_rotations = lifecycle.page_rotations
        rot_reason = lifecycle.rotation_reason(recent_waf_recovery=_in_recovery(cmd))
        if rot_reason:
            lifecycle.reset(rotated=True)
        payload, session_dead = _handle_mock_image_op(op, cmd, out_root)
        payload.setdefault("profile", session_profile)
        if _is_waf_403_payload(payload):
            payload.update(page_disposed_on_403=True, session_dead=True)
        elif payload.get("request_sent") is not False:
            lifecycle.record_mint()
        jobs_run += 1
        _emit({**payload, **lifecycle.status_fields(), "jobs_run": jobs_run,
               "is_first_job_in_session": jobs_run == 1, "browser_engine": args.browser_engine,
               "page_rotated": lifecycle.page_rotations > previous_rotations})
        if session_dead or payload.get("session_dead"):
            break
    return 0


def _in_recovery(cmd: dict[str, Any]) -> bool:
    return bool(cmd.get("recent_waf_recovery") or cmd.get("in_waf_recovery"))


def _operation_timeout(cmd: dict[str, Any]) -> float:
    timeout = float(cmd.get("timeout_s") or 420)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout_s must be a positive finite number")
    return timeout


def _handle_mock_image_op(op: str, cmd: dict[str, Any], out_root: Path) -> tuple[dict[str, Any], bool]:
    t0 = time.monotonic()
    job_id = str(cmd.get("job_id") or "")
    mock_err = cmd.get("mock_error")
    behavior = str(cmd.get("mock_behavior") or cmd.get("mock_outcome") or "").strip().lower()
    if behavior == "waf" and not isinstance(mock_err, dict):
        mock_err = {
            "exit_code": 10, "error_type": "WafRejectionError",
            "stderr": "WAF rejection (HTTP 403): mock WAF rejection", "request_sent": True,
        }
    if isinstance(mock_err, dict):
        dead = bool(mock_err.get("session_dead"))
        err_payload: dict[str, Any] = {
            "ok": False, "exit_code": int(mock_err.get("exit_code", 1)), "job_id": job_id,
            "error_type": str(mock_err.get("error_type", "RuntimeError")),
            "stderr": str(mock_err.get("stderr", "mock error")),
            "request_sent": bool(mock_err.get("request_sent", True)),
            "session_dead": dead, "elapsed_sec": round(time.monotonic() - t0, 3),
        }
        for k in ("upload_tokens", "uploaded_refs_count", "uploads_sent", "upload_uncertain"):
            if k in mock_err:
                err_payload[k] = mock_err[k]
        return err_payload, dead

    try:
        _operation_timeout(cmd)
        project_id = str(cmd.get("project_id") or "").strip()
        if op == "upscale_image":
            out_path, media_id, scale = _image_upscale_input(cmd, out_root)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(_make_tiny_png_bytes())
            return {"ok": True, "exit_code": 0, "job_id": job_id, "project_id": project_id,
                    "media_id": media_id, "scale": scale, "out_path": str(out_path),
                    "request_sent": True, "upload_tokens": 0}, False
        if op == "create_character":
            name, portrait, body = _character_input(cmd)
            return {"ok": True, "exit_code": 0, "job_id": job_id, "name": name,
                    "project_id": project_id or "proj_mock_worker_001",
                    "entity_id": f"mock_entity_{name}", "request_sent": True,
                    "upload_tokens": 1 + int(body is not None)}, False

        count = int(cmd.get("count") or 1)
        if not str(cmd.get("prompt") or "").strip() or not 1 <= count <= 4:
            raise ValueError("generate requires a prompt and count 1..4")
        output_file_str = str(cmd.get("output_file") or "").strip()
        cmd_out_dir = Path(str(cmd.get("out_dir") or out_root))
        saved: list[str] = []
        media_ids: list[str] = []
        png_bytes = _make_tiny_png_bytes()
        for idx in range(1, count + 1):
            media_id = f"mock_media_{job_id or 'img'}_{idx}"
            if output_file_str:
                base_out = Path(output_file_str)
                target = base_out if count == 1 else _numbered_local_path(base_out, idx)
            else:
                target = cmd_out_dir / f"{job_id or media_id}_{idx}.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(png_bytes)
            saved.append(str(target))
            media_ids.append(media_id)

        refs = [str(r) for r in (cmd.get("refs") or []) if str(r).strip()]
        local_ref_count = sum(1 for r in refs if Path(r).is_file())
        extra_mock_mids = [str(x).strip() for x in (cmd.get("mock_input_media_ids") or []) if str(x).strip()]
        input_media_ids = list(dict.fromkeys([*(r for r in refs if is_media_uuid(r)), *extra_mock_mids]))
        return {
            "ok": True, "exit_code": 0, "job_id": job_id,
            "project_id": project_id or "proj_mock_worker_001", "images": saved, "media_ids": media_ids,
            "input_media_ids": input_media_ids,
            "uploaded_refs_count": local_ref_count, "upload_tokens": local_ref_count,
            "uploads_sent": local_ref_count > 0, "upload_uncertain": False,
            "request_sent": True, "elapsed_sec": round(time.monotonic() - t0, 3),
        }, False
    except (TypeError, ValueError, OSError) as exc:
        return {"ok": False, "exit_code": 2, "job_id": job_id, "request_sent": False,
                "error_type": type(exc).__name__, "stderr": str(exc)}, False


def _load_gflow_runtime() -> dict[str, Any]:
    """延迟加载 gflow_cli v0.110.0+ 运行时符号，供 --self-test 与真实会话共用。"""
    import click
    import gflow_cli
    import structlog
    from gflow_cli._cli_helpers import _make_provider_dir, _resolve_profile
    from gflow_cli.api._flow_session import RelaunchFailed
    from gflow_cli.api.submit_policy import BrowserVisibility
    from gflow_cli.api.client import MAX_IMAGE_BYTES, FlowApiClient
    from gflow_cli.api.dto import GeneratedImage, ProjectInfo
    from gflow_cli.api import image as image_api
    from gflow_cli.api.image import Aspect, GenerateImageRequest, ImageRef, Model, recorded_in_project
    from gflow_cli.cli_image import _classify_ref, _enrich_uuid_refs, _record_generated_images_safe
    from gflow_cli.api.image_upscale import TargetResolution
    from gflow_cli.cli_image import resolve_upscale_project_id
    from gflow_cli.services.character_create import character_create_from_files
    from gflow_cli.config import UiMode, get_settings, reset_settings
    from gflow_cli.data.models import OperationKind
    from gflow_cli.data.recorder import (
        OperationRecorder,
        record_failed_operation_safe,
        record_undownloaded_images_safe,
    )
    from gflow_cli.errors import (
        AuthMissingError,
        BrowserEngineUnavailableError,
        BrowserSessionClosedError,
        ConfigurationError,
        ContentPolicyError,
        CreditCapExceededError,
        DataStoreError,
        FlowAccessUnavailableError,
        FlowHostMigratedError,
        GFlowError,
        InsufficientCreditsError,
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
        MediaUploadRejectedError,
        MediaDownloadError,
        WafRejectionError,
        RpcResponseUnavailableError,
        exit_code_for,
        legacy_exit_code_for,
    )
    from gflow_cli.paths import image_output_path, numbered_path
    from gflow_cli.refresh_resolver import wire_refresh_resolver
    from gflow_cli.services.mentions import resolve_and_apply
    from gflow_cli.services.reference_uploads import generate_reusing_uploads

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
        "logger": structlog.get_logger("flow_session_worker"),
        "ConfigurationError": ConfigurationError,
        "_make_provider_dir": _make_provider_dir,
        "_resolve_profile": _resolve_profile,
        "FlowApiClient": FlowApiClient,
        "TargetResolution": TargetResolution,
        "resolve_upscale_project_id": resolve_upscale_project_id,
        "character_create_from_files": character_create_from_files,
        "MAX_IMAGE_BYTES": MAX_IMAGE_BYTES,
        "GeneratedImage": GeneratedImage,
        "ProjectInfo": ProjectInfo,
        "Aspect": Aspect,
        "ThinkingLevel": getattr(image_api, "ThinkingLevel", str),
        "GenerateImageRequest": GenerateImageRequest,
        "ImageRef": ImageRef,
        "Model": Model,
        "recorded_in_project": recorded_in_project,
        "_classify_ref": _classify_ref,
        "_enrich_uuid_refs": _enrich_uuid_refs,
        "_record_generated_images_safe": _record_generated_images_safe,
        "UiMode": UiMode,
        "get_settings": get_settings,
        "reset_settings": reset_settings,
        "OperationKind": OperationKind,
        "OperationRecorder": OperationRecorder,
        "record_failed_operation_safe": record_failed_operation_safe,
        "record_undownloaded_images_safe": record_undownloaded_images_safe,
        "BrowserSessionClosedError": BrowserSessionClosedError,
        "DataStoreError": DataStoreError,
        "GFlowError": GFlowError,
        "WafRejectionError": WafRejectionError,
        "exit_code_for": exit_code_for,
        "image_output_path": image_output_path,
        "numbered_path": numbered_path,
        "wire_refresh_resolver": wire_refresh_resolver,
        "resolve_and_apply": resolve_and_apply,
        "generate_reusing_uploads": generate_reusing_uploads,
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


def _count_pending_uploads(
    ref_paths: tuple[Path, ...],
    recorder: Any,
    profile_name: str,
    project_id: str,
    rt: dict[str, Any],
) -> int:
    """统计本地 ref_paths 中尚未在当前 project_id 命中复用索引、需要新上传的数量。"""
    if not ref_paths:
        return 0
    max_bytes = int(rt["MAX_IMAGE_BYTES"])
    recorded_in_project = rt["recorded_in_project"]
    data_store_err = rt["DataStoreError"]
    repo = recorder.repository
    pending = 0
    for p in ref_paths:
        try:
            resolved = p.resolve()
            if resolved.stat().st_size > max_bytes:
                pending += 1
                continue
            sha256 = hashlib.sha256(resolved.read_bytes()).hexdigest()
            seed = repo.resolve_seed_image_by_file(profile_name, resolved, sha256)
            if seed is None or not recorded_in_project(seed.flow_project_id, project_id):
                pending += 1
                continue
            asset = repo.get_asset_by_flow_media_id(profile_name, seed.flow_media_id)
            display_name = asset.metadata_json.get("display_name") if asset is not None else None
            if not isinstance(display_name, str) or not display_name:
                pending += 1
        except (data_store_err, OSError):
            pending += 1
    return pending


def _shared_sdk_signatures(rt: dict[str, Any]) -> dict[str, list[str]]:
    client = rt["FlowApiClient"]
    signatures = {}
    calls = [
        (client._launch_persistent_context, ("kwargs",), (None,)),
        (client.generate_video, ("req", "project_id", "out_dir", "poll_timeout_s", "download", "on_started", "name_resolver", "on_checkpoint"), (None,)),
        (client.upsample_video, ("media_id", "project_id", "scale", "out_path"), (None,)),
        (client.generate_image, ("project_id", "req", "name_resolver", "on_checkpoint"), (None,)),
        (client.generate_images_batch, ("project_id", "req", "count", "name_resolver", "on_checkpoint"), (None,)),
        (client.upsample_image, ("media_id", "project_id", "target_resolution", "out_path"), (None,)),
        (client.create_character_from_files, ("name", "portrait", "body", "voice", "personality"), (None, "project")),
        (rt["character_create_from_files"], ("profile_name", "profile_dir", "project_id", "name", "portrait", "body"), (None, None)),
        (rt["resolve_upscale_project_id"], ("media_id", "explicit", "profile_name"), ()),
    ]
    for fn, keywords, positional in calls:
        signature = inspect.signature(fn)
        signature.bind(*positional, **dict.fromkeys(keywords))
        signatures[fn.__qualname__] = list(signature.parameters)
    resolution = rt["TargetResolution"]
    if resolution.from_cli("2k") is not resolution.RES_2K or resolution.from_cli("4k") is not resolution.RES_4K:
        raise RuntimeError("TargetResolution contract mismatch")
    return signatures


def _run_self_test(args: argparse.Namespace) -> int:
    """纯静态校验 gflow_cli 内部导入、关键签名与本地配置读取，绝不启动 Chrome 或发网。"""
    rt = _load_gflow_runtime()
    settings = _load_settings_with_engine(rt, args.browser_engine)
    explicit_profile = args.profile or getattr(settings, "profile", None) or None

    targets: list[tuple[str, Any, tuple[str, ...]]] = [
        ("FlowApiClient.__init__", rt["FlowApiClient"].__init__, ("profile_dir", "visibility", "transport", "settings", "out_dir", "measured_ui_surface")),
        ("FlowApiClient.create_project", rt["FlowApiClient"].create_project, ("title",)),
        ("FlowApiClient.generate_image", rt["FlowApiClient"].generate_image, ("project_id", "req", "name_resolver")),
        (
            "FlowApiClient.generate_images_batch",
            rt["FlowApiClient"].generate_images_batch,
            ("project_id", "req", "count", "name_resolver"),
        ),
        ("FlowApiClient.download_image", rt["FlowApiClient"].download_image, ("image", "out_path")),
        ("OperationRecorder.open", rt["OperationRecorder"].open, ("settings",)),
        (
            "OperationRecorder.verify_media_attribution",
            rt["OperationRecorder"].verify_media_attribution,
            ("profile_name", "images"),
        ),
        ("resolve_and_apply", rt["resolve_and_apply"], ("client", "req", "path", "project_id", "tool_specs", "quiet")),
        (
            "generate_reusing_uploads",
            rt["generate_reusing_uploads"],
            ("client", "request", "recorder", "profile_name", "profile_dir", "project", "generate"),
        ),
        ("wire_refresh_resolver", rt["wire_refresh_resolver"], ("client", "profile_name", "project_id")),
        ("_classify_ref", rt["_classify_ref"], ("ref",)),
        ("_enrich_uuid_refs", rt["_enrich_uuid_refs"], ("refs", "profile_name", "project_id")),
        ("_record_generated_images_safe", rt["_record_generated_images_safe"], ("recorder", "profile_name", "project", "images", "saved_paths")),
        ("numbered_path", rt["numbered_path"], ("path", "number")),
        ("_resolve_profile", rt["_resolve_profile"], ("profile",)),
        ("_make_provider_dir", rt["_make_provider_dir"], ("profile_name",)),
        ("exit_code_for", rt["exit_code_for"], ("exc",)),
    ]

    inspect.signature(rt["FlowApiClient"]).bind(
        profile_dir=Path("."), visibility=rt["BrowserVisibility"].HEADED,
        transport="ui_automation", settings=settings, out_dir=Path("."),
    )
    inspect.signature(rt["OperationRecorder"].open).bind(settings=settings)
    sig_checks = _shared_sdk_signatures(rt)
    for label, fn, required_params in targets:
        params = list(inspect.signature(fn).parameters.keys())
        missing = [p for p in required_params if p not in params]
        if missing:
            raise RuntimeError(f"Signature mismatch on {label}: missing {missing} (got {params})")
        sig_checks[label] = params

    required_fields = {"prompt", "aspect", "model", "refs", "ref_paths", "reference_entities", "reference_entity_names", "count", "ui_mode"}
    if not required_fields <= set(rt["GenerateImageRequest"].__dataclass_fields__):
        raise RuntimeError("GenerateImageRequest contract mismatch")
    inspect.signature(rt["OperationRecorder"].verify_media_attribution).bind(None, profile_name="self-test", images=[])
    _emit({
        "ok": True,
        "mode": "self-test",
        "page_max_idle_sec": _check_idle_lifecycle(),
        "gflow_version": getattr(rt["gflow_cli"], "__version__", "unknown"),
        "browser_engine": str(settings.browser_engine),
        "explicit_profile": explicit_profile,
        "signature_checks": sig_checks,
        "chrome_launched": False,
        "network_requests": 0,
    })
    return 0


def _thinking_options(rt: dict[str, Any], level: Any) -> tuple[dict[str, Any], str]:
    if level not in ("low", "medium", "high"):
        return {}, ""
    try:
        params = inspect.signature(rt["GenerateImageRequest"]).parameters
    except (TypeError, ValueError):
        params = {}
    if "thinking_level" not in params:
        return {}, "GenerateImageRequest 缺少 thinking_level，已忽略该参数"
    return {"thinking_level": rt.get("ThinkingLevel", str)(level)}, ""


async def _handle_generate(
    cmd: dict[str, Any],
    *,
    client: Any,
    recorder: Any,
    profile_name: str,
    profile_dir: Path,
    default_out_dir: Path,
    rt: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    t0 = time.monotonic()
    job_id = str(cmd.get("job_id") or "")
    mode = str(cmd.get("mode") or "t2i").strip().lower()
    if mode not in ("t2i", "i2i"):
        mode = "t2i"

    project: Any = None
    req: Any = None
    undownloaded: list[str] = []
    observed_ids: list[str] = []
    observed_saved_paths: list[Path] = []
    phase = "preflight"
    attempted = False
    in_place_attempts = 0
    in_place_succeeded = 0
    in_place_uncertain = 0
    composer_pending_uploads = 0
    composer_fallback_candidates = 0
    composer_entered = False
    composer_confirmed = 0
    composer_deduped = 0
    composer_fallback_triggered = 0
    composer_existing_selected = 0
    composer_incomplete = 0
    prior_confirmed = 0
    prior_uncertain = 0

    def _summarize_composer_uploads(final_local_count: int) -> tuple[int, int]:
        if not composer_entered:
            return prior_confirmed, prior_uncertain
        confirmed_from_fb = min(composer_confirmed, composer_fallback_triggered)
        confirmed_from_local = max(0, composer_confirmed - confirmed_from_fb)
        unverified_local = max(0, int(final_local_count) - confirmed_from_local - composer_deduped)
        inflight_fb = max(0, composer_fallback_triggered - confirmed_from_fb)
        unresolved_fb = max(
            0,
            composer_fallback_candidates
            - min(composer_fallback_candidates, composer_existing_selected + composer_fallback_triggered),
        )
        attempt_uncertain = max(unverified_local + inflight_fb, composer_incomplete) + unresolved_fb
        return (
            prior_confirmed + composer_confirmed,
            prior_uncertain + attempt_uncertain,
        )

    class _UploadTrackingClientProxy:
        """单次请求级轻量代理：实测 client.upload_reference_in_place 的真实发包/成功/异常次数，杜绝仅靠估算记账。"""

        def __init__(self, inner: Any) -> None:
            self._inner = inner

        async def upload_reference_in_place(self, project_id_arg: str, path_arg: Path) -> Any:
            nonlocal in_place_attempts, in_place_succeeded, in_place_uncertain
            in_place_attempts += 1
            try:
                ref_res = await self._inner.upload_reference_in_place(project_id_arg, path_arg)
            except (ValueError, FileNotFoundError):
                # SDK 在本地校验阶段拒绝（不消耗远端上传），退回 composer 路径
                in_place_attempts = max(0, in_place_attempts - 1)
                raise
            except BaseException:
                in_place_uncertain += 1
                raise
            if ref_res is not None:
                in_place_succeeded += 1
            return ref_res

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    def on_checkpoint(checkpoint: Any) -> None:
        nonlocal attempted
        attempted |= checkpoint.phase == "submit_attempted"
        observed_ids.extend(checkpoint.media_ids)

    try:
        req_profile = str(cmd.get("profile") or "").strip()
        sess_profile = str(profile_name or "").strip() or "default"
        if req_profile and req_profile != sess_profile:
            cfg_err_cls = rt.get("ConfigurationError", ValueError)
            raise cfg_err_cls(f"Worker profile mismatch: session={profile_name!r}, job={req_profile!r}")

        prompt = str(cmd.get("prompt") or "")
        if not prompt.strip():
            raise ValueError("generate command requires non-empty 'prompt'")

        count = int(cmd.get("count") or 1)
        if not 1 <= count <= 4:
            raise ValueError(f"count must be 1..4, got {count}")

        model_enum = rt["Model"].from_cli(str(cmd.get("model") or "nano3"))
        aspect_enum = rt["Aspect"].from_cli(str(cmd.get("aspect") or "16:9"))
        ui_mode_raw = str(cmd.get("ui_mode") or "").strip().lower()
        ui_mode_val = rt["UiMode"](ui_mode_raw) if ui_mode_raw else None

        raw_refs = [str(r) for r in (cmd.get("refs") or []) if str(r).strip()]
        classified_refs = [rt["_classify_ref"](r) for r in raw_refs]
        uuid_refs_raw = [r for r in classified_refs if isinstance(r, rt["ImageRef"])]
        local_ref_paths = tuple(r for r in classified_refs if isinstance(r, Path))

        reference_entities = tuple(str(x).strip() for x in (cmd.get("reference_entities") or []) if str(x).strip())
        raw_entity_names = [str(x or "").strip() for x in (cmd.get("reference_entity_names") or [])]
        while raw_entity_names and not raw_entity_names[-1]:
            raw_entity_names.pop()
        reference_entity_names = tuple(raw_entity_names)

        output_file_str = str(cmd.get("output_file") or "").strip()
        output_file_path = Path(output_file_str) if output_file_str else None
        cmd_out_dir_str = str(cmd.get("out_dir") or "").strip()
        effective_out_dir = Path(cmd_out_dir_str) if cmd_out_dir_str else default_out_dir

        project_id_raw = str(cmd.get("project_id") or "").strip() or None
        project_name_raw = str(cmd.get("project_name") or "").strip() or None
        if project_id_raw is not None:
            project = rt["ProjectInfo"](project_id=project_id_raw, title=project_name_raw or "")
            project_created = False
        else:
            project = await client.create_project(title=project_name_raw or "flow-image-batch")
            project_created = True

        uuid_refs = rt["_enrich_uuid_refs"](uuid_refs_raw, profile_name, project_id=project.project_id)
        options, diagnostic = _thinking_options(rt, cmd.get("thinking_level"))
        if diagnostic:
            print(diagnostic, file=sys.stderr)
        req = rt["GenerateImageRequest"](
            **options,
            prompt=prompt,
            aspect=aspect_enum,
            model=model_enum,
            refs=tuple(uuid_refs),
            ref_paths=local_ref_paths,
            reference_entities=reference_entities,
            reference_entity_names=reference_entity_names,
            count=count,
            ui_mode=ui_mode_val,
        )
        req = await rt["resolve_and_apply"](
            client,
            req,
            path="image",
            project_id=project.project_id,
            tool_specs=(),
            quiet=True,
        )

        op_kind = "i2i" if (req.refs or req.ref_paths or mode == "i2i") else "t2i"

        async def _do_gen(gen_req: Any) -> tuple[list[Any], list[Path]]:
            nonlocal phase, composer_pending_uploads, composer_fallback_candidates, composer_entered
            nonlocal composer_confirmed, composer_deduped, composer_fallback_triggered
            nonlocal composer_existing_selected, composer_incomplete, prior_confirmed, prior_uncertain
            if composer_entered:
                prev_conf_fb = min(composer_confirmed, composer_fallback_triggered)
                prev_inflight_fb = max(0, composer_fallback_triggered - prev_conf_fb)
                prior_confirmed += composer_confirmed
                prior_uncertain += max(prev_inflight_fb, composer_incomplete)
            composer_pending_uploads = len(getattr(gen_req, "ref_paths", ()) or ())
            composer_fallback_candidates = sum(
                1 for r in (getattr(gen_req, "refs", ()) or ())
                if str(getattr(r, "local_path", "") or "").strip()
            )
            composer_confirmed = 0
            composer_deduped = 0
            composer_fallback_triggered = 0
            composer_existing_selected = 0
            composer_incomplete = 0
            composer_entered = True
            phase = "submit"
            use_resolver = bool(gen_req.refs or gen_req.ref_paths)
            resolver_kw: dict[str, Any] = {"on_checkpoint": on_checkpoint}
            if use_resolver:
                resolver_kw["name_resolver"] = rt["wire_refresh_resolver"](
                    client, profile_name=profile_name, project_id=project.project_id
                )
            with observe_sdk_upload_events(rt.get("structlog")) as step_tracker:
                try:
                    if count == 1:
                        imgs = [await client.generate_image(project_id=project.project_id, req=gen_req, **resolver_kw)]
                    else:
                        imgs = await client.generate_images_batch(
                            project_id=project.project_id,
                            req=gen_req,
                            count=count,
                            **resolver_kw,
                        )
                finally:
                    composer_confirmed += int(step_tracker.confirmed_uploads)
                    composer_deduped += int(step_tracker.deduped_local_refs)
                    composer_fallback_triggered += int(step_tracker.fallback_upload_triggers)
                    composer_existing_selected += int(step_tracker.existing_image_ref_selections)
                    composer_incomplete += int(step_tracker.incomplete_uploads)
            observed_ids.extend(img.media_name for img in imgs)
            recorder.verify_media_attribution(profile_name=profile_name, images=imgs)

            saved_paths: list[Path] = []
            try:
                for idx, img in enumerate(imgs, start=1):
                    if output_file_path is not None:
                        target = output_file_path if len(imgs) == 1 else rt["numbered_path"](output_file_path, idx)
                    else:
                        target = effective_out_dir / f"{img.media_name}_{idx}.png"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    saved = await client.download_image(img, target)
                    saved_path = Path(saved)
                    saved_paths.append(saved_path)
                    observed_saved_paths.append(saved_path)
            except BaseException:
                undownloaded.extend(
                    rt["record_undownloaded_images_safe"](
                        recorder,
                        logger=rt["logger"],
                        profile_name=profile_name,
                        profile_dir=profile_dir,
                        project=project,
                        project_created=project_created,
                        request=gen_req,
                        images=imgs,
                        saved_paths=saved_paths,
                        input_media_ids=[r.name for r in gen_req.refs],
                        operation_kind=op_kind,
                    )
                )
                raise
            return imgs, saved_paths

        if req.ref_paths:
            phase = "upload"
            tracked_client = _UploadTrackingClientProxy(client)
            (images, saved_paths), final_req = await rt["generate_reusing_uploads"](
                tracked_client,
                req,
                recorder=recorder,
                profile_name=profile_name,
                profile_dir=profile_dir,
                project=project,
                generate=_do_gen,
            )
        else:
            images, saved_paths = await _do_gen(req)
            final_req = req

        rt["_record_generated_images_safe"](
            recorder,
            profile_name=profile_name,
            profile_dir=profile_dir,
            project=project,
            project_created=project_created,
            request=final_req,
            images=images,
            saved_paths=saved_paths,
            input_media_ids=[r.name for r in final_req.refs],
            operation_kind=op_kind,
        )

        composer_final_count = len(getattr(final_req, "ref_paths", ()) or ())
        comp_conf_total, comp_unc_total = _summarize_composer_uploads(composer_final_count)
        actual_upload_tokens = in_place_succeeded + in_place_uncertain + comp_conf_total + comp_unc_total
        actual_uploads_sent = (in_place_succeeded + comp_conf_total) > 0
        actual_upload_uncertain = (in_place_uncertain > 0) or (comp_unc_total > 0)
        final_input_media_ids = [
            str(r.name) for r in (getattr(final_req, "refs", ()) or ()) if getattr(r, "name", None)
        ]

        return (
            {
                "ok": True,
                "exit_code": 0,
                "job_id": job_id,
                "profile": profile_name,
                "project_id": project.project_id,
                "images": [str(p) for p in saved_paths],
                "diagnostics": [diagnostic] if diagnostic else [],
                "media_ids": [img.media_name for img in images],
                "input_media_ids": final_input_media_ids,
                "uploaded_refs_count": actual_upload_tokens,
                "upload_tokens": actual_upload_tokens,
                "uploads_sent": actual_uploads_sent,
                "upload_uncertain": actual_upload_uncertain,
                "in_place_uploads_succeeded": in_place_succeeded,
                "composer_uploads_observed": comp_conf_total,
                "composer_fallback_candidates": composer_fallback_candidates,
                "composer_fallback_triggered": composer_fallback_triggered,
                "composer_ref_paths_count": composer_final_count,
                "request_sent": True,
                "elapsed_sec": round(time.monotonic() - t0, 3),
            },
            False,
        )
    except Exception as exc:
        rc = _exit_code_for_exception(exc, rt)
        request_sent = _determine_request_sent(exc, rt, phase=phase, remote_started=bool(observed_ids), attempted=attempted)
        comp_conf_fail, comp_unc_fail = _summarize_composer_uploads(composer_pending_uploads)
        confirmed_uploads = in_place_succeeded + comp_conf_fail
        uncertain_uploads = in_place_uncertain + comp_unc_fail
        fail_uploads_sent = confirmed_uploads > 0
        fail_upload_uncertain = uncertain_uploads > 0
        fail_upload_tokens = confirmed_uploads + uncertain_uploads
        op_kind_enum = (
            rt["OperationKind"].I2I
            if (mode == "i2i" or (req is not None and (req.refs or req.ref_paths)))
            else rt["OperationKind"].T2I
        )
        rt["record_failed_operation_safe"](
            recorder,
            logger=rt["logger"],
            profile_name=profile_name,
            profile_dir=profile_dir,
            command=f"image {op_kind_enum.value}",
            mode=op_kind_enum,
            exc=exc,
            request=req,
            flow_project_id=project.project_id if project is not None else None,
            flow_media_ids=undownloaded,
        )
        session_dead = isinstance(exc, (rt["BrowserSessionClosedError"], rt["RelaunchFailed"]))
        payload: dict[str, Any] = {
            "ok": False,
            "exit_code": rc,
            "job_id": job_id,
            "profile": profile_name,
            **worker_error_fields(exc, rt),
            "stderr": str(exc),
            "media_ids": list(dict.fromkeys(observed_ids)),
            "media_id": observed_ids[0] if observed_ids else getattr(exc, "media_id", None),
            "images": [str(p) for p in observed_saved_paths],
            "undownloaded_media_ids": list(dict.fromkeys(undownloaded)),
            "project_id": project.project_id if project is not None else None,
            "uploaded_refs_count": fail_upload_tokens,
            "upload_tokens": fail_upload_tokens,
            "uploads_sent": fail_uploads_sent,
            "upload_uncertain": fail_upload_uncertain,
            "request_sent": request_sent,
            "elapsed_sec": round(time.monotonic() - t0, 3),
        }
        if session_dead:
            payload["session_dead"] = True
        return payload, session_dead


def _image_upscale_input(cmd: dict[str, Any], out_dir: Path) -> tuple[Path, str, str]:
    media_id = str(cmd.get("media_id") or "").strip()
    scale = str(cmd.get("scale") or "").strip().lower()
    if not media_id or Path(media_id).name != media_id or scale not in {"2k", "4k"}:
        raise ValueError("upscale_image requires media_id and scale 2k or 4k")
    root = Path(cmd.get("out_dir") or out_dir)
    return Path(cmd.get("out_path") or cmd.get("output_file") or root / f"{media_id}_{scale}.png"), media_id, scale


def _character_input(cmd: dict[str, Any]) -> tuple[str, Path, Path | None]:
    from flow_project_index import is_valid_neutral_character_name

    name = str(cmd.get("name") or "")
    valid, reason = is_valid_neutral_character_name(name)
    if not valid:
        raise ValueError(reason)
    portrait = Path(cmd.get("portrait") or "")
    body = Path(cmd["body"]) if cmd.get("body") else None
    if not portrait.is_file() or body is not None and not body.is_file():
        raise FileNotFoundError("create_character requires existing portrait/body files")
    return name, portrait, body


async def _handle_image_op(
    op: str, cmd: dict[str, Any], *, client: Any, recorder: Any, profile_name: str,
    profile_dir: Path, default_out_dir: Path, rt: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    result = {
        "job_id": str(cmd.get("job_id") or ""),
        "profile": profile_name,
        "project_id": str(cmd.get("project_id") or "").strip(),
    }
    phase = "preflight"
    try:
        req_profile = str(cmd.get("profile") or "").strip()
        sess_profile = str(profile_name or "").strip() or "default"
        if req_profile and req_profile != sess_profile:
            cfg_err_cls = rt.get("ConfigurationError", ValueError)
            raise cfg_err_cls(f"Worker profile mismatch: session={profile_name!r}, job={req_profile!r}")
        timeout = _operation_timeout(cmd)
        async with asyncio.timeout(timeout):
            if op in {"generate", "generate_image"}:
                return await _handle_generate(
                    cmd, client=client, recorder=recorder, profile_name=profile_name,
                    profile_dir=profile_dir, default_out_dir=default_out_dir, rt=rt,
                )
            if op == "upscale_image":
                out_path, media_id, scale = _image_upscale_input(cmd, default_out_dir)
                project_id = rt["resolve_upscale_project_id"](
                    media_id=media_id, explicit=result["project_id"] or None, profile_name=profile_name
                )
                resolution = rt["TargetResolution"].from_cli(scale)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                phase = "upscale"
                target = await client.upsample_image(
                    media_id=media_id, project_id=project_id, target_resolution=resolution, out_path=out_path
                )
                result.update(project_id=project_id, media_id=media_id, scale=scale, out_path=str(target))
            else:
                name, portrait, body = _character_input(cmd)
                if not result["project_id"]:
                    phase = "project"
                    project = await client.create_project(title=str(cmd.get("project_name") or "flow-characters"))
                    result["project_id"] = project.project_id
                phase = "character"
                created = await rt["character_create_from_files"](
                    client, recorder, profile_name=profile_name, profile_dir=profile_dir,
                    project_id=result["project_id"], name=name, portrait=portrait, body=body,
                )
                result.update(entity_id=created.entity_id, name=created.name,
                              upload_tokens=1 + int(body is not None))
        return {**result, "ok": True, "exit_code": 0, "request_sent": True}, False
    except Exception as exc:
        timed_out = isinstance(exc, TimeoutError)
        if timed_out and op in {"generate", "generate_image"}:
            phase = "submit"
        dead = timed_out or isinstance(exc, (rt["BrowserSessionClosedError"], rt["RelaunchFailed"]))
        http_status = getattr(exc, "status", None)
        sent = _determine_request_sent(exc, rt, phase=phase, remote_started=http_status == 403)
        return {
            **result, **worker_error_fields(exc, rt), "ok": False,
            "exit_code": 124 if timed_out else _exit_code_for_exception(exc, rt),
            "stderr": f"{op} timed out" if timed_out else str(exc),
            "session_dead": dead, "request_sent": sent, "http_status": http_status,
        }, dead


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
                    reason="warm_session_init",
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
            jobs_run = 0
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
                if op in {"rotate_page", "generate", "generate_image", "upscale_image"} and (blocked := TrafficGovernor(Path(args.ledger_path)).network_block()) is not None:
                    rc, detail = blocked
                    _emit({"ok": False, "exit_code": rc, "stderr": detail, "request_sent": False})
                    break
                if op == "ping":
                    try:
                        page_open = bool(not client.page.is_closed())
                    except Exception:
                        page_open = False
                    _emit({"ok": True, "event": "pong", "page_open": page_open, **lifecycle.status_fields()})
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
                elif op in {"generate", "generate_image", "upscale_image"}:
                    previous_rotations = lifecycle.page_rotations
                    rot_reason = lifecycle.rotation_reason(
                        recent_waf_recovery=_in_recovery(cmd)
                    )
                    if rot_reason:
                        rot_res = await _rotate_warm_page(client, reason=rot_reason)
                        if not rot_res.get("rotated"):
                            raise RuntimeError("热页签未能安全轮换，停止会话")
                        lifecycle.reset(rotated=True)
                    payload, session_dead = await _handle_image_op(
                        op, cmd,
                        client=client,
                        recorder=recorder,
                        profile_name=profile_name,
                        profile_dir=profile_dir,
                        default_out_dir=out_dir,
                        rt=rt,
                    )
                    if _is_waf_403_payload(payload):
                        payload["page_disposed_on_403"] = await dispose_rejected_page(client)
                        payload["session_dead"] = session_dead = True
                    elif payload.get("request_sent", True) is not False:
                        lifecycle.record_mint()
                    jobs_run += 1
                    payload.update(lifecycle.status_fields(), jobs_run=jobs_run,
                                   is_first_job_in_session=jobs_run == 1, browser_engine=str(settings.browser_engine),
                                   page_rotated=lifecycle.page_rotations > previous_rotations)
                    _emit(payload)
                    if session_dead:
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
            "stderr": str(exc),
            "request_sent": False,
            **worker_error_fields(exc, rt),
        })
        return rc
    finally:
        recorder.close()
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Google Flow persistent browser session JSONL IPC worker")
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
        help="Max age in seconds per warm browser tab before proactive rotation (default: 3300.0)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.mock_ipc:
        return _run_mock_ipc(args)
    if args.self_test:
        return _run_self_test(args)
    return asyncio.run(_run_session(args))


if __name__ == "__main__":
    raise SystemExit(main())
