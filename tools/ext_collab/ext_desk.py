"""Loopback delivery console for the existing P1 CLI and handoff files."""
from __future__ import annotations

import argparse
import ctypes
import errno
import hmac
import json
import math
import mimetypes
import os
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Sequence
from urllib.parse import parse_qs, urlencode, urlsplit

from ext_collab import __version__
from ext_collab.agent_board import append_board_event, build_board_snapshot, handle_board_post, sanitize_text as board_sanitize_text
from ext_collab.multi_episode import EpisodeDeskRegistry
from ext_collab.p2_desk import P2Desk, P2Error, p2_image_roots
from ext_collab.adapters.aistudio_assist_adapter import DEFAULT_AISTUDIO_MODEL, sync_attachment_box
from ext_collab.adapters.base import AdapterErrorCode, AdapterRequest, AdapterResponse, AdapterStopError, extract_json_blocks, strict_json
from ext_collab.adapters.desktop_assist_adapter import DesktopAssistAdapter
from ext_collab.autopilot_state import episode_locks, file_lock, inspect_episode_lock, read_optional
from ext_collab.common import (
    GEMINI_APP_URL,
    EpisodePaths,
    read_json,
    resolve_episode_paths,
    sha256_text,
    utc_now_iso,
    validate_gemini_gem_url,
    write_json_atomic,
    write_text_atomic,
)
from ext_collab.runtime_core import (
    BRIDGE,
    CHROME_AUTOMATION_ARCHIVED,
    GEMINI_RELAY_DEPRECATED,
    GEN2_AUTOPILOT_ARCHIVED,
    PILOT,
    AutopilotStop,
    _check_workspace,
    _checkpoint,
    run_command,
)
from ext_collab.p1_pack import infer_task_video_fps_advice

HERE = Path(__file__).resolve().parent
DEFAULT_PORT = 18765
MAX_BODY = 4 * 1024 * 1024
MAX_PACKAGE_UPLOAD = 64 * 1024 * 1024
_UPLOAD_SLOT = threading.BoundedSemaphore(1)
HOMEPAGE = "https://aistudio.google.com/"
COOKIE_NAME = "ext_collab_desk"
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp"}
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")
EXTENSION_ORIGIN = re.compile(r"chrome-extension://[a-p]{32}\Z")
SCOPE_PATTERN = re.compile(r"(?:stage_a|ms_\d+)\Z")
W2_BUNDLE_KEYS = frozenset({"episode_director_bible.json", "style_and_cast.json", "stage_a_prompts.json"})
PIPELINE = (
    ("w2", "看片与定调"),
    ("w2_cuts", "切段物化"),
    ("w3", "镜头写词"),
    ("p1_validate", "全片校验"),
    ("p1_audit", "独立盲审"),
    ("p1_merge", "审校合流"),
    ("p1_stamp", "W4 与盖章"),
    ("p2_slot", "P2 交接"),
)


