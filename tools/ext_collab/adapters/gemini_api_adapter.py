from __future__ import annotations

import contextlib
import hashlib
import math
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from ext_collab.adapters.base import (
    AdapterErrorCode as Code,
    AdapterRequest,
    AdapterResponse,
    AdapterStopError,
    BaseAdapter,
    SessionHandle,
    extract_json_blocks,
    new_run_id,
    write_thought_summary_sidecar,
)
from ext_collab.common import read_json, write_json_atomic, write_text_atomic
from ext_collab.official_gemini_ledger import (
    OfficialGeminiBudgetExceededError,
    append_official_gemini_usage,
    check_official_gemini_budget,
)

DEFAULT_API_MODEL = "gemini-4-hydrogen"
OFFICIAL_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
_MIN_ANCHOR_PREFIX_CHARS = 4000
_DEFAULT_PREFIX_ANCHOR_TTL_SEC = 6 * 3600
_OFFICIAL_FORBIDDEN_STAGES = frozenset({
    "p1_audit", "p2_qc", "qc", "audit", "p1_continuity", "p2_continuity",
})
_DEPRECATED_PREFIXES = ("gemini-2.5", "gemini-2.0", "gemini-1.5", "gemini-1.0")
_VALID_THINKING_LEVELS = ("low", "medium", "high", "xhigh")
_VALID_THINKING_SUMMARIES = ("auto", "none")
_MIME_OVERRIDES = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".pdf": "application/pdf",
}


def _read_windows_user_env(name: str) -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg_key:
            val, _ = winreg.QueryValueEx(reg_key, name)
            if isinstance(val, str):
                return val.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def _resolve_api_key(api_key: str | None = None) -> tuple[str, str]:
    """Resolve official GEMINI_API_KEY strictly; never fall back to GEMINI_RELAY_API_KEY."""
    if api_key and api_key.strip():
        return api_key.strip(), "explicit"
    gemini_env = os.environ.get("GEMINI_API_KEY", "").strip()
    if gemini_env:
        return gemini_env, "GEMINI_API_KEY"
    gemini_reg = _read_windows_user_env("GEMINI_API_KEY")
    if gemini_reg:
        return gemini_reg, "GEMINI_API_KEY(registry)"
    google_env = os.environ.get("GOOGLE_API_KEY", "").strip()
    if google_env:
        return google_env, "GOOGLE_API_KEY"
    raise AdapterStopError(Code.AUTH_REQUIRED, "环境变量中未找到官方 GEMINI_API_KEY（仅用于视频拆分/代替 AI Studio）")


def _normalize_model(model_hint: str | None) -> str:
    raw = (model_hint or os.environ.get("EXT_COLLAB_GEMINI_API_MODEL") or DEFAULT_API_MODEL).strip()
    if raw.startswith("models/"):
        raw = raw.split("/", 1)[1]
    if not raw or not re.fullmatch(r"[A-Za-z0-9._-]+", raw):
        raise AdapterStopError(Code.MODEL_UNAVAILABLE, f"无效的 Gemini API 模型名：{model_hint!r}")
    lowered = raw.lower()
    if any(lowered.startswith(prefix) for prefix in _DEPRECATED_PREFIXES):
        raise AdapterStopError(
            Code.MODEL_UNAVAILABLE,
            f"模型 {raw} 属于已停用旧代模型，请改用 gemini-4-neon / gemini-4-hydrogen / gemini-3.5-flash-lite",
        )
    return raw