class DeskError(Exception):
    """An expected HTTP failure with a safe public message."""

    def __init__(self, status: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status, self.code, self.details = status, code, details


def load_desk_token(path: Path | None = None) -> str:
    """Read or atomically create the stable token for this machine."""
    override = os.environ.get("EXT_COLLAB_DESK_TOKEN_FILE")
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    target = path or (Path(override) if override else local / "ext_collab_desk" / "desk_token.txt")
    target = target.absolute()
    if target.resolve().is_relative_to(PILOT.resolve()):
        raise DeskError(403, "READ_ONLY_PILOT", "Token 文件不可写入保护样例")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with file_lock(target.with_name(target.name + ".lock")):
        if target.is_symlink():
            raise ValueError("交付台 Token 文件不可为符号链接")
        if target.is_file():
            token = target.read_text(encoding="utf-8").strip()
            if not TOKEN_PATTERN.fullmatch(token):
                raise ValueError("交付台 Token 文件格式不正确")
            return token
        token = secrets.token_urlsafe(24)
        write_text_atomic(target, token + "\n")
        if os.name != "nt":
            target.chmod(0o600)
        return token


def safe_path(raw: str, roots: tuple[Path, ...], *, file: bool | None = None) -> Path:
    """Resolve a local path under approved roots before exposing or opening it."""
    if not isinstance(raw, str) or not raw or len(raw) > 4096 or "\x00" in raw:
        raise DeskError(403, "PATH_FORBIDDEN", "路径不可访问")
    value = Path(raw)
    windows = PureWindowsPath(raw)
    if (".." in value.parts or ".." in windows.parts or windows.drive.startswith("\\\\")
            or (windows.drive and not windows.is_absolute())
            or any(":" in part for part in windows.parts[1:] if windows.drive)
            or (not windows.drive and any(":" in part for part in windows.parts))):
        raise DeskError(403, "PATH_FORBIDDEN", "路径不可访问")
    approved = tuple(directory.resolve() for directory in roots)
    candidates = (value,) if value.is_absolute() else tuple(directory / value for directory in approved)
    for candidate in candidates:
        if not any(candidate.is_relative_to(directory) for directory in approved):
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not any(resolved.is_relative_to(directory) for directory in approved):
            continue
        if (file is True and not resolved.is_file()) or (file is False and not resolved.is_dir()):
            continue
        return resolved
    raise DeskError(403, "PATH_FORBIDDEN", "路径不存在或不在交付台白名单内")


def _public_error(exc: DeskError) -> dict[str, Any]:
    return {"ok": False, "error": {"code": exc.code, "message": str(exc), "details": exc.details}}


def _reject_deprecated_qc_backend(value: Any) -> None:
    if value == "gemini_relay":
        raise DeskError(400, "DEPRECATED", GEMINI_RELAY_DEPRECATED)
    if value == "chrome_gemini":
        raise DeskError(400, "LEGACY_ARCHIVED", CHROME_AUTOMATION_ARCHIVED)


def _parse_any_json_blocks(raw_text: str) -> list[Any] | None:
    for expected in (1, 3):
        try:
            return extract_json_blocks(raw_text, expected)
        except AdapterStopError:
            continue
    return None


def _reply_fingerprints(raw_text: str, blocks: list[Any] | None = None) -> tuple[str, str | None]:
    normalized = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    text_hash = sha256_text(normalized)
    parsed = blocks if blocks is not None else _parse_any_json_blocks(normalized)
    json_hash = None
    if parsed is not None:
        try:
            json_hash = sha256_text(json.dumps(parsed, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
        except TypeError:
            json_hash = None
    return text_hash, json_hash


def _validate_gem_url_desk(raw: Any) -> str | None:
    try:
        return validate_gemini_gem_url(raw)
    except ValueError as exc:
        raise DeskError(400, "INVALID_GEM_URL", str(exc)) from exc


def _check_reply_stage_mismatch(task: dict[str, Any], blocks: list[Any]) -> None:
    if not blocks or not all(isinstance(item, dict) for item in blocks):
        return
    if any(item.get("mode") == "scene_continuity_review" for item in blocks):
        return
    payload = blocks[0] if len(blocks) == 1 else {}
    keys = set().union(*(item.keys() for item in blocks))
    has_w2 = bool(W2_BUNDLE_KEYS & keys)
    is_w2_bundle = has_w2 and "segments" not in keys
    is_w3_payload = ("segments" in keys and "micro_scene_id" in keys) and not has_w2
    is_bundle_audit_payload = (
        "scopes" in keys and isinstance(payload.get("scopes"), dict) and "segments" not in keys and not has_w2
    )
    is_single_audit_payload = ("units" in keys and "scope" in keys) and "segments" not in keys and not has_w2
    is_audit_payload = is_single_audit_payload or is_bundle_audit_payload

    if task.get("mode") == "visual_repair":
        if is_w2_bundle or is_w3_payload:
            raise DeskError(400, "WRONG_STAGE_REPLY", "这份 JSON 是常规写作回包，不是盲审定向返工的 units 补丁")
        if is_audit_payload:
            raise DeskError(400, "WRONG_STAGE_REPLY", "这份 JSON 是盲审报告本身，不是定向返工后的 units 补丁")
        return

    stage = task.get("stage")
    task_id = str(task.get("task_id") or "")
    if stage == "w3":
        if is_w2_bundle:
            raise DeskError(400, "WRONG_STAGE_REPLY", "这份 JSON 属于「看片与定调」(W2)，不是当前镜头写词块(W3)的回包")
        if is_audit_payload:
            raise DeskError(400, "WRONG_STAGE_REPLY", "这份 JSON 属于「独立盲审」，不是当前镜头写词块(W3)的回包")
        want_match = re.search(r"(?:^|\.)(ms_\d+)(?:\.|\Z)", task_id)
        got_scope = payload.get("micro_scene_id")
        if want_match and isinstance(got_scope, str) and got_scope.strip() and got_scope.strip() != want_match.group(1):
            raise DeskError(
                400,
                "WRONG_SCOPE_REPLY",
                f"回包里的场次是 {got_scope.strip()}，当前任务需要 {want_match.group(1)}，请核对是否复制错窗口",
            )
    elif stage == "w2":
        if is_w3_payload:
            raise DeskError(400, "WRONG_STAGE_REPLY", "这份 JSON 属于「镜头写词」(W3)，不是当前看片定调(W2)的回包")
        if is_audit_payload:
            raise DeskError(400, "WRONG_STAGE_REPLY", "这份 JSON 属于「独立盲审」，不是当前看片定调(W2)的回包")
    elif stage == "p1_audit":
        if is_w2_bundle or is_w3_payload:
            raise DeskError(400, "WRONG_STAGE_REPLY", "这份 JSON 属于写作阶段回包，不是当前独立盲审的回包")
        if task_id.startswith("p1_audit.bundle."):
            if not is_bundle_audit_payload:
                raise DeskError(400, "WRONG_STAGE_REPLY", "当前是整集合批盲审卡，回包须包含顶层 scopes 映射")
            expected_scopes = [str(s) for s in (task.get("bundle_scopes") or []) if isinstance(s, str)]
            if expected_scopes:
                got_scopes = set(payload["scopes"].keys())
                want_scopes = set(expected_scopes)
                if got_scopes != want_scopes:
                    missing = sorted(want_scopes - got_scopes)
                    extra = sorted(got_scopes - want_scopes)
                    raise DeskError(
                        400,
                        "WRONG_SCOPE_REPLY",
                        f"合批盲审范围不匹配（缺失：{missing}；多余：{extra}），请核对是否漏审或复制错窗口",
                    )
            return
        if is_bundle_audit_payload:
            raise DeskError(400, "WRONG_STAGE_REPLY", "当前是单范围盲审卡，不接受合批 scopes 结构回包")
        want_match = re.search(r"(?:^|\.)(stage_a|ms_\d+)(?:\.|\Z)", task_id)
        got_scope = payload.get("scope")
        if want_match and isinstance(got_scope, str) and got_scope.strip() and got_scope.strip() != want_match.group(1):
            raise DeskError(
                400,
                "WRONG_SCOPE_REPLY",
                f"盲审回包范围是 {got_scope.strip()}，当前任务需要 {want_match.group(1)}",
            )


@dataclass(frozen=True)
class DeskOptions:
    """Only public, non-secret workflow knobs are returned to the browser."""

    account: str = "main"
    writer_backend: str = "aistudio_assist"
    api_model: str | None = None
    api_edge_model: str | None = None
    api_video_fps: int | float | None = None
    api_video_processing: str = "static"
    api_media_resolution: str = "low"
    api_service_tier: str = "flex"
    aistudio_model: str = DEFAULT_AISTUDIO_MODEL
    qc_backend: str = "openai_api"
    qc_model: str | None = None
    audit_granularity: str = "segment_then_scene"
    gemini_model: str | None = None
    gemini_gem_url: str | None = None
    audit_bundle: bool = True
    auto_w4: bool = True
    w2_max_part_sec: float = 60
    w2_max_shots_per_part: int = 12
    max_segments_per_chunk: int = 3
    api_thinking_level: str = "auto"

    def with_public_overrides(self, data: dict[str, Any]) -> DeskOptions:
        """Validate idle option changes before passing them to the CLI."""
        allowed = {
            "account", "writer_backend", "api_model", "api_edge_model",
            "api_video_fps", "api_video_processing", "api_media_resolution", "api_thinking_level", "api_service_tier",
            "aistudio_model",
            "qc_backend", "qc_model", "audit_granularity", "gemini_gem_url", "audit_bundle", "auto_w4",
        }
        if not set(data) <= allowed:
            raise DeskError(400, "INVALID_OPTIONS", "只能调整账号槽、写词通道、官方视频模型/FPS/模式/分辨率、AI Studio 模型、审校来源、审图链接、合批或自动 W4 开关")
        cleaned = dict(data)
        if "api_thinking_level" in cleaned and cleaned["api_thinking_level"] not in ("auto", "low", "medium", "high", "xhigh"):
            raise DeskError(400, "INVALID_OPTIONS", "官方思考等级须为 auto、low、medium、high 或 xhigh")
        if "account" in cleaned and cleaned["account"] not in ("main", "alt"):
            raise DeskError(400, "INVALID_OPTIONS", "账号槽须为 main 或 alt")
        if "writer_backend" in cleaned and cleaned["writer_backend"] not in ("aistudio_assist", "gemini_api"):
            raise DeskError(400, "INVALID_OPTIONS", "视频拆分写词通道仅支持 aistudio_assist（AI Studio）或 gemini_api（官方 Gemini API）")
        if "api_model" in cleaned and cleaned["api_model"] is not None and (
                not isinstance(cleaned["api_model"], str)
                or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", cleaned["api_model"])):
            raise DeskError(400, "INVALID_OPTIONS", "官方视频模型名无效")
        if "api_edge_model" in cleaned and cleaned["api_edge_model"] is not None and (
                not isinstance(cleaned["api_edge_model"], str)
                or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", cleaned["api_edge_model"])):
            raise DeskError(400, "INVALID_OPTIONS", "官方刀刃场次模型名无效")
        if "api_video_fps" in cleaned and cleaned["api_video_fps"] is not None:
            raw_fps = cleaned["api_video_fps"]
            if isinstance(raw_fps, bool) or not isinstance(raw_fps, (int, float)):
                raise DeskError(400, "INVALID_OPTIONS", "官方视频采样 FPS 须为 1–4 或留空")
            fps_val = float(raw_fps)
            if not math.isfinite(fps_val) or not 1 <= fps_val <= 4:
                raise DeskError(400, "INVALID_OPTIONS", "官方视频采样 FPS 须为 1–4 或留空")
            cleaned["api_video_fps"] = int(fps_val) if fps_val.is_integer() else fps_val
        if "api_video_processing" in cleaned and cleaned["api_video_processing"] not in ("static", "w2_agentic", "agentic"):
            raise DeskError(400, "INVALID_OPTIONS", "官方视频理解模式须为 static、w2_agentic 或 agentic")
        if "api_media_resolution" in cleaned and cleaned["api_media_resolution"] not in ("low", "medium", "high", "ultra_high"):
            raise DeskError(400, "INVALID_OPTIONS", "官方媒体分辨率须为 low、medium、high 或 ultra_high")
        if "api_service_tier" in cleaned and cleaned["api_service_tier"] not in ("flex", "standard"):
            raise DeskError(400, "INVALID_OPTIONS", "官方 Gemini 服务档位须为 flex 或 standard")
        _reject_deprecated_qc_backend(cleaned.get("qc_backend"))
        if "qc_backend" in cleaned and cleaned["qc_backend"] not in ("openai_api", "desktop_assist"):
            raise DeskError(400, "INVALID_OPTIONS", "审校来源无效（仅支持 openai_api / desktop_assist）")
        if "aistudio_model" in cleaned and (
                not isinstance(cleaned["aistudio_model"], str)
                or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", cleaned["aistudio_model"])):
            raise DeskError(400, "INVALID_OPTIONS", "AI Studio 模型名无效")
        if "qc_model" in cleaned and cleaned["qc_model"] is not None and (
                not isinstance(cleaned["qc_model"], str)
                or not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", cleaned["qc_model"])):
            raise DeskError(400, "INVALID_OPTIONS", "审图模型名无效")
        if "audit_granularity" in cleaned and cleaned["audit_granularity"] not in (
                "segment_then_scene", "scene", "bundle"):
            raise DeskError(400, "INVALID_OPTIONS", "审图粒度无效")
        if "gemini_gem_url" in cleaned:
            cleaned["gemini_gem_url"] = _validate_gem_url_desk(cleaned["gemini_gem_url"])
        if "audit_bundle" in cleaned and type(cleaned["audit_bundle"]) is not bool:
            raise DeskError(400, "INVALID_OPTIONS", "合批开关须为布尔值")
        if "auto_w4" in cleaned and type(cleaned["auto_w4"]) is not bool:
            raise DeskError(400, "INVALID_OPTIONS", "自动 W4 开关须为布尔值")
        return replace(self, **cleaned)


class DeskDesktopAssist(DesktopAssistAdapter):
    """Expose the existing desktop audit inbox as a nonblocking Desk task."""

    def __init__(self, *, gem_url: str | None = None, **kwargs):
        super().__init__(**kwargs)
        self.gem_url = validate_gemini_gem_url(gem_url)

    def run(self, req: AdapterRequest, session=None) -> AdapterResponse:
        """Yield an empty inbox to Desk, then let the existing adapter read the reply."""
        target = req.expected_output
        if target is None or not req.attachments:
            return super().run(req, session)
        if target.is_file() and target.stat().st_size:
            return super().run(req, session)
        directory, items = sync_attachment_box(target.parent, req.attachments)
        prompt = write_text_atomic(target.parent / "01_PROMPT_COPY.md", req.prompt_text)
        if not target.exists():
            write_text_atomic(target, "")
        meta = req.metadata if isinstance(req.metadata, dict) else {}
        bundle_scopes = [str(s) for s in meta.get("bundle_scopes", []) if isinstance(s, str)]
        prompt_mode = str(meta.get("prompt_mode") or ("gem" if self.gem_url else "inline"))
        raise AdapterStopError(AdapterErrorCode.AWAITING_HUMAN_REPLY, "桌面审校任务已准备", details={
            "task_id": req.task_id, "stage": req.stage, "model": req.model_hint,
            "backend": self.backend_id, "task_dir": str(target.parent), "reply_file": str(target),
            "must_open_new_chat": not bool(meta.get("same_window_scene_audit")),
            "same_window_scene_audit": bool(meta.get("same_window_scene_audit")), "prompt_file": str(prompt),
            "new_chat_url": self.gem_url or GEMINI_APP_URL,
            "prompt_mode": prompt_mode,
            "bundle_scopes": bundle_scopes,
            "attachments_dir": str(directory), "attachment_items": items,
            "expected_json_blocks": req.expected_json_blocks,
        })


class Desk:
    """Serialize local requests and delegate all workflow actions to the existing CLI."""

    def __init__(self, paths: EpisodePaths, token: str, options: DeskOptions | None = None, *,
                 cli_flags: tuple[str, ...] = (), runner: Callable = run_command):
        self.paths, self.token = paths, token
        self.options, self.cli_flags = options or DeskOptions(), cli_flags
        self.runner = runner
        self.port = DEFAULT_PORT
        self.lock = threading.RLock()
        self.job: dict[str, Any] | None = None
        self.worker: threading.Thread | None = None
        self.logs: deque[str] = deque(maxlen=80)
        self.last_result: dict[str, Any] = {}
        self.observed_stage = ""
        self._fps_cache: dict[str, dict[str, Any]] = {}
        try:
            _check_workspace(paths)
        except AutopilotStop:
            self.read_only = True
        else:
            self.read_only = False
        self.p2 = P2Desk(self, safe_path_fn=safe_path, asset_url_fn=self._asset_url)

    @property
    def url(self) -> str:
        """Canonical loopback URL for the selected port."""
        return f"http://127.0.0.1:{self.port}"

    def _confirm_writable(self) -> None:
        try:
            _check_workspace(self.paths)
        except AutopilotStop as exc:
            raise DeskError(403, "READ_ONLY_PILOT", str(exc)) from exc

    def _require_idle(self) -> None:
        self._confirm_writable()
        if self.job:
            raise DeskError(409, "BUSY", "后台正在推进，请等当前步骤结束")

    def _clean(self, value: Any) -> Any:
        if isinstance(value, str):
            value = value.replace(self.token, "[已隐藏]")
            for key in ("OPENAI_API_KEY", "GEMINI_RELAY_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "EXT_COLLAB_DESK_TOKEN"):
                secret = os.environ.get(key)
                if secret:
                    value = value.replace(secret, "[已隐藏]")
            return re.sub(r"(?i)((?:token|api[-_ ]?key|authorization|password)\s*[:=]\s*|bearer\s+)[^\s&,;]+",
                          r"\1[已隐藏]", value)
        if isinstance(value, dict):
            return {key: self._clean(val) for key, val in value.items()
                    if key not in {"api_key", "token", "authorization", "raw_reply", "proxy_server"}}
        if isinstance(value, list):
            return [self._clean(val) for val in value]
        return value

    def _record(self, text: str) -> None:
        self.logs.append(f"{utc_now_iso()}  {self._clean(text)}")

    def _checkpoint_data(self) -> dict[str, Any]:
        return _checkpoint(self.paths).data

    def _run_cli(self, action: str, scope: str | None, options: DeskOptions) -> dict[str, Any]:
        args = [sys.executable, "-X", "utf8", BRIDGE, action, "--project-dir", self.paths.project_dir,
                "--episode", self.paths.episode, "--out-dir", self.paths.handoff_dir, "--json"]
        if action != "build-w4":
            args.append("--no-open")
        if action == "build-w4":
            if scope == "force":
                args.append("--force")
        elif action == "autopilot-repair":
            old = self._checkpoint_data().get("repairs", {}).get(scope, {})
            args += ["--scope", scope, "--account", old.get("account", options.account)]
            model = old.get("model", options.aistudio_model)
            if model:
                args += ["--aistudio-model", model]
        else:
            if options.writer_backend == "gemini_api":
                args += ["--writer-backend", "gemini_api", "--desk-step"]
            else:
                args += ["--writer-backend", "aistudio_assist", "--assist-mode", "step", "--desk-step"]
            for name, value in asdict(options).items():
                if name == "writer_backend":
                    continue
                if name in ("api_model", "api_edge_model", "api_video_fps", "api_video_processing", "api_media_resolution", "api_thinking_level", "api_service_tier") and options.writer_backend != "gemini_api":
                    continue
                if name == "audit_bundle":
                    if value is False:
                        args.append("--no-audit-bundle")
                    continue
                if name == "auto_w4":
                    args.append("--auto-w4" if value else "--no-auto-w4")
                    continue
                if value is not None:
                    args += ["--" + name.replace("_", "-"), str(value)]
            args += list(self.cli_flags)
        proc = self.runner(args)
        try:
            result = strict_json(proc.stdout)
            if not isinstance(result, dict):
                raise ValueError("CLI 响应不是对象")
        except (TypeError, ValueError):
            return {"code": "DESK_CLI_RESPONSE_INVALID", "reason": f"后台命令退出 {proc.returncode}，未返回结构化结果"}
        if proc.returncode == 2 and result.get("status") == str(AdapterErrorCode.AWAITING_HUMAN_REPLY):
            return {"awaiting": True, "task_id": (result.get("handoff") or {}).get("task_id")}
        if proc.returncode == 0 and result.get("passed") is True:
            return {"passed": True, "status": result.get("status")}
        return {key: result[key] for key in ("code", "status", "reason", "stage", "details") if key in result}

    def _background(self, action: str, scope: str | None, options: DeskOptions) -> None:
        try:
            result = self._run_cli(action, scope, options)
            if action == "build-w4" and result.get("status") == "P1_W4_BUILT":
                with self.lock:
                    self._record("本地 W4 全套清单与三表已生成，请使用主链 batch_ops.py 完成盖章与对齐终检")
        except Exception as exc:
            result = {"code": "DESK_WORKER_FAILED", "reason": f"后台命令异常：{type(exc).__name__}"}
        finally:
            with self.lock:
                self.last_result = self._clean(result)
                status = result.get("code") or result.get("status") or ("AWAITING_HUMAN_REPLY" if result.get("awaiting") else "STOP")
                status = status if isinstance(status, str) and re.fullmatch(r"[A-Za-z0-9_]+", status) else "STOP"
                self._record(f"后台结束 · {status}")
                self.job = None

    def _schedule(self, action: str, scope: str | None = None) -> dict[str, bool]:
        stage = "p1_stamp" if action == "build-w4" else (f"repair.{scope}" if scope else "")
        self.job = {"action": action, "started_at": utc_now_iso(), "clock": time.monotonic(), "stage": stage}
        self.observed_stage = ""
        self.last_result = {}
        msg = "开始本地生成 W4 清单与三表" if action == "build-w4" else ("开始盲审返工" if scope else "开始推进流水线")
        self._record(msg)
        self.worker = threading.Thread(target=self._background, args=(action, scope, self.options),
                                       name="ext-collab-desk-worker", daemon=True)
        try:
            self.worker.start()
        except RuntimeError:
            self.job = None
            raise
        return {"accepted": True, "busy": True}

    def advance(self, overrides: dict[str, Any] | None = None) -> dict[str, bool]:
        """Legacy Gen-2 P1 autopilot advance is archived; fail closed with guidance."""
        with self.lock:
            self._require_idle()
            if overrides:
                self.options.with_public_overrides(overrides)
            raise DeskError(410, "LEGACY_ARCHIVED", GEN2_AUTOPILOT_ARCHIVED)

    def update_options(self, overrides: dict[str, Any]) -> dict[str, Any]:
        """Validate, apply, and persist non-secret Desk options while idle."""
        with self.lock:
            if not isinstance(overrides, dict):
                raise DeskError(400, "INVALID_OPTIONS", "选项须为 JSON 对象")
            _reject_deprecated_qc_backend(overrides.get("qc_backend"))
            self._require_idle()
            new_options = self.options.with_public_overrides(overrides)
            current = self._checkpoint_data()
            if current.get("human_handoff"):
                locked = ("account", "writer_backend", "aistudio_model", "api_model", "qc_backend")
                if any(getattr(new_options, key) != getattr(self.options, key) for key in locked):
                    raise DeskError(409, "TASK_PENDING", "当前任务已绑定账号和来源，请先处理此卡")
            self.options = new_options
            _save_desk_prefs(self.options)
            self._record(
                f"已更新交付台设置 · writer={self.options.writer_backend} · qc={self.options.qc_backend} "
                f"· bundle={self.options.audit_bundle} · auto_w4={self.options.auto_w4}"
            )
            return {"ok": True, "options": asdict(self.options)}

    def build_w4(self, force: bool = False) -> dict[str, bool]:
        """Build deterministic local P1-W4 deliverables and chain into formal stamp."""
        with self.lock:
            self._require_idle()
            steps = self._checkpoint_data().get("steps", {})
            if steps.get("p1_merge", {}).get("status") != "COMPLETE":
                raise DeskError(409, "P1_MERGE_REQUIRED", "请先完成独立盲审合流再生成 W4 产物")
            if steps.get("p1_stamp", {}).get("status") == "COMPLETE":
                raise DeskError(409, "P1_ALREADY_STAMPED", "P1 已正式盖章，无需重建 W4 清单")
            return self._schedule("build-w4", "force" if force else None)

    def start_repair(self, scope: str) -> dict[str, bool]:
        """Legacy Gen-2 P1 autopilot-repair is archived; fail closed with guidance."""
        with self.lock:
            self._require_idle()
            if not isinstance(scope, str) or not SCOPE_PATTERN.fullmatch(scope):
                raise DeskError(400, "INVALID_SCOPE", "返工范围须为 stage_a 或 ms_XX")
            raise DeskError(410, "LEGACY_ARCHIVED", GEN2_AUTOPILOT_ARCHIVED)

    def _asset_url(self, path: Path) -> str | None:
        try:
            asset = self.image_path(str(path))
        except DeskError:
            return None
        return "/api/asset?" + urlencode({"path": str(asset)})

    def image_path(self, path: str) -> Path:
        """Return an approved, local image for the read-only preview route."""
        target = safe_path(path, p2_image_roots(self.paths), file=True)
        if target.suffix.lower() not in IMAGE_TYPES:
            raise DeskError(403, "ASSET_TYPE_FORBIDDEN", "只支持 PNG、JPEG 和 WebP 图片")
        return target

    def _task(self, current: dict[str, Any], *, previews: bool = True) -> dict[str, Any] | None:
        scope = None
        errors = []
        handoff = current.get("human_handoff")
        for key, record in current.get("repairs", {}).items():
            if record.get("status") == "AWAITING_REPLY" and record.get("pending_task"):
                handoff, scope = record["pending_task"], key
                errors = record.get("validation_errors", [])
                break
        if not isinstance(handoff, dict):
            return None
        try:
            return self._task_from_handoff(current, handoff, scope, errors, previews=previews)
        except (DeskError, KeyError, OSError, TypeError, ValueError):
            return None

    def _task_from_handoff(self, current, handoff, scope, errors, *, previews):
        roots = (self.paths.handoff_dir,)
        task_dir = safe_path(handoff["task_dir"], roots, file=False)
        reply = safe_path(handoff["reply_file"], roots, file=True)
        desktop = handoff.get("backend") == "desktop_assist"
        reply_allowed = (
            bool(re.fullmatch(r"audit_(?:stage_a|ms_\d+|bundle)\.json", reply.name))
            if desktop
            else reply.name == "03_PASTE_REPLY.json"
        )
        if reply.parent != task_dir or not reply_allowed:
            return None
        correction = bool(handoff.get("is_repair"))
        prompt_path = safe_path(handoff["repair_file" if correction else "prompt_file"], roots, file=True)
        if prompt_path.parent != task_dir:
            return None
        text = prompt_path.read_text(encoding="utf-8-sig")
        if correction:
            _, separator, text = text.partition("\n---\n")
            if not separator:
                return None
            text = text.strip()
            errors = current.get("steps", {}).get(handoff["task_id"], {}).get("errors", [])
        if not text.strip():
            return None
        mode = "visual_repair" if scope else "in_window_repair" if correction else "normal"
        _, heading, intro = text.partition("## 当前部分介绍")
        intro = intro.strip().split("\n---", 1)[0].split("\n## ", 1)[0] if heading else ""
        box = handoff.get("attachments_dir")
        if box:
            safe_box = safe_path(box, roots, file=False)
            if safe_box.parent != task_dir or safe_box.name != "attachments":
                return None
        items = []
        for att in handoff.get("attachment_items", []):
            item = dict(att)
            destination = safe_path(item["boxed_path"], roots, file=True)
            if not box or destination.parent != safe_box:
                return None
            if previews:
                item["preview_url"] = self._asset_url(destination)
            items.append(item)
        if desktop:
            raw_url = self.options.gemini_gem_url or handoff.get("new_chat_url") or GEMINI_APP_URL
            try:
                url = validate_gemini_gem_url(raw_url) or GEMINI_APP_URL
            except ValueError:
                url = GEMINI_APP_URL
        else:
            url = handoff.get("new_chat_url")
            if url:
                route = urlsplit(url)
                if route.scheme != "https" or route.netloc != "aistudio.google.com":
                    url = None
        raw_contract = handoff.get("expected_json_blocks", 1)
        expected = raw_contract if type(raw_contract) is int else list(raw_contract)
        bundle_scopes = [str(s) for s in (handoff.get("bundle_scopes") or []) if isinstance(s, str)]
        prompt_mode = str(handoff.get("prompt_mode") or ("gem" if (desktop and self.options.gemini_gem_url) else "inline"))
        revision = sha256_text(json.dumps([handoff["task_id"], mode, scope, str(reply), text], ensure_ascii=False))
        video_fps_advice = None
        if not desktop and any(item.get("kind") == "video" for item in items):
            stored_advice = handoff.get("video_fps_advice")
            if isinstance(stored_advice, dict) and isinstance(stored_advice.get("label"), str) and isinstance(stored_advice.get("fps"), int):
                video_fps_advice = stored_advice
            else:
                cached = self._fps_cache.get(revision)
                if cached is None:
                    cached = infer_task_video_fps_advice(
                        self.paths,
                        task_id=str(handoff["task_id"]),
                        stage=str(handoff["stage"]),
                        prompt_text=text,
                        attachments=items,
                    )
                    if len(self._fps_cache) >= 32:
                        self._fps_cache.clear()
                    self._fps_cache[revision] = cached
                video_fps_advice = cached
        return {
            "mode": mode, "task_id": handoff["task_id"], "stage": handoff["stage"], "scope": scope,
            "model": handoff.get("model"), "account": handoff.get("account") or self.options.account,
            "backend": "desktop_assist" if desktop else "aistudio_assist",
            "must_open_new_chat": bool(handoff.get("must_open_new_chat")),
            "same_window_scene_audit": bool(handoff.get("same_window_scene_audit")),
            "homepage_url": GEMINI_APP_URL if desktop else HOMEPAGE, "new_chat_url": url,
            "prompt_mode": prompt_mode if desktop else None,
            "bundle_scopes": bundle_scopes,
            "video_fps_advice": video_fps_advice,
            "prompt_text": text, "copy_prompt_text": text, "prompt_chars": len(text), "intro_preview": intro[:800],
            "attachments_dir": box, "attachments": items, "task_dir": str(task_dir), "reply_file": str(reply),
            "reply_present": bool(reply.stat().st_size),
            "validation_errors": self._clean(errors), "expected_json_blocks": expected, "task_revision": revision,
        }

    def submit_reply(self, body: dict[str, Any]) -> dict[str, bool]:
        """Preflight clipboard content before writing the current inbox atomically."""
        with self.lock:
            try:
                self._require_idle()
                try:
                    with episode_locks(self.paths.work_dir, self.paths.handoff_dir):
                        self._confirm_writable()
                        task = self._task(self._checkpoint_data(), previews=False)
                        if not task or any(body.get(key) != task[key] for key in ("task_id", "mode", "scope")) or (
                                "task_revision" in body and body["task_revision"] != task["task_revision"]):
                            raise DeskError(409, "STALE_TASK", "任务卡已变化，请刷新后重新提交")
                        raw = body.get("reply_text")
                        if not isinstance(raw, str) or not raw.lstrip("\ufeff").strip():
                            raise DeskError(400, "EMPTY_REPLY", "剪贴板或输入框为空")
                        reply = raw.lstrip("\ufeff").strip()
                        prompt = task["copy_prompt_text"].strip()
                        if reply == prompt or (not reply.startswith(("{", chr(96) * 3))
                                                and "## 当前部分介绍" in reply[:1500]
                                                and (reply.startswith("#") or reply[:120] in prompt)):
                            raise DeskError(400, "PASTED_OWN_PROMPT", "粘贴的是词稿，请复制模型返回的 JSON")
                        expected = task["expected_json_blocks"]
                        try:
                            blocks = extract_json_blocks(reply, tuple(expected) if isinstance(expected, list) else expected)
                        except AdapterStopError as exc:
                            detail = self._clean(exc.message)
                            if "Invalid control character" in str(exc.message):
                                detail = f"{detail}（字符串内含未转义换行/控制字符，或直接拖选网页正文导致格式破坏；请点代码块右上角复制，或点回复右上角 ⋮ → 复制 Markdown）"
                            raise DeskError(400, "CLIPBOARD_NOT_JSON", "回包须为完整合法的 JSON", detail) from exc
                        target = safe_path(task["reply_file"], (self.paths.handoff_dir,), file=True)
                        self._reject_duplicate_reply(task, target, reply, blocks)
                        _check_reply_stage_mismatch(task, blocks)
                        if task["mode"] != "visual_repair" and target.stat().st_size and target.read_text(encoding="utf-8-sig").strip():
                            raise DeskError(409, "REPLY_ALREADY_PRESENT", "已有回包，请点推进以继续核验")
                        write_text_atomic(target, reply + "\n")
                except AdapterStopError as exc:
                    if exc.code == AdapterErrorCode.RESOURCE_BUSY:
                        raise DeskError(409, "BUSY", "单集正由另一个窗口推进") from exc
                    raise
                return self._schedule("autopilot-repair", task["scope"]) if task["scope"] else self._schedule("autopilot")
            except DeskError as exc:
                self._record(f"提交被拦截 · {exc.code} · {exc}")
                raise

    def _reject_duplicate_reply(self, task: dict[str, Any], target: Path, reply: str, blocks: list[Any]) -> None:
        cur_text_hash, cur_json_hash = _reply_fingerprints(reply, blocks)

        def matches(candidate: Path) -> bool:
            try:
                if not candidate.is_file() or candidate.is_symlink():
                    return False
                size = candidate.stat().st_size
                if size <= 0 or size > MAX_BODY:
                    return False
                content = candidate.read_text(encoding="utf-8-sig")
            except OSError:
                return False
            if not content.strip():
                return False
            prev_text_hash, prev_json_hash = _reply_fingerprints(content)
            return prev_text_hash == cur_text_hash or (cur_json_hash is not None and prev_json_hash == cur_json_hash)

        if task.get("mode") == "in_window_repair":
            for rejected in sorted(target.parent.glob("04_REJECTED_ATTEMPT_*.txt")):
                if matches(rejected):
                    raise DeskError(
                        400,
                        "DUPLICATE_REJECTED_REPLY",
                        "剪贴板里还是刚才未通过校验的那份旧回包，请复制模型返修后的新回复再提交",
                    )

        target_resolved = target.resolve()
        target_parent = target.parent.resolve()
        history: list[tuple[str, Path]] = []
        tasks_root = self.paths.handoff_dir / "aistudio_tasks"
        if tasks_root.is_dir():
            for child in sorted(tasks_root.iterdir()):
                if child.is_dir() and child.resolve() != target_parent:
                    history.append((child.name, child / "03_PASTE_REPLY.json"))
        repairs_root = self.paths.handoff_dir / "autopilot" / "repairs"
        if repairs_root.is_dir():
            for candidate in sorted(repairs_root.glob("*/part_*/03_PASTE_REPLY.json")):
                if candidate.parent.resolve() != target_parent:
                    history.append((f"{candidate.parent.parent.name}/{candidate.parent.name}", candidate))
        audit_root = self.paths.handoff_dir / "p1_audit"
        if audit_root.is_dir():
            for candidate in sorted(audit_root.glob("*/audit_*.json")):
                if candidate.resolve() != target_resolved:
                    history.append((f"{candidate.parent.name}/{candidate.name}", candidate))
        desktop_root = self.paths.handoff_dir / "autopilot" / "desktop"
        if desktop_root.is_dir():
            for candidate in sorted(desktop_root.glob("*/audit_*.json")):
                if candidate.resolve() != target_resolved:
                    history.append((f"desktop/{candidate.parent.name}/{candidate.name}", candidate))

        for label, candidate in history:
            if matches(candidate):
                raise DeskError(
                    400,
                    "STALE_CLIPBOARD_DUPLICATE",
                    "剪贴板里还是上一块已提交过的旧回包，请先复制本块的新回复再提交",
                    f"与已完成块 {label} 的回包完全一致",
                )

    def copy_attachments(self) -> dict[str, Any]:
        """Copy all whitelisted files in the active task's attachment box to CF_HDROP."""
        self._confirm_writable()
        task = self._task(self._checkpoint_data(), previews=False)
        if not task or not task.get("attachments_dir") or not task.get("attachments"):
            raise DeskError(400, "NO_ATTACHMENTS", "当前任务卡没有可复制的附件")
        safe_box = safe_path(task["attachments_dir"], (self.paths.handoff_dir,), file=False)
        resolved = [safe_path(item["boxed_path"], (safe_box,), file=True) for item in task["attachments"]]
        count = win_clipboard_write_files(resolved)
        self._record(f"已复制 {count} 个附件文件到本机剪贴板")
        return {"ok": True, "count": count, "names": [path.name for path in resolved]}


    def open_path(self, kind: str) -> dict[str, bool]:
        """Open the current attachment box or task directory with Explorer."""
        self._confirm_writable()
        task = self._task(self._checkpoint_data(), previews=False)
        if kind == "work_dir":
            raw = str(self.paths.work_dir)
        elif kind in ("attachments", "task_dir") and task:
            raw = task["attachments_dir" if kind == "attachments" else "task_dir"]
        else:
            raise DeskError(400, "INVALID_OPEN_TARGET", "请选择当前附件箱或任务目录")
        target = safe_path(raw, (self.paths.handoff_dir,), file=False)
        if os.name != "nt":
            raise DeskError(501, "WINDOWS_REQUIRED", "打开资源管理器需要 Windows")
        selection = None
        if kind == "attachments":
            children = list(target.iterdir())
            if len(children) == 1 and children[0].is_file():
                selection = safe_path(str(children[0]), (target,), file=True)
        argument = "/select," + str(selection) if selection else str(target)
        subprocess.Popen(["explorer.exe", argument], shell=False)
        return {"ok": True}

    def _rejections(self, steps: dict, repairs: dict) -> list[dict]:
        rejected = []
        for key, entry in steps.items():
            scope = key.removeprefix("p1_audit.")
            if entry.get("status") != "VISUAL_REJECTED" or not SCOPE_PATTERN.fullmatch(scope):
                continue
            try:
                shard = safe_path(entry["shard"], (self.paths.handoff_dir,), file=True)
                doc = read_optional(shard)
                pack = self.paths.handoff_dir / "p1_audit" / scope / "audit_input.json"
                input_doc = read_optional(pack) or {}
            except (DeskError, OSError, KeyError, ValueError):
                continue
            if not isinstance(doc, dict):
                continue
            failed = []
            for uid, unit in doc.get("units", {}).items():
                if not isinstance(unit, dict) or unit.get("status") != "FAIL":
                    continue
                previews = []
                for board in input_doc.get("boards", []):
                    if not isinstance(board, dict) or not isinstance(board.get("filename"), str):
                        continue
                    if scope != "stage_a" and not any(str(label).split(" | ", 1)[0] == uid for label in board.get("labels", [])):
                        continue
                    url = self._asset_url(pack.parent / board["filename"])
                    if url:
                        previews.append(url)
                failed.append({"unit_id": uid, "fix_instructions": self._clean(unit.get("fix_instructions") or unit.get("notes", "")),
                               "ref_image_urls": previews[:3]})
            if failed:
                rejected.append({"scope": scope, "repair_used": repairs.get(scope, {}).get("status") == "APPLIED",
                                 "failed_units": failed})
        return rejected

    def _w4(self, needed: bool) -> dict[str, Any]:
        candidates = [folder / "待生图帧清单.json" for folder in (self.paths.work_dir, self.paths.delivery_dir)]
        manifest = next((path for path in candidates if path.is_file()), candidates[0])
        info = manifest.stat() if manifest.is_file() else None
        return {"needed": needed, "manifest_path": str(manifest), "manifest_exists": info is not None,
                "manifest_size": info.st_size if info else 0,
                "manifest_mtime": datetime.fromtimestamp(info.st_mtime).astimezone().isoformat() if info else None,
                "handoff_text": "独立盲审已通过。可一键本地生成 W4 清单与三表并自动盖章（0 额度），或检测已有清单直接盖章。"}

    def _p2_delivery(self, w4: dict[str, Any]) -> dict[str, Any]:
        episode = self.paths.episode
        master_prompt = self.paths.project_dir / "中间文件" / "提示词维护" / "视频提示词" / episode / "当前主稿.md"
        candidates = [self.paths.work_dir / "episode_director_bible.json", self.paths.work_dir / "style_and_cast.json",
                      self.paths.work_dir / "stage_a_prompts.json", self.paths.analysis_dir / "cuts.csv",
                      self.paths.work_dir / "cuts.csv", self.paths.work_dir / "prompt_visual_audit.json",
                      Path(w4["manifest_path"]), master_prompt, *sorted(self.paths.work_dir.glob("scene_prompts_s*.json"))]
        names = (
            f"{episode}_剧本故事梗概与逐镜导演脚本.md",
            f"{episode}_视频提示词.md",
            f"{episode}_分镜头脚本.xlsx",
            f"{episode}_台词生成表.xlsx",
            f"{episode}_台词生成表.csv",
            f"{episode}_字幕时间轴.csv",
            f"{episode}_字幕.srt",
        )
        candidates.extend(folder / name for folder in (self.paths.delivery_dir, self.paths.work_dir) for name in names)
        files = [{"name": path.name, "path": str(path)} for path in dict.fromkeys(candidates) if path.is_file()]
        summary = f"{episode} · P1 已盖章，请确认 W4 终检后交接 P2。\n" + "\n".join(file["path"] for file in files)
        return {"files": files, "summary": summary}

    def _stop_hint(self, code: str, lock_info: dict[str, Any] | None) -> str:
        if code == "RESOURCE_BUSY":
            if lock_info and lock_info.get("locked"):
                pid_note = f"（PID {lock_info['owner_pid']}）" if lock_info.get("owner_pid") else ""
                return f"检测到后台已有另一进程{pid_note}正在推进本集，请等待其结束（可在工兵看板实时查看进度），无需重复点击。"
            return "先前的单集占用锁现已释放，可直接点击「立即重试推进」从断点继续，或清除此旧告警。"
        if code == "GENERATION_TIMEOUT":
            return "API 网关或上游模型响应超时（前序已完成块已断点保存）。可直接点「立即重试推进」从当前断点续跑；若连续超时可在「审图设置」切换备用后端/模型。"
        if code == "RATE_LIMITED":
            return "触发上游 429 速率限制/冷却，请待冷却倒计时归零后点击「立即重试推进」。"
        if code == "CONTENT_REFUSED":
            return "上游模型触发内容误拒，可在「审图设置」切换审图通道或调整措辞后重试。"
        if code == "P1_VISUAL_REJECTED":
            return "独立盲审存在退回单元，请按「盲审退回」卡片准备定向返工（每范围 1 次机会）。"
        if code in ("CHROME_NOT_LOGGED_IN", "AUTH_REQUIRED"):
            return "需要完成登录鉴权，请复制下方排障命令执行后再重试。"
        return "任务已停靠保护现场（前序通过成果均已落盘）。可展开下方详情排查，再点击「立即重试推进」或「向 AGY 留言沟通」。"

    def _stop(self, current: dict[str, Any], *, external_lock: dict[str, Any] | None = None) -> dict[str, Any] | None:
        result = self.last_result
        if result.get("passed") or result.get("awaiting"):
            return None
        raw = (result or current.get("last_stop") or {})
        if not raw or self.job:
            return None
        if result.get("code") and result.get("code") == current.get("last_stop", {}).get("code"):
            raw = {**current["last_stop"], **result}
        stop_file = self.paths.handoff_dir / "autopilot" / "last_stop.json"
        file_stop: dict[str, Any] = {}
        try:
            loaded = read_optional(stop_file)
            if isinstance(loaded, dict):
                file_stop = loaded
        except Exception:
            file_stop = {}
        if file_stop and (not raw.get("code") or file_stop.get("code") == raw.get("code")):
            raw = {**file_stop, **raw}
        code = raw.get("code") or raw.get("status") or "DESK_STOP"
        details = raw.get("details")
        tail = []
        log = details.get("log") if isinstance(details, dict) else None
        if log:
            try:
                path = safe_path(log, (self.paths.handoff_dir / "autopilot" / "logs",), file=True)
                with path.open("rb") as stream:
                    stream.seek(max(0, path.stat().st_size - 4800))
                    tail = stream.read(4800).decode("utf-8", errors="replace").splitlines()[-12:]
            except (DeskError, OSError):
                pass
        command = None
        if code in ("CHROME_NOT_LOGGED_IN", "AUTH_REQUIRED"):
            venv_py = HERE / ".venv" / "Scripts" / "python.exe"
            py_cmd = str(venv_py) if venv_py.is_file() else sys.executable
            command = f'"{py_cmd}" -X utf8 "{BRIDGE}" chrome-login --backend chrome_gemini --account {self.options.account}'
        stop_at = raw.get("at") or current.get("updated_at")
        if not stop_at and stop_file.is_file():
            try:
                stop_at = datetime.fromtimestamp(stop_file.stat().st_mtime).astimezone().isoformat()
            except OSError:
                stop_at = None
        lock_owner = external_lock
        if code == "RESOURCE_BUSY" and lock_owner is None:
            try:
                lock_owner = inspect_episode_lock(self.paths.work_dir, self.paths.handoff_dir)
            except Exception:
                lock_owner = None
        is_ext_locked = bool(external_lock and external_lock.get("locked"))
        can_retry = not self.read_only and not self.job and not is_ext_locked
        return self._clean({
            "code": code,
            "reason": raw.get("reason") or raw.get("message"),
            "stage": raw.get("stage"),
            "task_id": raw.get("task_id"),
            "at": stop_at,
            "stop_record": raw.get("stop_record") or (str(stop_file) if stop_file.is_file() else None),
            "details": details,
            "log_tail": tail,
            "suggested_command": command,
            "actionable_hint": self._stop_hint(str(code), lock_owner),
            "lock_owner": lock_owner,
            "can_retry": can_retry,
        })

    def clear_stop(self) -> dict[str, Any]:
        """Clear transient last_stop banner without altering any checkpoint step gate."""
        with self.lock:
            self._require_idle()
            self.last_result = {}
            cp = _checkpoint(self.paths)
            if "last_stop" in cp.data:
                cp.data.pop("last_stop", None)
                cp.save()
            stop_file = self.paths.handoff_dir / "autopilot" / "last_stop.json"
            try:
                stop_file.unlink(missing_ok=True)
            except OSError:
                pass
            self._record("已手动清除停机告警横幅（未修改任何门禁状态）")
            return {"ok": True, "cleared": True}

    def escalate_to_agy(self, body: dict[str, Any]) -> dict[str, Any]:
        """Record user feedback / error escalation to AGY inbox + board timeline and build a copyable prompt."""
        self._confirm_writable()
        if not isinstance(body, dict):
            raise DeskError(400, "INVALID_REQUEST", "请求须为 JSON 对象")
        raw_msg = body.get("message")
        if not isinstance(raw_msg, str) or not raw_msg.strip():
            raise DeskError(400, "EMPTY_MESSAGE", "请填写要发给 AGY 的说明或指令")
        message = board_sanitize_text(raw_msg.strip(), max_len=1500)
        source = board_sanitize_text(str(body.get("source") or "board").strip(), max_len=32) or "board"
        err_code = board_sanitize_text(str(body.get("error_code") or "").strip(), max_len=80)
        stage = board_sanitize_text(str(body.get("stage") or "").strip(), max_len=120)
        reason = board_sanitize_text(str(body.get("reason") or "").strip(), max_len=400)
        stop_record = board_sanitize_text(str(body.get("stop_record") or "").strip(), max_len=400)
        if not (err_code or stage or reason):
            st = self._stop(self._checkpoint_data())
            if st:
                err_code = str(st.get("code") or "")
                stage = str(st.get("stage") or st.get("task_id") or "")
                reason = str(st.get("reason") or "")
                stop_record = str(st.get("stop_record") or "")
        inbox_path = self.paths.handoff_dir / "autopilot" / "agy_inbox.jsonl"
        inbox_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": utc_now_iso(),
            "episode": self.paths.episode,
            "work_dir": str(self.paths.work_dir),
            "source": source,
            "stage": stage or None,
            "error_code": err_code or None,
            "reason": reason or None,
            "stop_record": stop_record or None,
            "message": message,
        }
        with self.lock:
            with inbox_path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(self._clean(record), ensure_ascii=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            self._record(f"已记录给 AGY 的沟通指令 · {err_code or stage or source}")
        title_suffix = " · ".join(p for p in (stage, err_code) if p)
        title = f"用户沟通 / 请求 AGY 处置{(' · ' + title_suffix) if title_suffix else ''}"
        preview_lines = [
            f"来源页面: {source}",
            f"剧集: {self.paths.episode}",
            f"阶段: {stage or '未指定'}",
            f"错误码: {err_code or '无'}",
            f"错误原因: {reason or '无'}",
            f"停机记录: {stop_record or '无'}",
            f"用户指令: {message}",
        ]
        event = append_board_event(
            worker="agy_master",
            status="waiting",
            title=title,
            task=message,
            output_preview="\n".join(preview_lines),
            artifacts=[str(inbox_path)] + ([stop_record] if stop_record else []),
            episode=self.paths.episode,
            stage=stage or None,
        )
        prompt_parts = [
            f"【{self.paths.episode} 看板报错沟通】",
            f"- 阶段/任务：{stage or '当前步骤'}",
            f"- 错误码：{err_code or '无'}",
        ]
        if reason:
            prompt_parts.append(f"- 原因：{reason}")
        if stop_record:
            prompt_parts.append(f"- 停机记录：{stop_record}")
        prompt_parts.append(f"- 我的意见/指令：{message}")
        prompt_parts.append("请核查并帮我处理或重试。")
        return self._clean({
            "ok": True,
            "event": event,
            "inbox_path": str(inbox_path),
            "copy_prompt": "\n".join(prompt_parts),
        })

    def state(self) -> dict[str, Any]:
        """Read a nonblocking view of episode artifacts and checkpoint stages."""
        with self.lock:
            current = self._checkpoint_data()
            steps = current.get("steps", {})
            repairs = current.get("repairs", {})
            task = self._task(current)
            rejections = self._rejections(steps, repairs)
            external_lock = None
            if not self.job:
                try:
                    probe = inspect_episode_lock(self.paths.work_dir, self.paths.handoff_dir)
                    if probe.get("locked") and not probe.get("is_self"):
                        external_lock = probe
                except Exception:
                    external_lock = None
            stop = self._stop(current, external_lock=external_lock)
            active_task = task["task_id"] if task else ""
            def completed(key):
                return steps.get(key, {}).get("status") == "COMPLETE"

            bible = read_optional(self.paths.work_dir / "episode_director_bible.json") or {}
            scopes = [item.get("micro_scene_id") or item.get("id") for item in bible.get("micro_scenes", [])
                      if isinstance(item, dict)] if isinstance(bible, dict) else []
            scopes = [scope for scope in scopes if isinstance(scope, str) and SCOPE_PATTERN.fullmatch(scope)]
            stage_done = {key: completed(key) for key, _ in PIPELINE}
            stage_done["w3"] = bool(scopes and all(completed(f"w3.{scope}") for scope in scopes)) or completed("p1_validate")
            stage_done["p1_audit"] = bool(scopes and all(completed(f"p1_audit.{scope}") for scope in ["stage_a", *scopes])) or completed("p1_merge")
            stage_done["p2_slot"] = completed("p1_stamp")
            w4 = self._w4(completed("p1_merge") and not completed("p1_stamp"))
            phase = next((key for key, _ in PIPELINE if not stage_done[key]), "p2_slot")
            if active_task:
                phase = "p1_audit" if task["scope"] else active_task.split(".", 1)[0]
            elif rejections:
                phase = "p1_audit"
            else:
                stop_stage = (stop or {}).get("stage") or ""
                if stop_stage.split(".", 1)[0] in dict(PIPELINE):
                    phase = stop_stage.split(".", 1)[0]
            if self.job and phase != self.observed_stage:
                self._record(f"当前阶段 · {dict(PIPELINE).get(phase, phase)}")
                self.observed_stage = phase

            pipeline = []
            if phase not in dict(PIPELINE):
                phase = "p1_audit" if active_task.startswith("repair.") else "w2"
            for stage, label in PIPELINE:
                status = "done" if stage_done[stage] else "pending"
                detail = ""
                if stage == "w3" and scopes:
                    done_w3 = sum(completed(f"w3.{scope}") for scope in scopes)
                    if done_w3 or any(name.startswith("w3.") for name in steps):
                        detail = f"{done_w3}/{len(scopes)} 块"
                elif stage == "p1_audit" and scopes:
                    expected_audit = ["stage_a", *scopes]
                    if any(name.startswith("p1_audit.") for name in steps):
                        done_audit = sum(completed(f"p1_audit.{scope}") for scope in expected_audit)
                        detail = f"{done_audit}/{len(expected_audit)} 块"
                else:
                    related = [
                        (name, step)
                        for name, step in steps.items()
                        if name.startswith(stage + ".") and not (stage == "p1_audit" and name.startswith("p1_audit.bundle."))
                    ]
                    if related:
                        total = max([len(related)] + [int(match[1]) for name, _ in related
                                                     if (match := re.search(r"of(\d+)$", name))]) if stage == "w2" else len(related)
                        detail = f"{sum(step.get('status') == 'COMPLETE' for _, step in related)}/{total} 块"
                if stage == phase and stage != "p2_slot":
                    if self.job:
                        status = "active"
                    elif task:
                        status = "awaiting" if task["mode"] == "normal" else "repair"
                        detail = active_task
                    elif rejections and stage == "p1_audit":
                        status = "rejected"
                    elif w4["needed"] or stop:
                        status = "blocked"
                        if w4["needed"]:
                            detail = "清单已就位" if w4["manifest_size"] else "等待 W4 清单"
                pipeline.append({"id": stage, "label": label, "status": status, "detail": detail})
            job = None
            if self.job:
                job = {"action": self.job["action"], "started_at": self.job["started_at"],
                       "elapsed_sec": round(time.monotonic() - self.job["clock"], 1), "stage": phase}
            return {
                "episode": self.paths.episode, "work_dir": str(self.paths.work_dir), "handoff_dir": str(self.paths.handoff_dir),
                "read_only_pilot": self.read_only, "options": asdict(self.options), "busy": bool(job), "active_job": job,
                "external_lock": external_lock,
                "logs": list(self.logs), "pipeline": pipeline, "current_task": task, "visual_rejections": rejections,
                "w4_status": w4, "p2_delivery": self._p2_delivery(w4) if completed("p1_stamp") else None, "last_stop": stop,
                "sidepanel_info": {"url": self.url, "extension_dir": str(HERE / "chrome_sidepanel")},
            }


def _clipboard_apis():
    if os.name != "nt":
        raise DeskError(501, "WINDOWS_REQUIRED", "本地剪贴板兜底仅支持 Windows")
    from ctypes import wintypes

    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    pointer = ctypes.c_void_p
    signatures = (
        (user.OpenClipboard, wintypes.BOOL, (wintypes.HWND,)),
        (user.CloseClipboard, wintypes.BOOL, ()),
        (user.EmptyClipboard, wintypes.BOOL, ()),
        (user.IsClipboardFormatAvailable, wintypes.BOOL, (wintypes.UINT,)),
        (user.GetClipboardData, pointer, (wintypes.UINT,)),
        (user.SetClipboardData, pointer, (wintypes.UINT, pointer)),
        (user.CreateWindowExW, wintypes.HWND, (wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                             ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                             wintypes.HMENU, wintypes.HINSTANCE, pointer)),
        (user.DestroyWindow, wintypes.BOOL, (wintypes.HWND,)),
        (kernel.GlobalAlloc, pointer, (wintypes.UINT, ctypes.c_size_t)),
        (kernel.GlobalLock, pointer, (pointer,)),
        (kernel.GlobalUnlock, wintypes.BOOL, (pointer,)),
        (kernel.GlobalSize, ctypes.c_size_t, (pointer,)),
        (kernel.GlobalFree, pointer, (pointer,)),
    )
    for fn, result, args in signatures:
        fn.restype, fn.argtypes = result, args
    return user, kernel


def _open_clipboard(user, owner=None):
    for attempt in range(3):
        if user.OpenClipboard(owner):
            return
        if attempt < 2:
            time.sleep(.05)
    raise DeskError(409, "CLIPBOARD_BUSY", "剪贴板正在被其他程序占用，请重试")


def win_clipboard_read() -> str:
    """Read Unicode text from the local Windows clipboard."""
    user, kernel = _clipboard_apis()
    _open_clipboard(user)
    try:
        if not user.IsClipboardFormatAvailable(13):
            return ""
        handle = user.GetClipboardData(13)
        size = kernel.GlobalSize(handle) if handle else 0
        if not size:
            return ""
        if size > MAX_BODY * 2:
            raise DeskError(413, "CLIPBOARD_TOO_LARGE", "剪贴板文本过大")
        address = kernel.GlobalLock(handle)
        if not address:
            raise DeskError(409, "CLIPBOARD_UNAVAILABLE", "无法读取剪贴板文本")
        try:
            return ctypes.string_at(address, size - size % 2).decode("utf-16-le", errors="replace").split("\x00", 1)[0]
        finally:
            kernel.GlobalUnlock(handle)
    finally:
        user.CloseClipboard()


def win_clipboard_write(text: str) -> None:
    """Write Unicode text using a temporary hidden Win32 clipboard owner."""
    if not isinstance(text, str) or "\x00" in text:
        raise DeskError(400, "INVALID_CLIPBOARD_TEXT", "剪贴板文本无效")
    user, kernel = _clipboard_apis()
    data = (text + "\x00").encode("utf-16-le")
    owner = user.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, None, None, None, None)
    if not owner:
        raise DeskError(409, "CLIPBOARD_UNAVAILABLE", "无法创建剪贴板窗口")
    handle = None
    try:
        handle = kernel.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        address = kernel.GlobalLock(handle) if handle else None
        if not address:
            raise DeskError(409, "CLIPBOARD_UNAVAILABLE", "无法分配剪贴板内存")
        try:
            ctypes.memmove(address, data, len(data))
        finally:
            kernel.GlobalUnlock(handle)
        _open_clipboard(user, owner)
        try:
            if not user.EmptyClipboard() or not user.SetClipboardData(13, handle):
                raise DeskError(409, "CLIPBOARD_UNAVAILABLE", "无法写入剪贴板")
            handle = None  # Ownership transferred to Windows
        finally:
            user.CloseClipboard()
    finally:
        if handle:
            kernel.GlobalFree(handle)
        user.DestroyWindow(owner)


def win_clipboard_write_files(paths: Sequence[Path | str]) -> int:
    """Write local file paths to the Windows clipboard as CF_HDROP (format 15)."""
    if os.name != "nt":
        raise DeskError(501, "WINDOWS_REQUIRED", "本地文件剪贴板仅支持 Windows")
    if not paths:
        raise DeskError(400, "NO_ATTACHMENTS", "附件文件列表为空")
    normalized: list[str] = []
    for raw in paths:
        text = str(raw)
        if not text or "\x00" in text:
            raise DeskError(400, "INVALID_CLIPBOARD_FILE", "附件文件路径无效")
        resolved = Path(text).resolve()
        if not resolved.is_file():
            raise DeskError(400, "INVALID_CLIPBOARD_FILE", "附件文件不存在或不是普通文件")
        normalized.append(os.path.normpath(str(resolved)))
    header = struct.pack("<IiiII", 20, 0, 0, 0, 1)  # DROPFILES: pFiles=20, pt=(0,0), fNC=0, fWide=1
    payload = header + ("\x00".join(normalized) + "\x00\x00").encode("utf-16-le")
    user, kernel = _clipboard_apis()
    owner = user.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, None, None, None, None)
    if not owner:
        raise DeskError(409, "CLIPBOARD_UNAVAILABLE", "无法创建剪贴板窗口")
    handle = None
    try:
        handle = kernel.GlobalAlloc(0x0042, len(payload))  # GMEM_MOVEABLE | GMEM_ZEROINIT
        address = kernel.GlobalLock(handle) if handle else None
        if not address:
            raise DeskError(409, "CLIPBOARD_UNAVAILABLE", "无法分配剪贴板内存")
        try:
            ctypes.memmove(address, payload, len(payload))
        finally:
            kernel.GlobalUnlock(handle)
        _open_clipboard(user, owner)
        try:
            if not user.EmptyClipboard() or not user.SetClipboardData(15, handle):  # CF_HDROP = 15
                raise DeskError(409, "CLIPBOARD_UNAVAILABLE", "无法写入文件剪贴板")
            handle = None  # Ownership transferred to Windows
        finally:
            user.CloseClipboard()
    finally:
        if handle:
            kernel.GlobalFree(handle)
        user.DestroyWindow(owner)
    return len(normalized)


_UNLOCK = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>解锁本机交付台</title>
<style nonce="__DESK_NONCE__">body{font:16px system-ui;background:#f3f6f9;color:#172333;margin:12vh auto 0;width:min(90%,440px)}
form{background:white;border:1px solid #d8e1eb;border-radius:14px;padding:24px}input,button{font:inherit;padding:10px;margin-top:10px;box-sizing:border-box}input{width:100%}</style>
<form action="/" method="get"><h1>解锁本机交付台</h1><label>本机 Token
<input type="password" name="token" required autocomplete="off"></label>
<button type="submit">打开工作台</button></form></html>"""


class DeskHTTPHandler(BaseHTTPRequestHandler):
    """Validate loopback routing, credentials and origin before dispatch."""

    def log_message(self, format, *args):
        # Request paths may contain a token for iframe bootstrap or images.
        return

    @property
    def desk(self) -> Desk:
        return self.server.registry.active_desk

    def _requested_episode(self, route):
        values = parse_qs(route.query).get("episode", []) + parse_qs(route.query).get("ep", [])
        if len(values) > 1:
            raise DeskError(400, "INVALID_EPISODE", "episode 参数重复")
        return values[0] if values else None

    def _resolve_desk(self, route, body=None):
        episode = self._requested_episode(route)
        if episode is None and isinstance(body, dict) and isinstance(body.get("episode"), str) and body.get("episode").strip():
            episode = body["episode"]
        return self.server.registry.resolve(episode)

    def _local_origins(self):
        port = self.desk.port
        return {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

    def _route(self):
        host = self.headers.get_all("Host", [])
        permitted = {f"127.0.0.1:{self.desk.port}", f"localhost:{self.desk.port}"}
        if len(host) != 1 or host[0].lower() not in permitted:
            raise DeskError(403, "HOST_FORBIDDEN", "请求 Host 须为本机交付台")
        route = urlsplit(self.path)
        if route.netloc or route.scheme or route.fragment:
            raise DeskError(400, "INVALID_REQUEST", "请求地址无效")
        return route

    def _origins(self):
        values = self.headers.get_all("Origin", [])
        if not values:
            return None
        origin = values[0]
        if len(values) != 1 or not (origin in self._local_origins() or EXTENSION_ORIGIN.fullmatch(origin)):
            raise DeskError(403, "ORIGIN_FORBIDDEN", "此来源不能调用交付台")
        return origin

    def _matches_token(self, supplied):
        return isinstance(supplied, str) and bool(TOKEN_PATTERN.fullmatch(supplied)) and hmac.compare_digest(
            supplied.encode("ascii"), self.desk.token.encode("ascii"),
        )

    def _auth(self, route):
        supplied = self.headers.get_all("X-Desk-Token", [])
        if len(supplied) == 1 and self._matches_token(supplied[0]):
            return
        if not supplied and route.path in ("/api/asset", "/api/p2/audio"):
            tokens = parse_qs(route.query).get("token", [])
            if len(tokens) == 1 and self._matches_token(tokens[0]):
                return
        raise DeskError(403, "TOKEN_REQUIRED", "交付台 Token 缺失或无效")

    def _headers(self, status, content_type, length, *, nonce=None, cors=None, cookie=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Permissions-Policy", "clipboard-read=(self), clipboard-write=(self)")
        scripts = f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}';" if nonce else ""
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; {scripts} img-src 'self'; media-src 'self'; connect-src 'self'; "
                         "form-action 'self'; base-uri 'none'; frame-ancestors 'self' chrome-extension:;")
        if cookie:
            self.send_header("Set-Cookie", f"{COOKIE_NAME}={self.desk.token}; Path=/; HttpOnly; SameSite=Lax")
        if cors:
            self.send_header("Access-Control-Allow-Origin", cors)
            self.send_header("Vary", "Origin")
            if self.command == "OPTIONS":
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Desk-Token")
                if self.headers.get("Access-Control-Request-Private-Network", "").lower() == "true":
                    self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def _send(self, status, data, *, mime="application/json; charset=utf-8", **header_args):
        payload = (json.dumps(data, ensure_ascii=False).encode("utf-8")
                   if mime.startswith("application/json") else data)
        self._headers(status, mime, len(payload), **header_args)
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _root(self, route, template: str = "desk_ui.html"):
        params = parse_qs(route.query)
        candidates = params.get("token", [])
        via_url = len(candidates) == 1 and self._matches_token(candidates[0])
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except Exception:
            jar.clear()
        valid_cookie = COOKIE_NAME in jar and self._matches_token(jar[COOKIE_NAME].value)
        nonce = secrets.token_urlsafe(16)
        if via_url or valid_cookie:
            text = (HERE / template).read_text(encoding="utf-8")
        else:
            unlock_action = "/board" if route.path == "/board" else ("/p2" if route.path == "/p2" else "/")
            text = _UNLOCK.replace('action="/"', f'action="{unlock_action}"', 1)
        content = text.replace("__DESK_NONCE__", nonce)
        if via_url or valid_cookie:
            content = content.replace("__DESK_BOOTSTRAP__", json.dumps({"token": self.desk.token}))
        self._send(200, content.encode("utf-8"), mime="text/html; charset=utf-8", nonce=nonce, cookie=via_url)

    def _body(self):
        if self.headers.get("Transfer-Encoding") or self.headers.get_content_type() != "application/json":
            raise DeskError(415, "JSON_REQUIRED", "请发送 application/json")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 9:
            raise DeskError(400, "INVALID_REQUEST", "请求长度无效")
        length = int(lengths[0])
        if length > MAX_BODY:
            raise DeskError(413, "REQUEST_TOO_LARGE", "请求超过本地回包上限")
        try:
            data = strict_json(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise DeskError(400, "INVALID_REQUEST", "请求须为合法 JSON 对象") from exc
        if not isinstance(data, dict):
            raise DeskError(400, "INVALID_REQUEST", "请求须为合法 JSON 对象")
        return data

    def _package_body(self):
        kind = self.headers.get_content_type()
        if kind == "application/json":
            return self._body()
        if self.headers.get("Transfer-Encoding") or kind not in ("application/zip", "multipart/form-data"):
            raise DeskError(415, "PACKAGE_CONTENT_TYPE", "包接入支持 JSON、ZIP 和 multipart/form-data")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,9}", lengths[0]):
            raise DeskError(400, "INVALID_REQUEST", "请求长度无效")
        size = int(lengths[0])
        if size > MAX_PACKAGE_UPLOAD:
            raise DeskError(413, "PACKAGE_TOO_LARGE", "上传包超过 64 MiB，可通过本地路径接入")
        data = self.rfile.read(size)
        if len(data) != size or not data:
            raise DeskError(400, "INCOMPLETE_PACKAGE", "上传包不完整")
        if kind == "application/zip":
            return {"zip_bytes": data, "zip_filename": "package.zip"}
        content_type = self.headers.get("Content-Type")
        if len(content_type) > 500 or not content_type.isascii() or any(ord(c) < 32 for c in content_type):
            raise DeskError(400, "INVALID_MULTIPART", "表单类型无效")
        mime = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + data
        )
        if not mime.is_multipart() or mime.defects:
            raise DeskError(400, "INVALID_MULTIPART", "上传表单不完整")
        result = {}
        for part in mime.iter_parts():
            field = part.get_param("name", header="content-disposition")
            if part.is_multipart() or part.defects or part.get_content_disposition() != "form-data":
                raise DeskError(400, "INVALID_MULTIPART", "上传表单内容无效")
            if part.get_filename() and field in ("file", "zip", "package"):
                if "zip_bytes" in result:
                    raise DeskError(400, "INVALID_MULTIPART", "每次仅支持一个 ZIP 包")
                result.update(zip_filename=part.get_filename(), zip_bytes=part.get_payload(decode=True))
            elif field in ("account_assignments", "wave_filter", "auto_generate") and field not in result:
                try:
                    result[field] = strict_json(part.get_payload(decode=True).decode("utf-8"))
                except (ValueError, RecursionError) as exc:
                    raise DeskError(400, "INVALID_MULTIPART", "表单元数据须为有效 JSON") from exc
            else:
                raise DeskError(400, "INVALID_MULTIPART", "上传表单包含未知或重复字段")
        if "zip_bytes" not in result:
            raise DeskError(400, "INVALID_MULTIPART", "缺少 ZIP 文件")
        return result

    def _allowed_origin(self):
        values = self.headers.get_all("Origin", [])
        if len(values) != 1:
            return None
        origin = values[0]
        if origin in self._local_origins() or EXTENSION_ORIGIN.fullmatch(origin):
            return origin
        return None

    def _asset(self, route, *, cors=None):
        paths = parse_qs(route.query).get("path", [])
        if len(paths) != 1:
            raise DeskError(400, "INVALID_REQUEST", "图片请求缺少唯一路径")
        target = self._resolve_desk(route).image_path(paths[0])
        with target.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            self._headers(200, mimetypes.guess_type(target.name)[0] or "application/octet-stream", size, cors=cors)
            try:
                while chunk := stream.read(64 * 1024):
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def _p2_audio(self, route, *, cors=None):
        paths = parse_qs(route.query).get("path", [])
        if len(paths) != 1:
            raise DeskError(400, "INVALID_REQUEST", "音频请求缺少唯一路径")
        target = self._resolve_desk(route).p2.audio_path(paths[0])
        with target.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            range_hdr = self.headers.get("Range", "").strip()
            start, end, status = 0, max(0, size - 1), 200
            if range_hdr and size > 0:
                m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_hdr)
                if m and (m.group(1) or m.group(2)):
                    if m.group(1):
                        start = int(m.group(1))
                        end = int(m.group(2)) if m.group(2) else size - 1
                    else:
                        suffix = int(m.group(2))
                        start = max(0, size - suffix)
                        end = size - 1
                    if start > end or start >= size:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    end = min(end, size - 1)
                    status = 206
            length = (end - start + 1) if size > 0 else 0
            self.send_response(status)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none';")
            if cors:
                self.send_header("Access-Control-Allow-Origin", cors)
                self.send_header("Vary", "Origin")
            self.end_headers()
            if length <= 0:
                return
            stream.seek(start)
            remaining = length
            try:
                while remaining > 0:
                    chunk = stream.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def _get(self):
        route = self._route()
        if route.path == "/":
            return self._root(route, "desk_ui.html")
        if route.path == "/board":
            return self._root(route, "board_ui.html")
        if route.path == "/p2":
            return self._root(route, "p2_ui.html")
        if route.path == "/api/health":
            origin = self.headers.get("Origin")
            cors = origin if origin and (origin in self._local_origins() or EXTENSION_ORIGIN.fullmatch(origin)) else "*"
            return self._send(200, {"ok": True, "app": "ext_collab_desk", "version": __version__}, cors=cors)
        if route.path.startswith("/api/"):
            origin = self._origins()
            self._auth(route)
            if route.path == "/api/episodes":
                target = self._resolve_desk(route)
                return self._send(200, {"ok": True, "project_dir": str(self.server.registry.project_dir), "active_episode": self.server.registry.active_episode, "episodes": self.server.registry.list_episodes(current_episode=target.paths.episode)}, cors=origin)
            target = self._resolve_desk(route)
            if route.path == "/api/session":
                return self._send(200, {"ok": True, "app": "ext_collab_desk", "version": __version__, "episode": target.paths.episode, "active_episode": self.server.registry.active_episode, "episodes": self.server.registry.list_episodes(current_episode=target.paths.episode)}, cors=origin)
            if route.path == "/api/state":
                payload = target.state(); payload.update({"project_dir": str(self.server.registry.project_dir), "active_episode": self.server.registry.active_episode, "episodes": self.server.registry.list_episodes(current_episode=target.paths.episode)}); return self._send(200, payload, cors=origin)
            if route.path == "/api/board":
                return self._send(200, build_board_snapshot(target, episodes=self.server.registry.list_episodes(current_episode=target.paths.episode), active_episode=self.server.registry.active_episode, project_dir=self.server.registry.project_dir), cors=origin)
            if route.path == "/api/p2/autopilot/state":
                return self._send(200, target.p2.autopilot_state(), cors=origin)
            if route.path == "/api/p2/ledger":
                return self._send(200, target.p2.ledger_state(), cors=origin)
            if route.path == "/api/p2/state":
                return self._send(200, target.p2.state(), cors=origin)
            if route.path == "/api/p2/batch":
                ids = parse_qs(route.query).get("id", [])
                if len(ids) != 1 or not ids[0].strip():
                    raise DeskError(400, "INVALID_REQUEST", "批次详情请求缺少唯一 id 参数")
                return self._send(200, target.p2.batch_detail(ids[0].strip()), cors=origin)
            if route.path == "/api/p2/audio":
                return self._p2_audio(route, cors=origin)
            if route.path == "/api/asset":
                return self._asset(route, cors=origin)
        raise DeskError(404, "NOT_FOUND", "交付台接口不存在")

    def _post(self):
        route = self._route()
        origin = self._origins()
        if route.path == "/api/health":
            raise DeskError(405, "METHOD_NOT_ALLOWED", "健康检查只支持 GET")
        self._auth(route)
        if route.path == "/api/p2/autopilot/ingest":
            target = self._resolve_desk(route)
            target._confirm_writable()
            if not _UPLOAD_SLOT.acquire(blocking=False):
                raise DeskError(409, "UPLOAD_BUSY", "交付台正在接收另一个包")
            try:
                value, status = target.p2.handle_post(route.path, self._package_body())
                return self._send(status, value, cors=origin)
            finally:
                _UPLOAD_SLOT.release()
        if route.path == "/api/episodes/select":
            body = self._body()
            ep = body.get("episode")
            if not isinstance(ep, str) or not ep.strip():
                raise DeskError(400, "INVALID_EPISODE", "缺少有效的剧集名称")
            selected_desk, episodes = self.server.registry.select(ep.strip())
            _save_last_episode_dir(selected_desk.paths)
            return self._send(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "episode": selected_desk.paths.episode,
                    "active_episode": selected_desk.paths.episode,
                    "project_dir": str(self.server.registry.project_dir),
                    "episodes": episodes,
                },
                cors=origin,
            )
        if route.path == "/api/board/event":
            body = self._body()
            target = self._resolve_desk(route)
            try:
                value = handle_board_post(body, episode_name=target.paths.episode)
            except ValueError as exc:
                raise DeskError(400, "INVALID_BOARD_EVENT", str(exc)) from exc
            return self._send(HTTPStatus.OK, value, cors=origin)
        if route.path in ("/api/clipboard/read", "/api/clipboard/write"):
            target = self._resolve_desk(route)
            target._confirm_writable()
            body = self._body()
            if route.path == "/api/clipboard/read":
                return self._send(HTTPStatus.OK, {"text": win_clipboard_read()}, cors=origin)
            win_clipboard_write(body.get("text"))
            return self._send(HTTPStatus.OK, {"ok": True}, cors=origin)
        # Validate target episode writability before reading body when ?episode= is provided or default desk is used.
        ep_query = self._requested_episode(route)
        if ep_query is not None or route.path not in ("/api/advance", "/api/clear-stop", "/api/build-w4", "/api/board/escalate"):
            target = self._resolve_desk(route)
            target._confirm_writable()
            body = self._body()
        else:
            body = self._body()
            target = self._resolve_desk(route, body)
            target._confirm_writable()
        if route.path.startswith("/api/p2/"):
            value, status = target.p2.handle_post(route.path, body)
            return self._send(status, value, cors=origin)
        status = HTTPStatus.OK
        if route.path == "/api/advance":
            raw_overrides = body.get("options") if "options" in body else {k: v for k, v in body.items() if k != "episode"}
            if not isinstance(raw_overrides, dict):
                raise DeskError(400, "INVALID_OPTIONS", "选项须为 JSON 对象")
            value, status = target.advance(raw_overrides), HTTPStatus.ACCEPTED
        elif route.path == "/api/submit-reply":
            value, status = target.submit_reply(body), HTTPStatus.ACCEPTED
        elif route.path == "/api/start-repair":
            value, status = target.start_repair(body.get("scope")), HTTPStatus.ACCEPTED
        elif route.path == "/api/build-w4":
            value, status = target.build_w4(bool(body.get("force"))), HTTPStatus.ACCEPTED
        elif route.path == "/api/clear-stop":
            value = target.clear_stop()
        elif route.path == "/api/board/escalate":
            value = target.escalate_to_agy(body)
        elif route.path == "/api/options":
            overrides = body.get("options", body)
            value = target.update_options(overrides)
        elif route.path == "/api/open-attachments":
            value = target.open_path(body.get("kind"))
        elif route.path == "/api/clipboard/copy-attachments":
            value = target.copy_attachments()
        else:
            raise DeskError(404, "NOT_FOUND", "交付台接口不存在")
        self._send(status, value, cors=origin)

    def _options(self):
        route = self._route()
        origin = self._origins()
        if not route.path.startswith("/api/"):
            raise DeskError(404, "NOT_FOUND", "交付台接口不存在")
        self._headers(204, "text/plain", 0, cors=origin or ("*" if route.path == "/api/health" else None))

    def _handle(self, action):
        try:
            action()
        except DeskError as exc:
            cors = None if exc.code in ("HOST_FORBIDDEN", "ORIGIN_FORBIDDEN") else self._allowed_origin()
            self._send(exc.status, _public_error(exc), cors=cors)
        except P2Error as exc:
            self._send(
                exc.status,
                {"ok": False, "error": {"code": exc.code, "message": str(exc), "details": exc.details}},
                cors=self._allowed_origin(),
            )
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except (ValueError, OSError, KeyError, TypeError, RecursionError) as exc:
            self._send(
                500,
                _public_error(DeskError(500, "DESK_LOCAL_ERROR", f"本地操作失败：{type(exc).__name__}")),
                cors=self._allowed_origin(),
            )

    def do_GET(self):
        self._handle(self._get)

    def do_POST(self):
        self._handle(self._post)

    def do_OPTIONS(self):
        self._handle(self._options)


class DeskHTTPServer(ThreadingHTTPServer):
    """Loopback-only HTTP server. Requests run independently of the worker."""

    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, desk: Desk, port: int):
        self.autopilot_running = False
        self.registry = EpisodeDeskRegistry(desk, self._create_sibling_desk)
        desk._registry = self.registry
        super().__init__(("127.0.0.1", port), DeskHTTPHandler)
        desk.port = self.server_port

    @property
    def desk(self):
        return self.registry.active_desk

    @desk.setter
    def desk(self, value):
        if hasattr(self, "registry"):
            self.registry._desks[value.paths.episode] = value
            self.registry._active_episode = value.paths.episode
        else:
            self._desk_before_registry = value

    def _create_sibling_desk(self, paths):
        initial = self.registry._initial_desk
        base_options = getattr(initial, "options", None) or DeskOptions()
        try:
            previous = _checkpoint(paths).data.get("resume_options", {})
            if not isinstance(previous, dict):
                previous = {}
        except Exception:
            previous = {}
        prefs = _load_desk_prefs()
        merged = DeskOptions(**{
            key: (
                previous.get(key) if previous.get(key) is not None
                else prefs.get(key) if prefs.get(key) is not None
                else getattr(base_options, key)
            )
            for key in asdict(DeskOptions()).keys()
        })
        try:
            merged = merged.with_public_overrides({
                key: getattr(merged, key)
                for key in (
                    "account", "writer_backend", "api_model", "api_edge_model",
                    "api_video_fps", "api_video_processing", "api_media_resolution", "api_thinking_level", "api_service_tier",
                    "aistudio_model", "qc_backend", "qc_model", "audit_granularity",
                    "gemini_gem_url", "audit_bundle", "auto_w4",
                )
            })
        except Exception:
            merged = base_options
        desk = Desk(
            paths,
            getattr(initial, "token", ""),
            options=merged,
            cli_flags=getattr(initial, "cli_flags", ()) or (),
            runner=getattr(initial, "runner", run_command) or run_command,
        )
        desk.port = self.server_port
        desk._registry = self.registry
        if self.autopilot_running and not desk.read_only:
            desk.p2.autopilot.start()
        return desk

    def serve_forever(self, poll_interval=0.5):
        self.autopilot_running = True
        if not self.desk.read_only:
            self.desk.p2.autopilot.start()
        super().serve_forever(poll_interval=poll_interval)

    def server_close(self):
        try:
            for target in tuple(self.registry._desks.values()):
                target.p2.autopilot.close()
        finally:
            super().server_close()

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(10)
        return connection, address


def create_desk_server(desk: Desk, host: str = "127.0.0.1", port: int | None = None) -> DeskHTTPServer:
    """Bind the requested loopback port or probe the default 31-port range."""
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("交付台仅允许绑定 127.0.0.1 或 localhost")
    ports = (port,) if port is not None else range(DEFAULT_PORT, DEFAULT_PORT + 31)
    for candidate in ports:
        try:
            return DeskHTTPServer(desk, candidate)
        except OSError as exc:
            if port is not None or (exc.errno not in (errno.EADDRINUSE, errno.EACCES, 10048, 10013)
                                    and getattr(exc, "winerror", None) not in (10048, 10013)):
                raise
    raise OSError("交付台默认端口 18765–18795 都已占用")


def _win_desktop_info() -> tuple[str | None, str | None, str | None]:
    """Return (window_station, thread_desktop, startup_desktop) on Windows."""
    if os.name != "nt":
        return None, None, None
    try:
        from ctypes import wintypes

        uoi_name = 2
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetProcessWindowStation.restype = wintypes.HANDLE
        user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
        user32.GetThreadDesktop.restype = wintypes.HANDLE
        user32.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetUserObjectInformationW.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        def _obj_name(handle: Any) -> str | None:
            if not handle:
                return None
            buf = ctypes.create_unicode_buffer(256)
            needed = wintypes.DWORD(0)
            if not user32.GetUserObjectInformationW(handle, uoi_name, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
                return None
            return buf.value or None

        class _StartupInfoW(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR),
                ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD),
                ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD),
                ("dwYSize", wintypes.DWORD),
                ("dwXCountChars", wintypes.DWORD),
                ("dwYCountChars", wintypes.DWORD),
                ("dwFillAttribute", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD),
                ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
                ("hStdInput", wintypes.HANDLE),
                ("hStdOutput", wintypes.HANDLE),
                ("hStdError", wintypes.HANDLE),
            ]

        kernel32.GetStartupInfoW.argtypes = [ctypes.POINTER(_StartupInfoW)]
        kernel32.GetStartupInfoW.restype = None
        si = _StartupInfoW()
        si.cb = ctypes.sizeof(si)
        kernel32.GetStartupInfoW(ctypes.byref(si))

        winsta = _obj_name(user32.GetProcessWindowStation())
        thread_desktop = _obj_name(user32.GetThreadDesktop(kernel32.GetCurrentThreadId()))
        startup_desktop = (si.lpDesktop or "").strip() or None
        return winsta, thread_desktop, startup_desktop
    except Exception:
        return None, None, None


def can_open_interactive_browser(
    desktop_info: tuple[str | None, str | None, str | None] | None = None,
) -> tuple[bool, str]:
    """Ensure auto-opening a browser only runs on Windows' visible WinSta0\\Default desktop."""
    if desktop_info is None and os.name != "nt":
        return True, "non-windows"
    winsta, thread_desktop, startup_desktop = (
        desktop_info if desktop_info is not None else _win_desktop_info()
    )
    label = f"{winsta or '?'}\\{thread_desktop or '?'}"
    if not winsta or winsta.lower() != "winsta0":
        return False, label
    if not thread_desktop or thread_desktop.lower() != "default":
        return False, label
    if startup_desktop:
        parts = [p for p in re.split(r"[\\/]+", startup_desktop.strip()) if p]
        if parts and parts[-1].lower() != "default":
            return False, f"{label} (startup={startup_desktop})"
    return True, label


def open_browser_url(url: str) -> bool:
    """Open a local dashboard URL in the user's browser with Windows startfile fallback."""
    try:
        if webbrowser.open(url, new=2):
            return True
    except Exception:
        pass
    if os.name == "nt" and hasattr(os, "startfile"):
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        except OSError:
            pass
    return False


def _startup_open(desk: Desk, args) -> None:
    if args.no_open:
        return
    if getattr(args, "p2", False):
        route = "/p2"
    elif getattr(args, "board", False):
        route = "/board"
    else:
        route = "/"
    ok, desktop_desc = can_open_interactive_browser()
    if not ok:
        print(
            f"[提示] 当前处于非交互桌面（{desktop_desc}），已跳过自动唤起浏览器（避免 Chrome 锁在后台不可见桌面）。"
            f"请双击桌面「启动本地看板.bat」或手动访问：{desk.url}{route}",
            flush=True,
        )
        return
    open_browser_url(f"{desk.url}{route}?" + urlencode({"token": desk.token}))


def _desk_state_dir() -> Path:
    override = os.environ.get("EXT_COLLAB_DESK_TOKEN_FILE")
    if override:
        return Path(override).absolute().parent
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return (local / "ext_collab_desk").absolute()


def _save_last_episode_dir(paths: EpisodePaths) -> None:
    """Remember the last validated episode directory for launcher convenience."""
    if paths.work_dir.resolve().is_relative_to(PILOT.resolve()):
        return
    try:
        target = _desk_state_dir() / "last_episode_dir.txt"
        if target.resolve().is_relative_to(PILOT.resolve()) or target.is_symlink():
            return
        write_text_atomic(target, str(paths.work_dir) + "\n")
    except OSError:
        pass


def _validate_desk_episode_paths(paths: EpisodePaths, raw_episode_dir: str | None = None) -> None:
    """Reject tool folders, project roots, or non-episode folders before booting Desk."""
    here = HERE.resolve()
    raw = Path(raw_episode_dir).resolve() if raw_episode_dir else None
    if raw is not None and (raw == here or raw.is_relative_to(here)):
        raise ValueError(
            f"传入的是交付台工具目录（{raw.name}），不是单集目录。"
            "请拖入「项目\\中间文件\\在制工作区\\第XX集」或「项目\\分集\\第XX集」"
        )
    if paths.project_dir.resolve() == here or paths.project_dir.resolve().is_relative_to(here):
        raise ValueError(
            "不能在交付台工具目录内启动单集。"
            "请拖入「项目\\中间文件\\在制工作区\\第XX集」或「项目\\分集\\第XX集」"
        )
    if raw is not None and (raw / "中间文件" / "原片分析").is_dir():
        analysis_root = raw / "中间文件" / "原片分析"
        candidates = sorted(p.name for p in analysis_root.iterdir() if p.is_dir())
        hint = (
            f"，例如：{raw / '中间文件' / '在制工作区' / candidates[0]}"
            if candidates else "（如 项目\\中间文件\\在制工作区\\第01集）"
        )
        raise ValueError(f"传入的是项目根目录，请拖入具体单集目录{hint}")
    if not paths.analysis_dir.is_dir() and not paths.handoff_dir.is_dir():
        raise ValueError(
            f"不是有效的单集目录（未找到原片分析目录：{paths.analysis_dir}）。"
            "请拖入「项目\\中间文件\\在制工作区\\第XX集」或「项目\\分集\\第XX集」"
        )


def _load_desk_prefs() -> dict[str, Any]:
    """Read optional non-secret local Desk preferences (never raises on missing/corrupt files)."""
    target = _desk_state_dir() / "desk_prefs.json"
    try:
        if target.is_symlink() or not target.is_file():
            return {}
        data = read_json(target, {})
        if not isinstance(data, dict):
            return {}
        prefs: dict[str, Any] = {}
        if data.get("writer_backend") in ("aistudio_assist", "gemini_api"):
            prefs["writer_backend"] = data["writer_backend"]
        if isinstance(data.get("api_model"), str) and re.fullmatch(r"[A-Za-z0-9._-]{1,100}", data["api_model"]):
            prefs["api_model"] = data["api_model"]
        if isinstance(data.get("api_edge_model"), str) and re.fullmatch(r"[A-Za-z0-9._-]{1,100}", data["api_edge_model"]):
            prefs["api_edge_model"] = data["api_edge_model"]
        if data.get("api_thinking_level") in ("auto", "low", "medium", "high", "xhigh"):
            prefs["api_thinking_level"] = data["api_thinking_level"]
        raw_fps = data.get("api_video_fps")
        if not isinstance(raw_fps, bool) and isinstance(raw_fps, (int, float)) and math.isfinite(float(raw_fps)) and 1 <= float(raw_fps) <= 4:
            prefs["api_video_fps"] = int(raw_fps) if float(raw_fps).is_integer() else float(raw_fps)
        if data.get("api_video_processing") in ("static", "w2_agentic", "agentic"):
            prefs["api_video_processing"] = data["api_video_processing"]
        if data.get("api_media_resolution") in ("low", "medium", "high", "ultra_high"):
            prefs["api_media_resolution"] = data["api_media_resolution"]
        if data.get("api_service_tier") in ("flex", "standard"):
            prefs["api_service_tier"] = data["api_service_tier"]
        if data.get("qc_backend") in ("gemini_relay", "chrome_gemini"):
            print(f"警告：交付台旧偏好 {data.get('qc_backend')} 已迁移至 openai_api（gpt-6.3-astra）。", file=sys.stderr)
            prefs["qc_backend"] = "openai_api"
            prefs["qc_model"] = "gpt-6.3-astra"
        elif data.get("qc_backend") in ("openai_api", "desktop_assist"):
            prefs["qc_backend"] = data["qc_backend"]
        if "qc_model" not in prefs and isinstance(data.get("qc_model"), str) and re.fullmatch(r"[A-Za-z0-9._-]{1,160}", data["qc_model"]):
            prefs["qc_model"] = data["qc_model"]
        if data.get("audit_granularity") in ("segment_then_scene", "scene", "bundle"):
            prefs["audit_granularity"] = data["audit_granularity"]
        if "gemini_gem_url" in data:
            try:
                prefs["gemini_gem_url"] = validate_gemini_gem_url(data.get("gemini_gem_url"))
            except ValueError:
                pass
        if type(data.get("audit_bundle")) is bool:
            prefs["audit_bundle"] = data["audit_bundle"]
        if type(data.get("auto_w4")) is bool:
            prefs["auto_w4"] = data["auto_w4"]
        return prefs
    except (OSError, ValueError):
        return {}


def _save_desk_prefs(options: DeskOptions) -> None:
    """Persist non-secret local Desk preferences outside protected pilot."""
    try:
        target = _desk_state_dir() / "desk_prefs.json"
        if target.resolve().is_relative_to(PILOT.resolve()) or target.is_symlink():
            return
        write_json_atomic(target, {
            "writer_backend": options.writer_backend,
            "api_model": options.api_model,
            "api_edge_model": options.api_edge_model,
            "api_thinking_level": options.api_thinking_level,
            "api_video_fps": options.api_video_fps,
            "api_video_processing": options.api_video_processing,
            "api_media_resolution": options.api_media_resolution,
            "api_service_tier": options.api_service_tier,
            "qc_backend": options.qc_backend,
            "qc_model": options.qc_model,
            "audit_granularity": options.audit_granularity,
            "gemini_gem_url": options.gemini_gem_url,
            "audit_bundle": options.audit_bundle,
            "auto_w4": options.auto_w4,
        })
    except OSError:
        pass


def _cmd_desk(args: argparse.Namespace) -> int:
    try:
        _reject_deprecated_qc_backend(getattr(args, "qc_backend", None))
        paths = resolve_episode_paths(episode_dir=args.episode_dir, project_dir=args.project_dir,
                                      episode=args.episode, out_dir=args.out_dir)
        _validate_desk_episode_paths(paths, args.episode_dir)
        _save_last_episode_dir(paths)
        previous = dict(_checkpoint(paths).data.get("resume_options") or {})
        if previous.get("qc_backend") in ("gemini_relay", "chrome_gemini"):
            print(f"警告：交付台旧检查点的审校来源 {previous.get('qc_backend')} 已迁移至 openai_api（gpt-6.3-astra）。", file=sys.stderr)
            previous.update(qc_backend="openai_api", qc_model="gpt-6.3-astra")
        prefs = _load_desk_prefs()
        defaults = DeskOptions()
        options = DeskOptions(**{
            key: (
                getattr(args, key, None) if getattr(args, key, None) is not None
                else previous.get(key) if previous.get(key) is not None
                else prefs.get(key) if prefs.get(key) is not None
                else value
            )
            for key, value in asdict(defaults).items()
        })
        options = options.with_public_overrides({
            key: getattr(options, key)
            for key in (
                "account", "writer_backend", "api_model", "api_edge_model",
                "api_video_fps", "api_video_processing", "api_media_resolution", "api_thinking_level", "api_service_tier",
                "aistudio_model", "qc_backend", "qc_model", "audit_granularity",
                "gemini_gem_url", "audit_bundle", "auto_w4",
            )
        })
        flags = []
        for key in ("proxy_server", "selectors", "gemini_profile_dir"):
            value = getattr(args, key)
            if value:
                flags += ["--" + key.replace("_", "-"), str(value)]
        split_flags = ("split_w2", "no_split_w2")
        if args.split_w2 or args.no_split_w2:
            flags.extend("--" + key.replace("_", "-") for key in split_flags if getattr(args, key))
        else:
            flags.extend("--" + key.replace("_", "-") for key in split_flags if previous.get(key))
        desk = Desk(paths, load_desk_token(), options, cli_flags=tuple(flags))
        with create_desk_server(desk, args.host, args.port) as server:
            entry_path = "/p2" if getattr(args, "p2", False) else ("/board" if getattr(args, "board", False) else "/")
            print(f"交付台 · {paths.episode} · {desk.url}{entry_path} · Ctrl+C 停止", flush=True)
            threading.Thread(target=_startup_open, args=(desk, args), daemon=True).start()
            if not args.no_auto_advance and not desk.read_only and not getattr(args, "p2", False):
                def auto_advance():
                    try:
                        state = desk.state()
                        if not (state["current_task"] or state["visual_rejections"] or state["p2_delivery"]
                                or state["w4_status"]["needed"] or state["last_stop"]):
                            desk.advance()
                    except (DeskError, ValueError, OSError):
                        with desk.lock:
                            desk._record("自动推进未开始，请检查当前状态")
                threading.Thread(target=auto_advance, name="ext-collab-desk-start", daemon=True).start()
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (DeskError, ValueError, OSError, AdapterStopError) as exc:
        print(f"交付台启动失败：{exc}", file=sys.stderr)
        return 1
    return 0


def register_subcommands(subparsers: argparse._SubParsersAction) -> None:
    """Install the Desk CLI without loading browser or clipboard dependencies."""
    from ext_collab.ext_bridge import _add_episode_args

    parser = subparsers.add_parser("desk", help="启动本机 A+ 交付台")
    _add_episode_args(parser)
    parser.add_argument("--account", choices=("main", "alt"))
    parser.add_argument("--writer-backend", choices=("aistudio_assist", "gemini_api"), help="视频拆分写词通道：aistudio_assist（AI Studio 辅助）或 gemini_api（官方 Gemini API，代替 AI Studio）")
    parser.add_argument("--api-model", help="官方 Gemini API 视频分析模型名（默认 gemini-4-hydrogen）")
    parser.add_argument("--api-edge-model", help="官方 Gemini API 刀刃场次（is_golden_15s/is_climax）专用模型（如 gemini-4-neon）")
    parser.add_argument("--api-thinking-level", choices=("auto", "low", "medium", "high", "xhigh"))
    parser.add_argument("--api-video-fps", type=float, help="官方 Gemini API 视频静态采样 FPS（1–4；留空按场次自动推荐）")
    parser.add_argument("--api-video-processing", choices=("static", "w2_agentic", "agentic"), help="官方 Gemini API 视频理解模式（static / w2_agentic / agentic）")
    parser.add_argument("--api-media-resolution", choices=("low", "medium", "high", "ultra_high"), help="官方 Gemini API 媒体分辨率（默认 low）")
    parser.add_argument("--api-service-tier", choices=("flex", "standard"), help="官方 Gemini API 服务档位（默认 flex）")
    parser.add_argument("--aistudio-model")
    parser.add_argument("--qc-backend", choices=("openai_api", "desktop_assist"))
    parser.add_argument("--gemini-model")
    parser.add_argument("--qc-model")
    parser.add_argument("--audit-granularity", choices=("segment_then_scene", "scene", "bundle"))
    parser.add_argument("--gemini-gem-url", help="自定义 Gemini 审图笔记本/Gem 链接（https://gemini.google.com/notebook/... 或 /gem/...）")
    bundle_grp = parser.add_mutually_exclusive_group()
    bundle_grp.add_argument("--audit-bundle", dest="audit_bundle", action="store_true", default=None)
    bundle_grp.add_argument("--no-audit-bundle", dest="audit_bundle", action="store_false")
    w4_grp = parser.add_mutually_exclusive_group()
    w4_grp.add_argument("--auto-w4", dest="auto_w4", action="store_true", default=None)
    w4_grp.add_argument("--no-auto-w4", dest="auto_w4", action="store_false")
    parser.add_argument("--proxy-server")
    parser.add_argument("--selectors", type=Path)
    parser.add_argument("--gemini-profile-dir", type=Path)
    parser.add_argument("--w2-max-part-sec", type=float)
    parser.add_argument("--w2-max-shots-per-part", type=int)
    parser.add_argument("--max-segments-per-chunk", type=int)
    split = parser.add_mutually_exclusive_group()
    split.add_argument("--split-w2", action="store_true")
    split.add_argument("--no-split-w2", action="store_true")
    parser.add_argument("--host", choices=("127.0.0.1", "localhost"), default="127.0.0.1")
    parser.add_argument("--port", type=int, choices=range(1, 65536), metavar="1..65535")
    parser.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--board", action="store_true", help="启动后直接打开本地多工兵指挥看板 /board")
    parser.add_argument("--p2", action="store_true", help="启动后直接打开 P2 工作台 /p2")
    start = parser.add_mutually_exclusive_group()
    start.add_argument("--auto-start", dest="no_auto_advance", action="store_false")
    start.add_argument("--no-auto-advance", dest="no_auto_advance", action="store_true", help="仅监听，由界面按钮推进")
    parser.set_defaults(func=_cmd_desk, no_auto_advance=True)