def _guess_mime(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[suffix]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _content_part_type(mime: str) -> str:
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("audio/"):
        return "audio"
    return "document"


def _validate_video_fps(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("video_fps 须为 1–4 范围内的数字或 None")
    fps = float(value)
    if not math.isfinite(fps) or not 1 <= fps <= 4:
        raise ValueError("video_fps 须为 1–4 范围内的数字或 None")
    return fps


def _validate_video_processing(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("static", "agentic"):
            return normalized
    raise ValueError("video_processing 须为 static、agentic 或 None")


def _validate_media_resolution(value: Any) -> str | None:
    if value is None:
        return None
    if value not in ("low", "medium", "high", "ultra_high"):
        raise ValueError("media_resolution 须为 low、medium、high、ultra_high 或 None")
    return value


def _validate_thinking_level(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        norm = value.strip().lower()
        if not norm:
            return None
        if norm in _VALID_THINKING_LEVELS:
            return norm
        if norm == "minimal":
            raise ValueError("thinking_level=minimal 不受 Gemini 4 支持，请使用 low、medium、high、xhigh 或 None")
    raise ValueError("thinking_level 须为 low、medium、high、xhigh 或 None")


def _validate_thinking_summaries(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return "auto" if value else "none"
    if isinstance(value, str):
        norm = value.strip().lower()
        if not norm:
            return None
        if norm in _VALID_THINKING_SUMMARIES:
            return norm
        if norm in ("1", "true", "yes", "on"):
            return "auto"
        if norm in ("0", "false", "no", "off"):
            return "none"
    raise ValueError("thinking_summaries 须为 auto、none 或 None")


def _extract_thought_summaries(interaction: Any) -> str:
    """Extract current-turn thought summary text from Gemini Interactions steps/outputs."""
    def _get(obj: Any, name: str) -> Any:
        if isinstance(obj, dict):
            return obj.get(name)
        return getattr(obj, name, None)

    def _collect_from_summary(summary: Any) -> list[str]:
        parts: list[str] = []
        if isinstance(summary, str) and summary.strip():
            parts.append(summary.strip())
        elif isinstance(summary, list):
            for item in summary:
                if isinstance(item, str) and item.strip():
                    parts.append(item.strip())
                    continue
                item_type = _get(item, "type")
                text = _get(item, "text")
                if (item_type in (None, "text")) and isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return parts

    chunks: list[str] = []
    steps = _get(interaction, "steps")
    if isinstance(steps, list) and steps:
        current_turn: list[Any] = []
        for step in reversed(steps):
            if _get(step, "type") == "user_input":
                break
            current_turn.append(step)
        current_turn.reverse()
        for step in current_turn:
            if _get(step, "type") != "thought":
                continue
            summary = _get(step, "summary")
            got = _collect_from_summary(summary)
            if not got:
                fallback = _get(step, "text")
                if isinstance(fallback, str) and fallback.strip():
                    got.append(fallback.strip())
            chunks.extend(got)
        if chunks:
            return "\n\n".join(chunks)

    outputs = _get(interaction, "outputs")
    if isinstance(outputs, list):
        for item in outputs:
            if _get(item, "type") != "thought":
                continue
            got = _collect_from_summary(_get(item, "summary"))
            if not got:
                fallback = _get(item, "text")
                if isinstance(fallback, str) and fallback.strip():
                    got.append(fallback.strip())
            chunks.extend(got)
    return "\n\n".join(chunks)


def _extract_usage(interaction: Any) -> dict[str, Any]:
    usage = getattr(interaction, "usage", None)
    if usage is None and isinstance(interaction, dict):
        usage = interaction.get("usage")
    if usage is None:
        return {}

    result: dict[str, Any] = {}
    for name in (
        "total_input_tokens",
        "total_cached_tokens",
        "total_output_tokens",
        "total_thought_tokens",
        "total_tool_use_tokens",
        "total_tokens",
    ):
        value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
        if value is None:
            value = 0
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = 0
        result[name] = max(0, value)
    inp = result["total_input_tokens"]
    cached = result["total_cached_tokens"]
    result["cache_hit_ratio"] = round(cached / inp, 4) if inp > 0 else 0.0
    out = result["total_output_tokens"]
    total = result["total_tokens"]
    thoughts_in_output = total > 0 and inp + out == total
    billed_output_tokens = out if thoughts_in_output else out + result["total_thought_tokens"]
    result["billed_output_tokens"] = billed_output_tokens
    result["thought_ratio"] = (
        round(result["total_thought_tokens"] / billed_output_tokens, 4)
        if billed_output_tokens > 0 else 0.0
    )
    return result


def _classify_api_error(exc: Exception) -> AdapterStopError:
    if isinstance(exc, AdapterStopError):
        return exc
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    text = str(exc)
    low = text.lower()
    if status == 401 or "api_key_invalid" in low or "invalid api key" in low or "unauthenticated" in low:
        return AdapterStopError(Code.AUTH_REQUIRED, "Gemini API 鉴权失败")
    if status == 403 or "permission_denied" in low or "permission denied" in low:
        return AdapterStopError(Code.PERMISSION_DENIED, "Gemini API 权限不足")
    if status == 429 or "too_many_requests" in low or "rate limit" in low or "resource_exhausted" in low:
        return AdapterStopError(Code.RATE_LIMITED, "Gemini API 触发速率或免费层额度限制")
    if status == 404 or "not_found" in low or "model not found" in low:
        return AdapterStopError(Code.MODEL_UNAVAILABLE, "Gemini API 模型不可用")
    if status == 503 or "service_unavailable" in low or "high demand" in low or "overloaded" in low:
        return AdapterStopError(Code.RATE_LIMITED, "Gemini API 服务暂时高负载（503）")
    if "timeout" in low or "timed out" in low:
        return AdapterStopError(Code.GENERATION_TIMEOUT, "Gemini API 请求超时")
    return AdapterStopError(Code.SUBMISSION_UNCERTAIN, f"Gemini API 调用失败（{type(exc).__name__}）")


def _is_transient_network_or_503(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    name = type(exc).__name__.lower()
    low = str(exc).lower()
    if status == 503 or "service_unavailable" in low or "high demand" in low:
        return True
    return any(tok in name or tok in low for tok in (
        "connecterror", "remoteprotocolerror", "unexpected_eof", "apiconnectionerror", "connection reset",
    ))


def _normalize_video_for_upload(src: Path, dst: Path) -> bool:
    """Create a temporary 0-based PTS faststart MP4 copy for Files API when the original clip fails server-side decoding."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    base_cmd = [
        ffmpeg, "-y", "-v", "error", "-i", str(src),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", "setpts=PTS-STARTPTS",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
    ]
    # Try with audio PTS reset first; if the clip has no audio stream, retry video-only.
    cmd_with_audio = [*base_cmd, "-af", "asetpts=PTS-STARTPTS", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(dst)]
    proc = subprocess.run(cmd_with_audio, capture_output=True, text=True, timeout=180, check=False)
    if proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
        return True
    cmd_video_only = [
        ffmpeg, "-y", "-v", "error", "-i", str(src),
        "-map", "0:v:0", "-an",
        "-vf", "setpts=PTS-STARTPTS",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(dst),
    ]
    proc2 = subprocess.run(cmd_video_only, capture_output=True, text=True, timeout=180, check=False)
    return proc2.returncode == 0 and dst.is_file() and dst.stat().st_size > 0


class GeminiApiAdapter(BaseAdapter):
    """Official google-genai Interactions + Files API adapter (Track A1)."""

    backend_id = "gemini_api"

    def __init__(
        self,
        model_hint: str | None = None,
        *,
        api_key: str | None = None,
        proxy_server: str | None = None,
        use_env_proxy: bool | None = None,
        client_factory: Any = None,
        max_503_retries: int = 2,
        sleep_fn: Any = time.sleep,
        video_fps: float | None = 2,
        media_resolution: str | None = "high",
        video_processing: str = "static",
        agentic_background: bool = True,
        emit_board_events: bool | None = None,
        thinking_level: str | None = None,
        thinking_summaries: str | None = None,
        use_prefix_anchor: bool | None = None,
        prefix_anchor_store: Path | str | None = None,
        prefix_anchor_ttl_sec: float = _DEFAULT_PREFIX_ANCHOR_TTL_SEC,
        min_anchor_prefix_chars: int = _MIN_ANCHOR_PREFIX_CHARS,
        service_tier: str = "standard",
        global_ledger_path: Path | str | None = None,
    ):
        self.model_hint = _normalize_model(model_hint)
        self._explicit_api_key = api_key
        self.proxy_server = (proxy_server or os.environ.get("EXT_COLLAB_API_PROXY") or "").strip() or None
        if use_env_proxy is None:
            self.use_env_proxy = os.environ.get("EXT_COLLAB_API_USE_ENV_PROXY", "").strip() in (
                "1", "true", "TRUE", "yes"
            )
        else:
            self.use_env_proxy = bool(use_env_proxy)
        self._client_factory = client_factory
        self._max_503_retries = max(0, int(max_503_retries))
        self._sleep = sleep_fn
        if service_tier not in ("standard", "flex"):
            raise ValueError(f"不支持的官方 Gemini 服务档位：{service_tier!r}")
        self.service_tier = service_tier
        self.global_ledger_path = global_ledger_path
        self.video_fps = _validate_video_fps(video_fps)
        self.media_resolution = _validate_media_resolution(media_resolution)
        self.video_processing = _validate_video_processing(video_processing) or "static"
        self.thinking_level = _validate_thinking_level(thinking_level)
        if thinking_summaries is None:
            env_sum = os.environ.get("EXT_COLLAB_GEMINI_API_THINKING_SUMMARIES", "").strip()
            self.thinking_summaries = _validate_thinking_summaries(env_sum) if env_sum else "auto"
        else:
            self.thinking_summaries = _validate_thinking_summaries(thinking_summaries)
        self.agentic_background = bool(agentic_background)
        _in_test = ("unittest" in sys.modules) or bool(os.environ.get("PYTEST_CURRENT_TEST"))
        self.emit_board_events = (
            (client_factory is None and not _in_test)
            if emit_board_events is None
            else bool(emit_board_events)
        )
        self.use_prefix_anchor = (client_factory is None) if use_prefix_anchor is None else bool(use_prefix_anchor)
        self._prefix_anchor_store = Path(prefix_anchor_store) if prefix_anchor_store else None
        self._prefix_anchor_ttl_sec = max(60.0, float(prefix_anchor_ttl_sec))
        self._min_anchor_prefix_chars = max(1, int(min_anchor_prefix_chars))
        self._prefix_anchors: dict[str, dict[str, Any]] = {}
        self._client: Any = None
        self._key_source: str | None = None
        self._key_fingerprint: str = ""
        self._uploaded_files: list[str] = []
        self.profile = f"gemini_api:{self.model_hint}"

    def _get_client(self, timeout_sec: float = 300.0):
        if self._client is not None:
            return self._client
        key, source = _resolve_api_key(self._explicit_api_key)
        self._key_source = source
        self._key_fingerprint = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
        if self._client_factory is not None:
            self._client = self._client_factory(key, timeout_sec)
            return self._client
        try:
            from google import genai
        except ImportError as exc:
            raise AdapterStopError(
                Code.DEPENDENCY_MISSING,
                "缺少 google-genai>=3.5.0，请在对应环境执行 pip install -U google-genai",
            ) from exc
        client_args: dict[str, Any] = {"trust_env": self.use_env_proxy}
        if self.proxy_server:
            client_args["proxy"] = self.proxy_server
        hop_timeout_ms = max(1000, int(timeout_sec * 1000))
        http_options = {
            "base_url": OFFICIAL_GEMINI_BASE_URL,
            "timeout": hop_timeout_ms,
            "retry_options": {"attempts": 1},
            "client_args": client_args,
        }
        with contextlib.redirect_stdout(sys.stderr):
            self._client = genai.Client(api_key=key, http_options=http_options)
        return self._client

    def close(self) -> None:
        client, self._client = self._client, None
        uploaded, self._uploaded_files = self._uploaded_files, []
        if client is not None:
            for file_name in uploaded:
                try:
                    client.files.delete(name=file_name)
                except Exception:
                    pass
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def _upload_attachments(
        self,
        client: Any,
        attachments: list[Path],
        timeout_sec: float,
        *,
        video_fps: float | None,
        media_resolution: str | None,
        video_processing: str = "static",
    ) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        deadline = time.monotonic() + float(timeout_sec)
        for idx, path in enumerate(attachments, start=1):
            if not path.is_file() or path.stat().st_size == 0:
                raise AdapterStopError(Code.UPLOAD_FAILED, f"附件不存在或为空：{path}")
            mime = _guess_mime(path)
            suffix = path.suffix.lower() if re.fullmatch(r"\.[A-Za-z0-9]{1,8}", path.suffix) else ""
            ascii_name = f"ext_att_{idx:02d}{suffix}"

            def _upload_and_wait(src_path: Path, src_mime: str, display_name: str):
                upload_attempt = 0
                while True:
                    if time.monotonic() >= deadline:
                        raise AdapterStopError(Code.UPLOAD_TIMEOUT, f"上传附件 {path.name} 超时")
                    try:
                        with src_path.open("rb") as fh:
                            u_obj = client.files.upload(
                                file=fh,
                                config={"mime_type": src_mime, "display_name": display_name},
                            )
                        break
                    except Exception as exc:
                        if _is_transient_network_or_503(exc) and upload_attempt < self._max_503_retries:
                            upload_attempt += 1
                            self._sleep(2.0 * upload_attempt)
                            continue
                        stop = _classify_api_error(exc)
                        if stop.code in (Code.AUTH_REQUIRED, Code.RATE_LIMITED, Code.PERMISSION_DENIED):
                            raise stop from exc
                        raise AdapterStopError(
                            Code.UPLOAD_FAILED,
                            f"上传附件 {path.name} 失败（{type(exc).__name__}）",
                        ) from exc
                f_name = getattr(u_obj, "name", None)
                if f_name:
                    self._uploaded_files.append(f_name)
                while True:
                    state_obj = getattr(u_obj, "state", None)
                    state_name = getattr(state_obj, "name", state_obj)
                    if state_name in ("ACTIVE", None):
                        return u_obj, True
                    if state_name == "FAILED":
                        return u_obj, False
                    if time.monotonic() >= deadline:
                        raise AdapterStopError(Code.UPLOAD_TIMEOUT, f"等待附件 {path.name} 处理就绪超时")
                    self._sleep(2.0)
                    try:
                        u_obj = client.files.get(name=f_name)
                    except Exception as exc:
                        raise _classify_api_error(exc) from exc

            uploaded, ok = _upload_and_wait(path, mime, ascii_name)
            if not ok and mime.startswith("video/"):
                # Original clip stayed untouched on disk; retry once with a temp 0-based PTS normalized MP4 copy.
                with tempfile.TemporaryDirectory(prefix="ext_norm_vid_") as td:
                    norm_path = Path(td) / f"norm_{idx:02d}.mp4"
                    if _normalize_video_for_upload(path, norm_path):
                        uploaded, ok = _upload_and_wait(norm_path, "video/mp4", f"ext_att_{idx:02d}_norm.mp4")
            if not ok:
                err_detail = getattr(uploaded, "error", None)
                detail_msg = f"（{err_detail}）" if err_detail else ""
                raise AdapterStopError(Code.UPLOAD_FAILED, f"云端处理附件 {path.name} 失败{detail_msg}")
            uri = getattr(uploaded, "uri", None)
            real_mime = getattr(uploaded, "mime_type", None) or mime
            if not uri:
                raise AdapterStopError(Code.UPLOAD_FAILED, f"附件 {path.name} 未返回有效文件 URI")
            part_type = _content_part_type(real_mime)
            part = {"type": part_type, "uri": uri, "mime_type": real_mime}
            if media_resolution and part_type != "audio":
                part["resolution"] = media_resolution
            if part_type == "video":
                if video_processing == "agentic":
                    part["processing"] = "agentic"
                elif video_fps is not None:
                    part["processing"] = {"type": "static", "fps": video_fps}
            parts.append({"type": "text", "text": f"[Attached file {idx}: {path.name}]"})
            parts.append(part)
        return parts

    def _create_interaction(self, client: Any, *, episode: str = "", **kwargs: Any) -> Any:
        if self.service_tier == "flex":
            kwargs["service_tier"] = "flex"
        retries = 0
        while True:
            check_official_gemini_budget(episode=episode, ledger_path=self.global_ledger_path)
            try:
                return client.interactions.create(**kwargs)
            except Exception as exc:
                status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
                text = str(exc).lower()
                fast_fail_status = status in (400, 401, 403, 404, "400", "401", "403", "404")
                retryable_status = status in (429, 503, "429", "503")
                retryable_message = status is None and any(token in text for token in (
                    "429", "too_many_requests", "rate limit", "resource_exhausted",
                    "503 unavailable", "service_unavailable", "high demand",
                ))
                if not fast_fail_status and (retryable_status or retryable_message) and retries < self._max_503_retries:
                    retries += 1
                    self._sleep(2.0 ** (retries - 1))
                    continue
                raise _classify_api_error(exc) from exc

    def _poll_interaction(self, client: Any, inter_id: str, *, started_at: float, timeout_sec: float) -> Any:
        deadline = started_at + float(timeout_sec)
        max_poll_retries = max(3, self._max_503_retries + 2)
        while True:
            if time.monotonic() >= deadline:
                raise AdapterStopError(Code.GENERATION_TIMEOUT, "官方 Gemini API 后台交互轮询超时")
            self._sleep(5.0)
            if time.monotonic() >= deadline:
                raise AdapterStopError(Code.GENERATION_TIMEOUT, "官方 Gemini API 后台交互轮询超时")
            poll_attempt = 0
            while True:
                try:
                    interaction = client.interactions.get(id=inter_id)
                    break
                except Exception as exc:
                    if _is_transient_network_or_503(exc) and poll_attempt < max_poll_retries:
                        poll_attempt += 1
                        self._sleep(2.0 * poll_attempt)
                        continue
                    raise _classify_api_error(exc) from exc
            status = getattr(interaction, "status", None)
            if status is None and isinstance(interaction, dict):
                status = interaction.get("status")
            if status not in ("in_progress", "queued"):
                return interaction

    def resume(self, req, session, marker):
        if session.backend_id != self.backend_id or session.url.startswith("pending:"):
            raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "API 已尝试提交但未获得交互 ID，不能自动重发")
        started_at = time.monotonic()
        client = self._get_client(timeout_sec=req.timeout_sec)
        try:
            interaction = client.interactions.get(id=session.url)
        except Exception as exc:
            raise _classify_api_error(exc) from exc
        status = getattr(interaction, "status", None)
        if status is None and isinstance(interaction, dict):
            status = interaction.get("status")
        if status in ("in_progress", "queued"):
            interaction = self._poll_interaction(
                client, session.url, started_at=started_at, timeout_sec=float(req.timeout_sec),
            )
        return self._response(req, interaction, session, new_run_id(), started_at=started_at)

    def doctor(self) -> dict[str, Any]:
        try:
            client = self._get_client(timeout_sec=30.0)
            model_info = client.models.get(model=self.model_hint)
            return {
                "passed": True,
                "backend": self.backend_id,
                "model": self.model_hint,
                "resolved_model": getattr(model_info, "name", self.model_hint),
                "api_key_source": self._key_source,
                "base_url": OFFICIAL_GEMINI_BASE_URL,
                "role_boundary": "video_split_only_replace_aistudio",
                "supports_video_fps_and_resolution": True,
                "supports_agentic_video": True,
                "supports_prefix_cache": True,
                "video_fps_range": [1, 4],
                "video_processing": self.video_processing,
                "thinking_level": self.thinking_level or "default(high)",
                "supported_thinking_levels": list(_VALID_THINKING_LEVELS),
                "use_env_proxy": self.use_env_proxy,
                "proxy_configured": bool(self.proxy_server),
            }
        except Exception as exc:
            raise _classify_api_error(exc) from exc
        finally:
            self.close()

    def run(self, req: AdapterRequest, session: SessionHandle | None = None) -> AdapterResponse:
        if session is not None:
            raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "新建交互不支持传入已有会话")
        return self._execute(req)

    def follow_up(self, session: SessionHandle, correction_prompt: str, req: AdapterRequest) -> AdapterResponse:
        if session.backend_id != self.backend_id or not session.url:
            raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "无效的 Gemini API 会话句柄")
        if session.corrections:
            raise AdapterStopError(Code.USER_CANCELLED, "同一会话的修正机会已经使用")
        return self._execute(req, session=session, correction=correction_prompt)

    def _prefix_anchor_key(
        self,
        *,
        model: str,
        thinking_level: str | None,
        use_background: bool,
        cache_prefix: str,
    ) -> str:
        prefix_hash = hashlib.sha256(cache_prefix.encode("utf-8")).hexdigest()[:24]
        key_tag = self._key_fingerprint or "default"
        return f"{key_tag}|{model}|{thinking_level or 'default'}|{int(bool(use_background))}|{prefix_hash}"

    def _load_prefix_anchor(self, anchor_key: str) -> str | None:
        now = time.time()
        entry = self._prefix_anchors.get(anchor_key)
        if not isinstance(entry, dict) and self._prefix_anchor_store is not None:
            stored = read_json(self._prefix_anchor_store, {})
            if isinstance(stored, dict):
                cand = stored.get(anchor_key)
                if isinstance(cand, dict):
                    entry = cand
                    self._prefix_anchors[anchor_key] = cand
        if not isinstance(entry, dict):
            return None
        anchor_id = entry.get("id")
        created_at = entry.get("created_at")
        if (
            isinstance(anchor_id, str)
            and anchor_id.strip()
            and isinstance(created_at, (int, float))
            and (now - float(created_at)) < self._prefix_anchor_ttl_sec
        ):
            return anchor_id.strip()
        self._prefix_anchors.pop(anchor_key, None)
        return None

    def _save_prefix_anchor(self, anchor_key: str, anchor_id: str, *, model: str, thinking_level: str | None, use_background: bool) -> None:
        record = {
            "id": anchor_id,
            "created_at": time.time(),
            "model": model,
            "thinking_level": thinking_level or "default",
            "background": bool(use_background),
        }
        self._prefix_anchors[anchor_key] = record
        if self._prefix_anchor_store is not None:
            try:
                stored = read_json(self._prefix_anchor_store, {})
                if not isinstance(stored, dict):
                    stored = {}
                now = time.time()
                cleaned = {
                    k: v
                    for k, v in stored.items()
                    if isinstance(v, dict)
                    and isinstance(v.get("created_at"), (int, float))
                    and (now - float(v["created_at"])) < self._prefix_anchor_ttl_sec
                }
                cleaned[anchor_key] = record
                write_json_atomic(self._prefix_anchor_store, cleaned)
            except Exception:
                pass

    def _invalidate_prefix_anchor(self, anchor_key: str) -> None:
        self._prefix_anchors.pop(anchor_key, None)
        if self._prefix_anchor_store is not None:
            try:
                stored = read_json(self._prefix_anchor_store, {})
                if isinstance(stored, dict) and anchor_key in stored:
                    stored.pop(anchor_key, None)
                    write_json_atomic(self._prefix_anchor_store, stored)
            except Exception:
                pass

    def _ensure_prefix_anchor(
        self,
        client: Any,
        *,
        model: str,
        thinking_level: str | None,
        use_background: bool,
        cache_prefix: str,
        timeout_sec: float,
        episode: str = "",
        stage: str = "",
        project: str = "",
    ) -> tuple[str | None, str]:
        """Create or reuse a lightweight episode prefix anchor so parallel scene branches share KV cache affinity."""
        anchor_key = self._prefix_anchor_key(
            model=model,
            thinking_level=thinking_level,
            use_background=use_background,
            cache_prefix=cache_prefix,
        )
        existing = self._load_prefix_anchor(anchor_key)
        if existing:
            return existing, anchor_key
        started_at = time.monotonic()
        gen_cfg: dict[str, Any] = {"max_output_tokens": 2048}
        if thinking_level is not None:
            gen_cfg["thinking_level"] = thinking_level
        anchor_kwargs: dict[str, Any] = {
            "model": model,
            "store": True,
            "system_instruction": cache_prefix,
            "input": "Episode shared prefix loaded for parallel scene branching. Do not summarize. Reply ONLY READY.",
            "generation_config": gen_cfg,
        }
        if use_background:
            anchor_kwargs["background"] = True
        try:
            inter = self._create_interaction(client, episode=episode, **anchor_kwargs)
            inter_id = getattr(inter, "id", None)
            if inter_id is None and isinstance(inter, dict):
                inter_id = inter.get("id")
            if not isinstance(inter_id, str) or not inter_id.strip():
                return None, anchor_key
            status = getattr(inter, "status", None)
            if status is None and isinstance(inter, dict):
                status = inter.get("status")
            if use_background and status in ("in_progress", "queued"):
                inter = self._poll_interaction(
                    client, inter_id, started_at=started_at, timeout_sec=min(float(timeout_sec), 300.0),
                )
                status = getattr(inter, "status", None)
                if status is None and isinstance(inter, dict):
                    status = inter.get("status")
            if status not in (None, "completed", "succeeded"):
                return None, anchor_key
        except OfficialGeminiBudgetExceededError:
            raise
        except AdapterStopError as exc:
            if exc.code in (Code.AUTH_REQUIRED, Code.PERMISSION_DENIED, Code.MODEL_UNAVAILABLE):
                raise
            return None, anchor_key
        except Exception:
            return None, anchor_key
        append_official_gemini_usage(
            caller="gemini_api_adapter", model=model, usage=_extract_usage(inter),
            stage=stage, tag="prefix_anchor", project=project, episode=episode,
            service_tier=self.service_tier, elapsed_sec=time.monotonic() - started_at,
            interaction_id=inter_id, ledger_path=self.global_ledger_path,
        )
        self._save_prefix_anchor(
            anchor_key,
            inter_id.strip(),
            model=model,
            thinking_level=thinking_level,
            use_background=use_background,
        )
        return inter_id.strip(), anchor_key

    def _emit_board_status(
        self,
        *,
        req: AdapterRequest,
        model: str,
        status: str,
        run_id: str,
        started_at: float | None = None,
        task: str = "",
        output_preview: str = "",
        tokens: dict[str, Any] | None = None,
    ) -> None:
        if not self.emit_board_events:
            return
        try:
            from ext_collab.agent_board import append_board_event

            req_stage = str(getattr(req, "stage", "") or "").strip().lower() or None
            req_meta = getattr(req, "metadata", None) or {}
            req_episode = str(req_meta.get("episode") or "").strip() or None
            duration_ms = int(max(0.0, (time.monotonic() - started_at) * 1000)) if started_at else 0
            append_board_event(
                worker="gemini_official",
                episode=req_episode,
                model=model,
                title=f"官方视频拆片 · {req.task_id}",
                task=task,
                stage=req_stage,
                status=status,
                run_id=run_id,
                duration_ms=duration_ms,
                tokens=tokens,
                output_preview=output_preview,
            )
        except Exception:
            pass

    def _execute(self, req, *, session=None, correction=None):
        started_at = time.monotonic()
        stage_norm = str(getattr(req, "stage", "") or "").strip().lower()
        if stage_norm in _OFFICIAL_FORBIDDEN_STAGES:
            raise AdapterStopError(
                Code.PERMISSION_DENIED,
                "官方 Gemini API（GEMINI_API_KEY）当前仅用作视频拆分与看片写词（代替 AI Studio），"
                "审图与其他非视频任务请使用 GPT API（openai_api，gpt-6.3-astra）",
            )
        run_id = new_run_id()
        model = session.model if session and session.model else _normalize_model(req.model_hint or self.model_hint)
        metadata = getattr(req, "metadata", {}) or {}
        episode = str(metadata.get("episode") or "").strip()
        project = str(metadata.get("project") or "").strip()
        check_official_gemini_budget(episode=episode, ledger_path=self.global_ledger_path)
        thinking_level = _validate_thinking_level(metadata.get("thinking_level", self.thinking_level))
        video_processing = self.video_processing
        video_fps = self.video_fps
        if session is None:
            video_fps = _validate_video_fps(metadata.get("video_fps", self.video_fps))
            media_resolution = _validate_media_resolution(
                metadata.get("media_resolution", self.media_resolution)
            )
            video_processing = _validate_video_processing(
                metadata.get("video_processing", self.video_processing)
            ) or "static"
        else:
            media_resolution = self.media_resolution
        mode_desc = f"mode=static fps={video_fps}" if video_processing == "static" else "mode=agentic"
        action_desc = "同会话修正" if session is not None else f"附件 {len(req.attachments)} 项"
        task_desc = f"{action_desc} · {mode_desc} · think={thinking_level or 'default'}"
        self._emit_board_status(
            req=req,
            model=model,
            status="running",
            run_id=run_id,
            task=task_desc,
        )
        try:
            client = self._get_client(timeout_sec=float(req.timeout_sec))
            cache_prefix = metadata.get("cache_prefix_text")
            has_cache_prefix = isinstance(cache_prefix, str) and bool(cache_prefix.strip())
            anchor_id: str | None = None
            anchor_key: str | None = None
            use_background = False
            if session is None:
                inputs = self._upload_attachments(
                    client,
                    list(req.attachments),
                    req.timeout_sec,
                    video_fps=video_fps,
                    media_resolution=media_resolution,
                    video_processing=video_processing,
                )
                dynamic_prompt = metadata.get("dynamic_prompt_text")
                kwargs: dict[str, Any] = {}
                has_video = any(part.get("type") == "video" for part in inputs if isinstance(part, dict))
                use_background = bool(self.agentic_background and has_video)
                if has_cache_prefix:
                    kwargs["system_instruction"] = cache_prefix
                    trailing_prompt = (
                        dynamic_prompt
                        if isinstance(dynamic_prompt, str) and dynamic_prompt.strip()
                        else req.prompt_text
                    )
                    if self.use_prefix_anchor and len(cache_prefix) >= self._min_anchor_prefix_chars:
                        anchor_id, anchor_key = self._ensure_prefix_anchor(
                            client,
                            model=model,
                            thinking_level=thinking_level,
                            use_background=use_background,
                            cache_prefix=cache_prefix,
                            timeout_sec=float(req.timeout_sec),
                            episode=episode,
                            stage=stage_norm,
                            project=project,
                        )
                        if anchor_id:
                            kwargs["previous_interaction_id"] = anchor_id
                else:
                    trailing_prompt = req.prompt_text
                inputs.append({"type": "text", "text": trailing_prompt})
                kwargs["input"] = inputs
            else:
                kwargs = {"previous_interaction_id": session.url, "input": correction or req.prompt_text}
                if has_cache_prefix:
                    kwargs["system_instruction"] = cache_prefix
                use_background = bool(self.agentic_background)
            gen_cfg: dict[str, Any] = {}
            if thinking_level is not None:
                gen_cfg["thinking_level"] = thinking_level
            resolved_summaries = _validate_thinking_summaries(
                metadata.get("thinking_summaries", self.thinking_summaries)
            )
            if resolved_summaries is not None:
                gen_cfg["thinking_summaries"] = resolved_summaries
            if gen_cfg:
                kwargs["generation_config"] = gen_cfg
            if use_background:
                kwargs["background"] = True
            final = SessionHandle(
                self.backend_id,
                f"pending:{run_id}",
                (session.user_count + 1) if session else 1,
                (session.answer_count + 1) if session else 1,
                model,
                int(session is not None),
            )
            if req.on_submission:
                check_official_gemini_budget(episode=episode, ledger_path=self.global_ledger_path)
                req.on_submission({"session": vars(final), "marker": run_id})
            try:
                interaction = self._create_interaction(client, episode=episode, model=model, store=True, **kwargs)
            except AdapterStopError as exc:
                if session is None and anchor_id and anchor_key:
                    orig = exc.__cause__
                    orig_status = getattr(orig, "status_code", None) or getattr(orig, "code", None)
                    orig_text = str(orig or exc).lower()
                    stale_anchor = (
                        orig_status in (400, 404, "400", "404")
                        and (
                            "previous_interaction" in orig_text
                            or "interaction" in orig_text
                            or orig_status in (400, "400")
                        )
                    )
                    if stale_anchor:
                        self._invalidate_prefix_anchor(anchor_key)
                        anchor_id = None
                        retry_kwargs = dict(kwargs)
                        retry_kwargs.pop("previous_interaction_id", None)
                        rebuilt_id, _ = self._ensure_prefix_anchor(
                            client,
                            model=model,
                            thinking_level=thinking_level,
                            use_background=use_background,
                            cache_prefix=cache_prefix,
                            timeout_sec=float(req.timeout_sec),
                            episode=episode,
                            stage=stage_norm,
                            project=project,
                        )
                        if rebuilt_id:
                            anchor_id = rebuilt_id
                            retry_kwargs["previous_interaction_id"] = rebuilt_id
                        interaction = self._create_interaction(
                            client, episode=episode, model=model, store=True, **retry_kwargs,
                        )
                    else:
                        raise
                else:
                    raise
            inter_id = getattr(interaction, "id", None)
            if inter_id is None and isinstance(interaction, dict):
                inter_id = interaction.get("id")
            if not isinstance(inter_id, str) or not inter_id:
                raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "Gemini API 未返回可核验的交互 ID")
            final = replace(final, url=inter_id)
            if req.on_submission:
                req.on_submission({"session": vars(final), "marker": run_id})
            status = getattr(interaction, "status", None)
            if status is None and isinstance(interaction, dict):
                status = interaction.get("status")
            if use_background and status in ("in_progress", "queued"):
                interaction = self._poll_interaction(
                    client, inter_id, started_at=started_at, timeout_sec=float(req.timeout_sec),
                )
            return self._response(req, interaction, final, run_id, started_at=started_at, prefix_anchor_id=anchor_id)
        except Exception as exc:
            err_msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
            self._emit_board_status(
                req=req,
                model=model,
                status="error",
                run_id=run_id,
                started_at=started_at,
                task=task_desc,
                output_preview=str(err_msg),
            )
            raise

    def _response(self, req, interaction, final, run_id, started_at=None, prefix_anchor_id=None):
        status = getattr(interaction, "status", None)
        if status is None and isinstance(interaction, dict):
            status = interaction.get("status")
        if status not in (None, "completed", "succeeded"):
            raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "Gemini API 未确认交互已完成")
        raw_text = getattr(interaction, "output_text", None)
        if raw_text is None and isinstance(interaction, dict):
            raw_text = interaction.get("output_text")
        raw_text = (raw_text or "").strip()
        metadata = getattr(req, "metadata", {}) or {}
        thinking_level = _validate_thinking_level(metadata.get("thinking_level", self.thinking_level))
        processing = _validate_video_processing(metadata.get("video_processing", self.video_processing)) or "static"
        fps = _validate_video_fps(metadata.get("video_fps", self.video_fps))
        cache_prefix = metadata.get("cache_prefix_text")
        usage = _extract_usage(interaction)
        media_resolution = _validate_media_resolution(metadata.get("media_resolution", self.media_resolution))
        append_official_gemini_usage(
            caller="gemini_api_adapter", model=final.model, usage=usage,
            stage=str(getattr(req, "stage", "") or ""),
            tag=str(getattr(req, "task_id", "") or ""),
            project=str(metadata.get("project") or "").strip(),
            episode=str(metadata.get("episode") or "").strip(),
            service_tier=self.service_tier, resolution=media_resolution or "",
            fps=fps if processing == "static" else None,
            elapsed_sec=max(0.0, time.monotonic() - started_at) if started_at is not None else 0.0,
            interaction_id=final.url, ledger_path=self.global_ledger_path,
        )
        artifacts: dict[str, Any] = {
            "interaction_id": final.url,
            "video_processing": processing,
            "cache_prefix_chars": len(cache_prefix) if isinstance(cache_prefix, str) else 0,
        }
        if prefix_anchor_id:
            artifacts["prefix_anchor_id"] = prefix_anchor_id
        if thinking_level is not None:
            artifacts["thinking_level"] = thinking_level
        if processing == "static":
            artifacts["video_fps"] = fps
        if usage:
            artifacts["usage"] = usage
        if req.debug_dir is not None:
            raw_path = req.debug_dir.parent / "replies" / f"{run_id}.txt"
            write_text_atomic(raw_path, raw_text)
            artifacts["raw_reply"] = str(raw_path)
        thought_text = _extract_thought_summaries(interaction)
        if thought_text:
            artifacts["thought_summary_chars"] = len(thought_text)
            thought_file = write_thought_summary_sidecar(
                req,
                backend_id=self.backend_id,
                model=final.model,
                run_id=run_id,
                thinking_level=thinking_level,
                thought_text=thought_text,
            )
            if thought_file:
                artifacts["thought_summary_file"] = thought_file
        try:
            blocks = extract_json_blocks(raw_text, req.expected_json_blocks)
        except AdapterStopError as exc:
            exc.session = final
            raise
        if self.emit_board_events:
            try:
                from ext_collab.agent_board import append_board_event

                total = sum(
                    usage.get(key, 0)
                    for key in ("total_input_tokens", "total_output_tokens", "total_thought_tokens", "total_tool_use_tokens")
                )
                req_stage = str(getattr(req, "stage", "") or "").strip().lower() or None
                mode_desc = f"mode=static fps={fps}" if processing == "static" else "mode=agentic"
                inp_toks = usage.get("total_input_tokens", 0)
                out_toks = usage.get("total_output_tokens", 0)
                thought_toks = usage.get("total_thought_tokens", 0)
                billed_out_toks = usage.get("billed_output_tokens", 0)
                cached_toks = usage.get("total_cached_tokens", 0)
                req_episode = str(metadata.get("episode") or "").strip() or None
                append_board_event(
                    worker="gemini_official",
                    episode=req_episode,
                    model=final.model,
                    title=f"官方视频拆片 · {req.task_id}",
                    task=f"{mode_desc} · think={thinking_level or 'default'}",
                    stage=req_stage,
                    status="done",
                    run_id=run_id,
                    duration_ms=int(max(0.0, (time.monotonic() - started_at) * 1000)) if started_at else 0,
                    tokens={
                        "prompt": inp_toks,
                        "completion": out_toks,
                        "input": inp_toks,
                        "output": out_toks,
                        "thought": thought_toks,
                        "billed_output": billed_out_toks,
                        "total": total,
                        "cached": cached_toks,
                        "cache_hit_ratio": usage.get("cache_hit_ratio", 0.0),
                        "thought_ratio": usage.get("thought_ratio", 0.0),
                        "thinking_level": thinking_level or "default",
                        "video_processing": processing,
                        "video_fps": fps if processing == "static" else None,
                        "task_id": str(getattr(req, "task_id", "") or ""),
                        "prefix_anchor": bool(prefix_anchor_id),
                        "is_followup": bool(final.corrections),
                    },
                    output_preview=(
                        f"{mode_desc} think={thinking_level or 'default'} "
                        f"cache={usage.get('cache_hit_ratio', 0.0) * 100:.1f}% ({cached_toks}/{inp_toks}) "
                        f"thought={usage.get('thought_ratio', 0.0) * 100:.1f}% ({thought_toks}/{billed_out_toks})"
                    ),
                )
            except Exception:
                pass
        return AdapterResponse(raw_text, blocks, self.backend_id, run_id, artifacts, final, final.model)
