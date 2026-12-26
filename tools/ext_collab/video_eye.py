#!/usr/bin/env python3
"""Official Gemini 4 Native Video Engine (Interactions + Files API) for 0agy & MCP.

Shared core for:
- CLI batch pipelines (`ext_bridge.py` / `historical_9x16.py`)
- Thin zero-dependency STDIO MCP shell (`tools/gemini_video_mcp/server.py`)

Hard Redlines Enforced:
1. Official `GEMINI_API_KEY` only (never `GEMINI_RELAY_API_KEY`); HTTP client locked to
   `https://generativelanguage.googleapis.com` to avoid global `GOOGLE_GEMINI_BASE_URL` pollution.
2. Pure Gemini 4 fleet (V2 LOCKED):
   - L1, L2 & L3 all locked to `gemini-4-neon` (`thinking_level="high"`, `low` strictly blocked),
     leveraging Flex 50% off + 95% Implicit Cache via single full-episode L1 root (`2.5 FPS`,
     `high` resolution, `store=True`) and star-topology `previous_interaction_id` scene chaining
     + tail-appended 5.5-6.0 FPS high-motion patches.
   - L4-2 dynamic split-screen QC (optional on-demand) locked to `gemini-4-hydrogen` with mandatory
     `resolution="high"` + `thinking_level="medium"`.
   - Retired `gemini-2.5*`/`2.0*`/`1.5*`/`3.8*`/`3.5*` are hard-blocked.
3. Three Quality Guardrails:
   - Guardrail 1: L1/L2/L3 use `["frames", "audio"]`. L4-2 uses `["frames"]`.
   - Guardrail 2 (`L4-2 resolution`): L4 / L4-2 split-screen QC HARD-ENFORCES `resolution="high"`
     (280 tok/frame); passing `low` or `medium` raises `VideoEyeGuardrailError`.
   - Guardrail 3 (Dynamic FPS): Supports `0.25–12.0` FPS (L3 default 2.5 FPS, OpenCV high-motion /
     explosion flicker auto-boosted to 5.0–6.0 FPS).
4. Zero stdout leakage: all SDK init and diagnostic logs go to `sys.stderr` (STDIO MCP safe).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .official_gemini_ledger import (
    OfficialGeminiBudgetExceededError,
    append_official_gemini_usage,
    check_official_gemini_budget,
    MODEL_PRICING_PER_1M,
    estimate_usage_cost_usd,
)

OFFICIAL_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_L1_L2_MODEL = "gemini-4-neon"
DEFAULT_L3_MODEL = "gemini-4-neon"
DEFAULT_L4_MODEL = "gemini-4-hydrogen"
DEFAULT_L3_L4_MODEL = "gemini-4-hydrogen"  # Legacy alias for L4-2 callers
DEFAULT_THINKING_BY_STAGE: dict[str, str] = {
    "L1": "high",
    "L2": "high",
    "L3": "high",
    "PATCH": "high",
    "L4": "medium",
    "L4-2": "medium",
    "L4_QC": "medium",
    "QC": "medium",
}
FLEX_MIN_TIMEOUT_SEC = 900.0  # Flex inference can take 1-10+ min; floor at 15 min to avoid premature timeout

_BLOCKED_MODEL_PREFIXES = (
    "gemini-2.5",
    "gemini-2.0",
    "gemini-1.5",
    "gemini-1.0",
    "gemini-3.8",
    "gemini-3.5",
)
_VALID_RESOLUTIONS = ("low", "medium", "high", "ultra_high")
_VALID_THINKING_LEVELS = ("low", "medium", "high", "xhigh")
_VALID_CONTENT_LAYERS = ("frames", "audio", "transcript")
_L4_STAGES = frozenset({"L4", "L4-2", "L4_QC", "QC"})

_MIME_OVERRIDES = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/avi",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpg",
}

MAX_FILE_BYTES_WARN = 2 * 1024 * 1024 * 1024  # 2 GiB
DEFAULT_REUSE_MAX_AGE_HOURS = 44.0  # Auto-renew before 48h Gemini Files API expiry


class VideoEyeError(RuntimeError):
    """Base error for VideoEye operations."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class VideoEyeGuardrailError(VideoEyeError):
    """Raised when a mandatory quality/model/channel guardrail is violated."""

    def __init__(self, message: str) -> None:
        super().__init__("GUARDRAIL_VIOLATION", message)


def _log(msg: str) -> None:
    sys.stderr.write(f"[video_eye] {msg}\n")
    sys.stderr.flush()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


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


def resolve_official_api_key(explicit_key: str | None = None) -> tuple[str, str]:
    """Strictly resolve official GEMINI_API_KEY; never fall back to GEMINI_RELAY_API_KEY."""
    if explicit_key and explicit_key.strip():
        return explicit_key.strip(), "explicit"
    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val, env_name
        reg_val = _read_windows_user_env(env_name)
        if reg_val:
            return reg_val, f"{env_name}(registry)"
    raise VideoEyeError(
        "AUTH_REQUIRED",
        "未找到官方 GEMINI_API_KEY（已禁止回退已弃用的 GEMINI_RELAY_API_KEY）",
    )


def normalize_model(model_hint: str | None, *, stage: str = "L3") -> str:
    stage_u = (stage or "L3").strip().upper()
    if stage_u in _L4_STAGES:
        default_model = DEFAULT_L4_MODEL
    elif stage_u == "L3":
        default_model = DEFAULT_L3_MODEL
    else:
        default_model = DEFAULT_L1_L2_MODEL
    raw = (model_hint or default_model).strip()
    if raw.startswith("models/"):
        raw = raw.split("/", 1)[1]
    if not raw or not re.fullmatch(r"[A-Za-z0-9._-]+", raw):
        raise VideoEyeGuardrailError(f"无效的官方 Gemini 模型名：{model_hint!r}")
    low = raw.lower()
    if any(low.startswith(prefix) for prefix in _BLOCKED_MODEL_PREFIXES):
        raise VideoEyeGuardrailError(
            f"模型 {raw!r} 已弃用/淘汰；本管线已升级为纯 Gemini 4 梯队，请使用 gemini-4-hydrogen 或 gemini-4-neon"
        )
    return raw


def normalize_offset(value: str | int | float | None) -> str | None:
    """Convert seconds or HH:MM:SS(.ms) / MM:SS(.ms) into Protobuf Duration string like '12.400s'."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"非法时间偏移值：{value!r}")
    if isinstance(value, (int, float)):
        sec = float(value)
        if not math.isfinite(sec) or sec < 0:
            raise ValueError(f"时间偏移必须为非负有限数：{value!r}")
        return f"{sec:.3f}s"
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?s?", text, re.IGNORECASE):
        sec = float(text.rstrip("sS"))
        return f"{sec:.3f}s"
    parts = text.split(":")
    if len(parts) == 2:
        m, s = float(parts[0]), float(parts[1])
        sec = m * 60.0 + s
        if sec < 0:
            raise ValueError(f"非法时间偏移：{value!r}")
        return f"{sec:.3f}s"
    if len(parts) == 3:
        h, m, s = float(parts[0]), float(parts[1]), float(parts[2])
        sec = h * 3600.0 + m * 60.0 + s
        if sec < 0:
            raise ValueError(f"非法时间偏移：{value!r}")
        return f"{sec:.3f}s"
    raise ValueError(f"无法解析时间偏移格式：{value!r}（支持秒数、'12.4s' 或 'MM:SS.ms'）")


def _offset_to_seconds(duration_str: str | None) -> float | None:
    if not duration_str:
        return None
    return float(duration_str.rstrip("sS"))


def _validate_stage_guardrails(
    *,
    stage: str,
    model: str | None = None,
    fps: float | None = None,
    resolution: str | None = None,
    content_layers: list[str] | tuple[str, ...] | None = None,
    has_dialogue: bool = True,
    thinking_level: str | None = None,
) -> dict[str, Any]:
    """Validate and resolve stage defaults + 3 mandatory quality guardrails."""
    stage_u = (stage or "L3").strip().upper()
    resolved_model = normalize_model(model, stage=stage_u)

    # Guardrail 2: L4 / L4-2 MUST enforce resolution="high"
    if stage_u in _L4_STAGES:
        if resolution is not None and resolution != "high":
            raise VideoEyeGuardrailError(
                f"阶段 {stage_u}（左右分屏动态精检）强制要求 resolution='high'（280 tok/帧），"
                f"禁止传入 {resolution!r}（low/medium 仅 70 tok/帧会导致跑脸与贴纸漏检）"
            )
        resolved_resolution = "high"
    else:
        resolved_resolution = resolution or ("high" if stage_u in {"L1", "L2", "L3"} else "low")
        if resolved_resolution not in _VALID_RESOLUTIONS:
            raise VideoEyeGuardrailError(f"无效分辨率 {resolved_resolution!r}，可选 {_VALID_RESOLUTIONS}")

    # Production keeps source audio; visual AB comparison excludes it.
    required_layers = (
        ["frames", "audio"] if stage_u in {"L1", "L2", "L3"}
        else ["frames"] if stage_u in _L4_STAGES
        else None
    )
    if content_layers is not None:
        layers = [str(x).strip().lower() for x in content_layers if str(x).strip()]
        if not layers or any(x not in _VALID_CONTENT_LAYERS for x in layers):
            raise VideoEyeGuardrailError(f"无效 content_layers={content_layers!r}，可选 {_VALID_CONTENT_LAYERS}")
        if required_layers is not None and set(layers) != set(required_layers):
            raise VideoEyeGuardrailError(f"阶段 {stage_u} 的 content_layers 必须为 {required_layers}")
        resolved_layers = required_layers or layers
    else:
        resolved_layers = required_layers or (["frames", "audio"] if has_dialogue else ["frames"])

    # Guardrail 3: Dynamic FPS defaults & bounds
    if fps is None:
        default_fps_map = {"L1": 2.5, "L2": 2.5, "L3": 2.5, "L4": 3.0, "L4-2": 3.0, "QC": 3.0}
        resolved_fps = default_fps_map.get(stage_u, 2.5)
    else:
        resolved_fps = float(fps)
    if not math.isfinite(resolved_fps) or not (0.2 <= resolved_fps <= 12.0):
        raise VideoEyeGuardrailError(f"fps 须在 0.2–12.0 范围内，收到 {resolved_fps!r}")

    resolved_thinking: str | None = None
    if thinking_level is not None and str(thinking_level).strip():
        tl = str(thinking_level).strip().lower()
        if tl == "minimal" or tl not in _VALID_THINKING_LEVELS:
            raise VideoEyeGuardrailError(
                f"Gemini 4 不支持 thinking_level={thinking_level!r}，请使用 {_VALID_THINKING_LEVELS}"
            )
        if stage_u in {"L1", "L2", "L3"} and tl == "low":
            raise VideoEyeGuardrailError(
                f"阶段 {stage_u} 严禁使用 thinking_level='low'（思考过浅且会破坏星形隐式缓存），请使用 'high'（或 'medium'）"
            )
        resolved_thinking = tl
    else:
        resolved_thinking = DEFAULT_THINKING_BY_STAGE.get(stage_u, "high")

    return {
        "stage": stage_u,
        "model": resolved_model,
        "fps": round(resolved_fps, 3),
        "resolution": resolved_resolution,
        "content_layers": resolved_layers,
        "thinking_level": resolved_thinking,
    }


def validate_stage_guardrails(
    *, stage="L3", model=None, fps=None, resolution=None, content_layers=None,
    has_dialogue=True, thinking_level=None, allow_audio_for_lipsync=False,
) -> dict[str, Any]:
    stage_name = str(stage).strip().upper()
    include_lipsync_audio = (
        stage_name in _L4_STAGES
        and allow_audio_for_lipsync
        and tuple(content_layers or ()) == ("frames", "audio")
    )
    if stage_name != "PATCH":
        cfg = _validate_stage_guardrails(
            stage=stage, model=model, fps=fps, resolution=resolution,
            content_layers=["frames"] if include_lipsync_audio else content_layers,
            has_dialogue=has_dialogue, thinking_level=thinking_level,
        )
        if include_lipsync_audio:
            cfg["content_layers"] = ["frames", "audio"]
        return cfg

    patch_model = normalize_model(model or DEFAULT_L3_MODEL, stage="L3")
    patch_fps = float(fps) if fps is not None else 4.5
    layers = list(content_layers) if content_layers is not None else (
        ["frames", "audio"] if has_dialogue else ["frames"]
    )
    patch_thinking = (
        str(thinking_level).strip().lower()
        if thinking_level is not None and str(thinking_level).strip()
        else DEFAULT_THINKING_BY_STAGE["PATCH"]
    )
    if patch_model != DEFAULT_L3_MODEL or resolution not in (None, "high") or patch_thinking not in ("medium", "high"):
        raise VideoEyeGuardrailError("PATCH 固定使用 gemini-4-neon、high 分辨率与 high/medium 思考等级（严禁 low）")
    if not 4.0 <= patch_fps <= 6.0:
        raise VideoEyeGuardrailError("PATCH 采样帧率须在 4.0–6.0 FPS")
    if layers not in (["frames"], ["frames", "audio"]):
        raise VideoEyeGuardrailError("PATCH 内容层须为 frames 或 frames + audio")
    return {
        "stage": "PATCH", "model": patch_model, "fps": patch_fps,
        "resolution": "high", "content_layers": layers, "thinking_level": patch_thinking,
    }


def _guess_video_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "video/mp4"


def _file_fingerprint(path: Path, sample_bytes: int = 2 * 1024 * 1024) -> tuple[str, int]:
    """Fast deterministic fingerprint (size + SHA256 of head & tail chunks)."""
    size = path.stat().st_size
    h = hashlib.sha256()
    h.update(str(size).encode("ascii"))
    with path.open("rb") as fh:
        h.update(fh.read(sample_bytes))
        if size > sample_bytes:
            fh.seek(max(0, size - sample_bytes))
            h.update(fh.read(sample_bytes))
    return h.hexdigest()[:32], size


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _normalize_video_pts_copy(src: Path, dst: Path) -> bool:
    """Create a 0-based PTS faststart H.264 MP4 fallback copy if Files API rejects source timestamps."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    cmd = [
        ffmpeg, "-y", "-v", "error", "-i", str(src),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", "setpts=PTS-STARTPTS",
        "-af", "asetpts=PTS-STARTPTS",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        str(dst),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
    if proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
        return True
    cmd_no_audio = [
        ffmpeg, "-y", "-v", "error", "-i", str(src),
        "-map", "0:v:0", "-an",
        "-vf", "setpts=PTS-STARTPTS",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        str(dst),
    ]
    proc2 = subprocess.run(cmd_no_audio, capture_output=True, text=True, timeout=300, check=False)
    return proc2.returncode == 0 and dst.is_file() and dst.stat().st_size > 0


def extract_interaction_text(interaction: Any) -> str:
    """Safely extract text output from a google-genai 3.6+ Interaction response."""
    direct = getattr(interaction, "output_text", None)
    if isinstance(direct, str) and direct.strip():
        return direct
    if isinstance(interaction, dict):
        if isinstance(interaction.get("output_text"), str) and interaction["output_text"].strip():
            return interaction["output_text"]
        outputs = interaction.get("outputs") or []
    else:
        outputs = getattr(interaction, "outputs", None) or []

    chunks: list[str] = []
    for item in outputs:
        itype = item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
        if itype == "text":
            txt = item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
            if isinstance(txt, str):
                chunks.append(txt)
    if chunks:
        return "\n".join(chunks)

    steps = interaction.get("steps") if isinstance(interaction, dict) else getattr(interaction, "steps", None)
    for step in steps or []:
        stype = step.get("type") if isinstance(step, dict) else getattr(step, "type", None)
        if stype == "user_input":
            continue
        content = step.get("content") if isinstance(step, dict) else getattr(step, "content", None)
        for part in content or []:
            ptype = part.get("type") if isinstance(part, dict) else getattr(part, "type", None)
            if ptype == "text":
                txt = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
                if isinstance(txt, str):
                    chunks.append(txt)
    return "\n".join(chunks)


def extract_usage_and_cost(interaction: Any, model: str, service_tier: str = "standard") -> dict[str, Any]:
    """Extract exact token counts and compute Standard & Flex/Batch USD costs."""
    usage = interaction.get("usage") if isinstance(interaction, dict) else getattr(interaction, "usage", None)
    fields = (
        "total_input_tokens",
        "total_cached_tokens",
        "total_output_tokens",
        "total_thought_tokens",
        "total_tokens",
    )
    counts: dict[str, int] = {}
    for key in fields:
        raw = None
        if usage is not None:
            raw = usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
        try:
            counts[key] = max(0, int(raw or 0))
        except (TypeError, ValueError):
            counts[key] = 0

    inp = counts["total_input_tokens"]
    cached = min(inp, counts["total_cached_tokens"])
    uncached = max(0, inp - cached)
    out = counts["total_output_tokens"]
    thought = counts["total_thought_tokens"]
    total = counts["total_tokens"]

    # Determine accurately whether total_output_tokens already includes thought tokens
    if total > 0 and inp + out == total:
        billed_output = out
    else:
        billed_output = out + thought

    costs = estimate_usage_cost_usd(
        model, input_tokens=inp, cached_tokens=cached, output_tokens=billed_output,
        service_tier=service_tier,
    )

    return {
        **counts,
        "uncached_input_tokens": uncached,
        "billed_output_tokens": billed_output,
        "cache_hit_ratio": round(cached / inp, 4) if inp > 0 else 0.0,
        "cost_usd_standard": round(costs["cost_usd_standard"], 6),
        "cost_usd_flex_batch": round(costs["cost_usd_flex_batch"], 6),
        "estimated_usd": costs["cost_usd"],
        "pricing_model_key": costs["pricing_model_key"],
    }


def parse_json_response(text: str) -> Any:
    """Parse strict JSON or fenced JSON block from model output."""
    stripped = (text or "").strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", stripped, re.IGNORECASE)
    if fenced:
        try:
            return json.loads(fenced.group(1).strip())
        except json.JSONDecodeError:
            pass
    # Last resort: extract outermost {...} or [...]
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        s_idx = stripped.find(open_ch)
        e_idx = stripped.rfind(close_ch)
        if s_idx != -1 and e_idx > s_idx:
            try:
                return json.loads(stripped[s_idx : e_idx + 1])
            except json.JSONDecodeError:
                continue
    return None


def _is_timeout_error(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    name = type(exc).__name__.lower()
    if any(tok in name for tok in ("timeout", "timedout")):
        return True
    low = str(exc).lower()
    return "timed out" in low or "read timeout" in low


def _is_retryable_error(exc: Exception) -> bool:
    if _is_timeout_error(exc):
        return False
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status in (429, 500, 502, 503, 504, "429", "500", "502", "503", "504"):
        return True
    low = f"{type(exc).__name__} {exc}".lower()
    return any(
        tok in low
        for tok in (
            "429", "too_many_requests", "rate limit", "resource_exhausted",
            "503", "service_unavailable", "high demand", "overloaded",
            "502", "bad_gateway",
            "connecterror", "remoteprotocolerror", "unexpected_eof", "connection reset",
        )
    )


_PENDING_LOCK = threading.Lock()


def _load_pending_interaction(
    pending_path: str | Path | None,
    tag: str,
    *,
    model: str,
    service_tier: str,
    stage: str,
    max_age_hours: float = 24.0,
) -> str | None:
    if not pending_path or not tag:
        return None
    p = Path(pending_path)
    if not p.is_file():
        return None
    try:
        with _PENDING_LOCK:
            data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    entry = data.get(tag)
    if not isinstance(entry, dict):
        return None
    inter_id = str(entry.get("interaction_id") or "").strip()
    if not inter_id:
        return None
    if entry.get("model") != model or entry.get("service_tier") != service_tier or entry.get("stage") != stage:
        return None
    created = entry.get("created_at")
    if created:
        try:
            age_h = (_utc_now() - datetime.fromisoformat(str(created))).total_seconds() / 3600.0
            if age_h > max_age_hours:
                return None
        except Exception:
            pass
    return inter_id


def _save_pending_interaction(
    pending_path: str | Path | None,
    tag: str,
    *,
    interaction_id: str,
    model: str,
    service_tier: str,
    stage: str,
    status: str,
) -> None:
    if not pending_path or not tag or not interaction_id:
        return
    p = Path(pending_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _PENDING_LOCK:
        data: dict[str, Any] = {}
        if p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        data[tag] = {
            "interaction_id": interaction_id,
            "model": model,
            "service_tier": service_tier,
            "stage": stage,
            "status": status,
            "created_at": _utc_now().isoformat(),
        }
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)


def _clear_pending_interaction(pending_path: str | Path | None, tag: str) -> None:
    if not pending_path or not tag:
        return
    p = Path(pending_path)
    if not p.is_file():
        return
    with _PENDING_LOCK:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or tag not in data:
                return
            data.pop(tag, None)
            tmp = p.with_suffix(p.suffix + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(p)
        except Exception:
            pass


def _is_file_expired_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    low = str(exc).lower()
    if status in (403, 404, "403", "404") and any(
        tok in low for tok in ("file", "not found", "expired", "permission", "uri")
    ):
        return True
    return "file" in low and ("expired" in low or "does not exist" in low)


class VideoEyeClient:
    """Stateful official Gemini 4 native video client with episode URI reuse & usage accounting."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        timeout_sec: float = 300.0,
        max_retries: int = 4,
        usage_log_path: str | Path | None = None,
        client_factory: Callable[[str, float], Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._explicit_api_key = api_key
        self._timeout_sec = float(timeout_sec)
        self._max_retries = max(1, int(max_retries))
        self._usage_log_path = Path(usage_log_path) if usage_log_path else None
        self._client_factory = client_factory
        self._sleep = sleep_fn
        self._client: Any = None
        self._owns_default_client: bool = False
        self._flex_clients: dict[int, Any] = {}
        self._client_lock = threading.Lock()
        self._key_source: str = ""

    def _get_client(self, *, timeout_sec: float | None = None) -> Any:
        timeout_ms = int(max(timeout_sec, FLEX_MIN_TIMEOUT_SEC) * 1000) if timeout_sec is not None else None
        with self._client_lock:
            return self._get_client_locked(timeout_ms)

    def _get_client_locked(self, timeout_ms: int | None) -> Any:
        if self._client_factory is not None:
            timeout_ms = None
        if self._client is not None and not self._owns_default_client:
            return self._client
        if timeout_ms is not None:
            existing = self._flex_clients.get(timeout_ms)
            if existing is not None:
                return existing
        if timeout_ms is None and self._client is not None:
            return self._client
        key, source = resolve_official_api_key(self._explicit_api_key)
        self._key_source = source
        if self._client_factory is not None:
            self._client = self._client_factory(key, self._timeout_sec)
            self._owns_default_client = True
            return self._client
        try:
            from google import genai
        except ImportError as exc:
            raise VideoEyeError("DEPENDENCY_MISSING", "缺少 google-genai>=3.5.0") from exc
        http_options = {
            "base_url": OFFICIAL_GEMINI_BASE_URL,
            "timeout": max(5000, int(self._timeout_sec * 1000)),
            "retry_options": {"attempts": 1},
        }
        with contextlib.redirect_stdout(sys.stderr):
            if timeout_ms is not None:
                http_options["timeout"] = timeout_ms
                client = genai.Client(api_key=key, http_options=http_options)
                self._flex_clients[timeout_ms] = client
                return client
            self._client = genai.Client(api_key=key, http_options=http_options)
            self._owns_default_client = True
            return self._client

    def close(self) -> None:
        for client in self._flex_clients.values():
            with contextlib.suppress(Exception):
                client.close()
        self._flex_clients.clear()
        client, self._client = self._client, None
        if client is not None:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def _upload_and_poll(
        self,
        src: Path,
        mime: str,
        display_name: str,
        *,
        timeout_sec: float = 300.0,
    ) -> Any:
        client = self._get_client()
        deadline = time.monotonic() + float(timeout_sec)

        def _do_upload(upload_path: Path, upload_mime: str, dname: str) -> tuple[Any, bool]:
            attempt = 0
            while True:
                if time.monotonic() >= deadline:
                    raise VideoEyeError("UPLOAD_TIMEOUT", f"上传视频超时：{src.name}")
                try:
                    with upload_path.open("rb") as fh:
                        u_obj = client.files.upload(
                            file=fh,
                            config={"mime_type": upload_mime, "display_name": dname},
                        )
                    break
                except Exception as exc:
                    if _is_retryable_error(exc) and attempt < self._max_retries:
                        attempt += 1
                        self._sleep(min(20.0, 2.0 ** attempt))
                        continue
                    raise VideoEyeError("UPLOAD_FAILED", f"上传视频失败：{exc}") from exc

            f_name = getattr(u_obj, "name", None)
            while True:
                state_obj = getattr(u_obj, "state", None)
                state_name = getattr(state_obj, "name", state_obj)
                if state_name in ("ACTIVE", None):
                    return u_obj, True
                if state_name == "FAILED":
                    return u_obj, False
                if time.monotonic() >= deadline:
                    raise VideoEyeError("UPLOAD_TIMEOUT", f"等待云端处理视频 ACTIVE 超时：{f_name}")
                self._sleep(2.5)
                u_obj = client.files.get(name=f_name)

        uploaded, ok = _do_upload(src, mime, display_name)
        if not ok:
            _log(f"云端解码 {src.name} 失败，尝试自动生成 0-based PTS faststart 副本重传...")
            with tempfile.TemporaryDirectory(prefix="video_eye_norm_") as td:
                norm_path = Path(td) / "normalized.mp4"
                if _normalize_video_pts_copy(src, norm_path):
                    uploaded, ok = _do_upload(norm_path, "video/mp4", f"{display_name}_norm")
        if not ok:
            err = getattr(uploaded, "error", None)
            raise VideoEyeError("UPLOAD_FAILED", f"云端处理视频 {src.name} 失败：{err}")
        return uploaded

    def upload_episode(
        self,
        video_path: str | Path,
        *,
        ledger_path: str | Path | None = None,
        force_reupload: bool = False,
        max_reuse_hours: float = DEFAULT_REUSE_MAX_AGE_HOURS,
        display_prefix: str = "ep_master",
        timeout_sec: float = 300.0,
    ) -> dict[str, Any]:
        """Upload an episode once and reuse its file_uri across L1/L2/L3 within 44h."""
        path = Path(video_path).resolve()
        if not path.is_file() or path.stat().st_size == 0:
            raise FileNotFoundError(f"视频文件不存在或为空：{path}")

        fp, size_bytes = _file_fingerprint(path)
        size_mb = round(size_bytes / (1024.0 * 1024.0), 2)
        size_warning = (
            f"文件体积 {size_mb:.1f} MB 超过 2GB 上限，建议先用 ffmpeg -c:v libx264 -crf 16 转视觉无损 H.264 再上传"
            if size_bytes > MAX_FILE_BYTES_WARN
            else None
        )
        if size_warning:
            _log(f"WARNING: {size_warning}")

        l_path = Path(ledger_path) if ledger_path else (path.parent / ".video_eye_ledger.json")
        ledger = _read_json(l_path)
        now_ts = time.time()

        if not force_reupload:
            entry = ledger.get(fp)
            if isinstance(entry, dict) and entry.get("file_uri") and entry.get("file_name"):
                age_hours = (now_ts - float(entry.get("uploaded_ts", 0))) / 3600.0
                if age_hours < float(max_reuse_hours):
                    try:
                        client = self._get_client()
                        remote = client.files.get(name=entry["file_name"])
                        state_obj = getattr(remote, "state", None)
                        state_name = getattr(state_obj, "name", state_obj)
                        if state_name in ("ACTIVE", None):
                            _log(
                                f"复用云端整集 file_uri: {entry['file_name']} "
                                f"(已存在 {age_hours:.2f}h < {max_reuse_hours}h)"
                            )
                            return {
                                "file_uri": entry["file_uri"],
                                "file_name": entry["file_name"],
                                "mime_type": entry.get("mime_type", _guess_video_mime(path)),
                                "reused": True,
                                "uploaded_at": entry.get("uploaded_at"),
                                "age_hours": round(age_hours, 2),
                                "expires_note": f"48h (auto-renew after {max_reuse_hours}h)",
                                "size_mb": size_mb,
                                "size_warning": size_warning,
                                "ledger_path": str(l_path),
                            }
                    except Exception as exc:
                        _log(f"台账 file_name={entry['file_name']} 云端校验失效（{exc}），将自动重传...")

        mime = _guess_video_mime(path)
        safe_display = f"{display_prefix}_{fp[:10]}{path.suffix.lower() or '.mp4'}"
        uploaded = self._upload_and_poll(path, mime, safe_display, timeout_sec=timeout_sec)
        file_uri = getattr(uploaded, "uri", None)
        file_name = getattr(uploaded, "name", None)
        real_mime = getattr(uploaded, "mime_type", None) or mime
        if not file_uri or not file_name:
            raise VideoEyeError("UPLOAD_FAILED", f"上传 {path.name} 未返回有效 uri/name")

        uploaded_at = _utc_now().isoformat()
        ledger[fp] = {
            "video_path": str(path),
            "file_size": size_bytes,
            "file_uri": file_uri,
            "file_name": file_name,
            "mime_type": real_mime,
            "uploaded_ts": now_ts,
            "uploaded_at": uploaded_at,
        }
        _write_json_atomic(l_path, ledger)
        _log(f"整集上传完成并写入台账：{file_name} ({size_mb:.2f} MB)")
        return {
            "file_uri": file_uri,
            "file_name": file_name,
            "mime_type": real_mime,
            "reused": False,
            "patch_reuse_created_at": _utc_now().isoformat(),
            "uploaded_at": uploaded_at,
            "age_hours": 0.0,
            "expires_note": f"48h (auto-renew after {max_reuse_hours}h)",
            "size_mb": size_mb,
            "size_warning": size_warning,
            "ledger_path": str(l_path),
        }

    def analyze_segment(
        self,
        file_uri: str | None,
        mime_type: str | None,
        prompt: str,
        *,
        stage: str = "L3",
        fps: float | None = None,
        start_offset: str | int | float | None = None,
        end_offset: str | int | float | None = None,
        resolution: str | None = None,
        content_layers: list[str] | tuple[str, ...] | None = None,
        has_dialogue: bool = True,
        model: str | None = None,
        thinking_level: str | None = None,
        json_mode: bool = False,
        json_schema: dict[str, Any] | None = None,
        system_instruction: str | None = None,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        previous_interaction_id: str | None = None,
        extra_video_clips: list[dict[str, Any]] | None = None,
        store: bool = True,
        background: bool = True,
        poll_interval_sec: float = 3.0,
        timeout_sec: float = 420.0,
        video_path_for_renew: str | Path | None = None,
        ledger_path: str | Path | None = None,
        tag: str = "",
        episode: str = "",
        budget_override: bool = False,
        global_ledger_path: str | Path | None = None,
        service_tier: str = "standard",
        allow_standard_fallback: bool = False,
        extra_image_paths: list[str | Path | dict[str, Any]] | None = None,
        allow_audio_for_lipsync: bool = False,
        resume_interaction_id: str | None = None,
        pending_ledger_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Analyze full episode or time-sliced segment reusing file_uri via Interactions API.

        Supports stateful `previous_interaction_id` chaining (95% Implicit Cache reuse across
        L2->L3 turns) and tail-appended `extra_video_clips` (5.5-6.0 FPS high-motion patches)
        without invalidating the cached scene prefix.
        """
        cfg = validate_stage_guardrails(
            stage=stage,
            model=model,
            fps=fps,
            resolution=resolution,
            content_layers=content_layers,
            has_dialogue=has_dialogue,
            thinking_level=thinking_level,
            allow_audio_for_lipsync=allow_audio_for_lipsync,
        )
        if extra_image_paths and cfg["stage"] != "PATCH":
            raise VideoEyeGuardrailError("只有 PATCH 可随原镜视频引用定稿首尾帧图")
        if cfg["stage"] == "PATCH" and not file_uri:
            raise VideoEyeGuardrailError("PATCH 必须提供原镜视频，不能仅以文字或静帧补写")
        if not file_uri and not previous_interaction_id:
            raise ValueError("必须提供 file_uri 或 previous_interaction_id 之一")
        s_off = normalize_offset(start_offset)
        e_off = normalize_offset(end_offset)
        if s_off and e_off and _offset_to_seconds(s_off) >= _offset_to_seconds(e_off):
            raise ValueError(f"start_offset ({s_off}) 必须严格小于 end_offset ({e_off})")

        normalized_extras: list[dict[str, Any]] = []
        for idx, clip in enumerate(extra_video_clips or [], start=1):
            c_uri = clip.get("file_uri") or file_uri
            if not c_uri:
                raise ValueError(f"extra_video_clips[{idx}] 缺少 file_uri")
            c_fps = float(clip.get("fps") or cfg["fps"])
            if not math.isfinite(c_fps) or not (0.2 <= c_fps <= 12.0):
                raise VideoEyeGuardrailError(f"补看切片 fps 须在 0.2-12.0 范围内，收到 {c_fps!r}")
            c_layers = cfg["content_layers"]
            if clip.get("content_layers") and clip["content_layers"] != c_layers:
                c_layers = validate_stage_guardrails(
                    stage=cfg["stage"], model=cfg["model"], content_layers=clip["content_layers"]
                )["content_layers"]
            c_res = str(clip.get("resolution") or cfg["resolution"])
            if c_res not in _VALID_RESOLUTIONS:
                raise VideoEyeGuardrailError(f"补看切片分辨率无效：{c_res!r}")
            cs_off = normalize_offset(clip.get("start_offset"))
            ce_off = normalize_offset(clip.get("end_offset"))
            if cs_off and ce_off and _offset_to_seconds(cs_off) >= _offset_to_seconds(ce_off):
                raise ValueError(f"补看切片 start_offset ({cs_off}) 必须严格小于 end_offset ({ce_off})")
            c_proc: dict[str, Any] = {
                "type": "static",
                "fps": round(c_fps, 3),
                "content_layers": [str(x).strip().lower() for x in c_layers],
            }
            if cs_off is not None:
                c_proc["start_offset"] = cs_off
            if ce_off is not None:
                c_proc["end_offset"] = ce_off
            normalized_extras.append({
                "label": str(clip.get("label") or f"high_fps_patch_{idx}"),
                "part": {
                    "type": "video",
                    "uri": str(c_uri),
                    "mime_type": str(clip.get("mime_type") or mime_type or "video/mp4"),
                    "resolution": c_res,
                    "processing": c_proc,
                },
            })

        if service_tier not in ("standard", "flex"):
            raise ValueError(f"不支持的官方 Gemini 服务档位：{service_tier!r}")

        image_parts: list[dict[str, Any]] = []
        for index, entry in enumerate(extra_image_paths or [], start=1):
            path = Path(entry["path"] if isinstance(entry, dict) else entry)
            mime = mimetypes.guess_type(path.name)[0] or ""
            if not mime.startswith("image/"):
                raise VideoEyeGuardrailError(f"PATCH 附件须为图片：{path.name}")
            data = path.read_bytes()
            if not data:
                raise VideoEyeGuardrailError(f"PATCH 附件为空：{path.name}")
            label = entry.get("label") if isinstance(entry, dict) else None
            image_parts.extend((
                {"type": "text", "text": str(label or f"定稿参考帧 {index}")},
                {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mime_type": mime},
            ))

        def _invoke(active_uri: str | None, active_mime: str | None) -> tuple[Any, str]:
            input_parts: list[dict[str, Any]] = []
            if active_uri:
                processing: dict[str, Any] = {
                    "type": "static",
                    "fps": cfg["fps"],
                    "content_layers": cfg["content_layers"],
                }
                if s_off is not None:
                    processing["start_offset"] = s_off
                if e_off is not None:
                    processing["end_offset"] = e_off

                input_parts.append({
                    "type": "video",
                    "uri": active_uri,
                    "mime_type": active_mime or "video/mp4",
                    "resolution": cfg["resolution"],
                    "processing": processing,
                })

            for extra in normalized_extras:
                extra_part = dict(extra["part"])
                if active_uri and file_uri and extra_part["uri"] == file_uri:
                    extra_part["uri"] = active_uri
                input_parts.append({"type": "text", "text": f"[高帧率微观补看切片: {extra['label']}]"})
                input_parts.append(extra_part)

            input_parts.extend(image_parts)
            input_parts.append({"type": "text", "text": prompt})

            gen_cfg: dict[str, Any] = {}
            if cfg["thinking_level"]:
                gen_cfg["thinking_level"] = cfg["thinking_level"]
            # Gemini 4 Neon ignores temperature/top_p/top_k; only forward for non-Neon callers if explicitly set.
            if temperature is not None and not str(cfg["model"]).startswith("gemini-4-neon"):
                gen_cfg["temperature"] = float(temperature)
            if max_output_tokens is not None:
                gen_cfg["max_output_tokens"] = int(max_output_tokens)

            kwargs: dict[str, Any] = {
                "model": cfg["model"],
                "input": input_parts,
                "background": bool(background),
                "store": bool(store),
            }
            if service_tier == "flex":
                kwargs["service_tier"] = "flex"
            if previous_interaction_id:
                kwargs["previous_interaction_id"] = str(previous_interaction_id)
            if system_instruction:
                kwargs["system_instruction"] = system_instruction
            if gen_cfg:
                kwargs["generation_config"] = gen_cfg
            if json_mode or json_schema is not None:
                resp_fmt: dict[str, Any] = {
                    "type": "text",
                    "mime_type": "application/json",
                }
                if json_schema is not None:
                    resp_fmt["schema"] = json_schema
                kwargs["response_format"] = resp_fmt

            attempt = 0
            actual_tier = service_tier
            started = time.monotonic()
            pending_id = (resume_interaction_id or "").strip() or _load_pending_interaction(
                pending_ledger_path,
                tag,
                model=cfg["model"],
                service_tier=service_tier,
                stage=cfg["stage"],
            )
            client = self._get_client(timeout_sec=float(timeout_sec)) if actual_tier == "flex" else self._get_client()
            if pending_id:
                _log(f"{cfg['stage']} 零费续拉云端已有后台任务：interaction_id={pending_id} tier={actual_tier}")
                poll_init_try = 0
                while True:
                    try:
                        interaction = client.interactions.get(id=pending_id)
                        break
                    except Exception as exc:
                        if (_is_retryable_error(exc) or _is_timeout_error(exc)) and poll_init_try < self._max_retries:
                            poll_init_try += 1
                            self._sleep(min(15.0, 2.0 * poll_init_try))
                            continue
                        raise
            else:
                while True:
                    check_official_gemini_budget(
                        episode=episode, override=budget_override, ledger_path=global_ledger_path,
                    )
                    client = self._get_client(timeout_sec=float(timeout_sec)) if actual_tier == "flex" else self._get_client()
                    try:
                        interaction = client.interactions.create(**kwargs)
                        break
                    except Exception as exc:
                        if _is_timeout_error(exc):
                            raise VideoEyeError(
                                "CREATE_TIMEOUT",
                                f"{cfg['stage']} 提交阶段超时（服务端可能已受理并计费，已禁止自动重发防双扣费）：{exc}",
                            ) from exc
                        retryable = _is_retryable_error(exc)
                        limit = 2 if actual_tier == "flex" else (
                            self._max_retries if service_tier == "standard" else 0
                        )
                        if retryable and attempt < limit:
                            attempt += 1
                            delay = min(30.0, 2.0 ** attempt)
                            _log(f"{cfg['stage']} 遇到瞬态错误，{delay:.1f}s 后第 {attempt} 次重试：{exc}")
                            self._sleep(delay)
                            continue
                        if retryable and actual_tier == "flex":
                            if allow_standard_fallback:
                                actual_tier = "standard"
                                kwargs.pop("service_tier", None)
                                _log(f"{cfg['stage']} Flex 重试耗尽，按显式授权使用 Standard 再试一次")
                                continue
                            raise VideoEyeError(
                                "FLEX_CAPACITY_EXHAUSTED",
                                f"{cfg['stage']} Flex 重试耗尽，已停止提交。",
                            ) from exc
                        raise

            status = getattr(interaction, "status", None)
            if status is None and isinstance(interaction, dict):
                status = interaction.get("status")
            inter_id = getattr(interaction, "id", None)
            if inter_id is None and isinstance(interaction, dict):
                inter_id = interaction.get("id")
            if not inter_id and pending_id:
                inter_id = pending_id

            if inter_id and status in ("in_progress", "queued"):
                if not pending_id:
                    _log(
                        f"{cfg['stage']} 后台已受理 interaction_id={inter_id} "
                        f"status={status} tier={actual_tier}"
                    )
                _save_pending_interaction(
                    pending_ledger_path,
                    tag,
                    interaction_id=str(inter_id),
                    model=cfg["model"],
                    service_tier=actual_tier,
                    stage=cfg["stage"],
                    status=str(status),
                )

            request_timeout = (
                max(float(timeout_sec), FLEX_MIN_TIMEOUT_SEC) if service_tier == "flex" else float(timeout_sec)
            )
            deadline = started + request_timeout
            last_heartbeat = started
            while status in ("in_progress", "queued") and inter_id:
                now = time.monotonic()
                if now >= deadline:
                    raise VideoEyeError(
                        "GENERATION_TIMEOUT",
                        f"{cfg['stage']} 轮询超时 ({request_timeout}s) | interaction_id={inter_id} "
                        f"status={status}（云端任务仍可保留，请用 --resume 或 --resume-l1-id {inter_id} 零费续拉）",
                    )
                if now - last_heartbeat >= 30.0:
                    _log(
                        f"{cfg['stage']} 轮询中 elapsed={int(now - started)}s "
                        f"status={status} id={inter_id}"
                    )
                    last_heartbeat = now
                self._sleep(poll_interval_sec)
                poll_try = 0
                while True:
                    try:
                        interaction = client.interactions.get(id=inter_id)
                        break
                    except Exception as exc:
                        if (_is_retryable_error(exc) or _is_timeout_error(exc)) and poll_try < self._max_retries:
                            poll_try += 1
                            self._sleep(min(15.0, 2.0 * poll_try))
                            continue
                        raise
                status = getattr(interaction, "status", None)
                if status is None and isinstance(interaction, dict):
                    status = interaction.get("status")

            _clear_pending_interaction(pending_ledger_path, tag)
            if status == "failed":
                if isinstance(interaction, dict):
                    err_obj = interaction.get("errors") or interaction.get("error")
                else:
                    err_obj = getattr(interaction, "errors", None) or getattr(interaction, "error", None)
                raise VideoEyeError("INTERACTION_FAILED", f"{cfg['stage']} 服务端推理失败：{err_obj}")
            return interaction, actual_tier

        t0 = time.monotonic()
        active_uri = file_uri
        active_mime = mime_type
        renewed_file: dict[str, Any] | None = None
        try:
            interaction, actual_tier = _invoke(active_uri, active_mime)
        except OfficialGeminiBudgetExceededError:
            raise
        except Exception as exc:
            if video_path_for_renew and _is_file_expired_error(exc):
                _log("检测到云端 file_uri 已过期或失效，自动重传整集视频并重试一次...")
                renewed_file = self.upload_episode(
                    video_path_for_renew,
                    ledger_path=ledger_path,
                    force_reupload=True,
                )
                active_uri = renewed_file["file_uri"]
                active_mime = renewed_file["mime_type"]
                interaction, actual_tier = _invoke(active_uri, active_mime)
            elif isinstance(exc, VideoEyeError):
                raise
            else:
                raise VideoEyeError("API_ERROR", f"{cfg['stage']} 调用失败：{exc}") from exc

        elapsed_sec = round(time.monotonic() - t0, 2)
        usage = extract_usage_and_cost(interaction, cfg["model"], actual_tier)
        inter_id = getattr(interaction, "id", None)
        if inter_id is None and isinstance(interaction, dict):
            inter_id = interaction.get("id")

        append_official_gemini_usage(
            caller="video_eye", model=cfg["model"], usage=usage, stage=cfg["stage"],
            tag=tag, episode=episode, service_tier=actual_tier, resolution=cfg["resolution"],
            fps=cfg["fps"], elapsed_sec=elapsed_sec, interaction_id=inter_id, ledger_path=global_ledger_path,
        )
        record = {
            "timestamp": _utc_now().isoformat(),
            "episode": episode,
            "service_tier": actual_tier,
            "estimated_usd": usage["estimated_usd"],
            "tag": tag,
            "stage": cfg["stage"],
            "model": cfg["model"],
            "interaction_id": inter_id,
            "start_offset": s_off,
            "end_offset": e_off,
            "fps": cfg["fps"],
            "resolution": cfg["resolution"],
            "content_layers": cfg["content_layers"],
            "thinking_level": cfg["thinking_level"],
            "elapsed_sec": elapsed_sec,
            "usage": usage,
        }
        if self._usage_log_path is not None:
            _append_jsonl(self._usage_log_path, record)

        text = extract_interaction_text(interaction)
        parsed = parse_json_response(text) if (json_mode or json_schema is not None) else None
        return {
            "text": text,
            "parsed_json": parsed,
            "service_tier": actual_tier,
            "estimated_usd": usage["estimated_usd"],
            "stage": cfg["stage"],
            "model": cfg["model"],
            "interaction_id": inter_id,
            "start_offset": s_off,
            "end_offset": e_off,
            "fps": cfg["fps"],
            "resolution": cfg["resolution"],
            "content_layers": cfg["content_layers"],
            "thinking_level": cfg["thinking_level"],
            "elapsed_sec": elapsed_sec,
            "usage": usage,
            "renewed_file": renewed_file,
        }

    def analyze_temp_video(
        self,
        video_path: str | Path,
        prompt: str,
        *,
        fps: float = 3.0,
        keep_audio: bool = False,
        model: str | None = None,
        thinking_level: str | None = "medium",
        json_mode: bool = True,
        json_schema: dict[str, Any] | None = None,
        system_instruction: str | None = None,
        resolution: str = "high",
        tag: str = "L4-2_qc",
        episode: str = "",
        budget_override: bool = False,
        global_ledger_path: str | Path | None = None,
        service_tier: str = "standard",
        allow_standard_fallback: bool = False,
        allow_audio_for_lipsync: bool = False,
    ) -> dict[str, Any]:
        """Dedicated L4-2 split-screen dynamic QC: upload temp clip, enforce HIGH res, delete in finally."""
        path = Path(video_path).resolve()
        if not path.is_file() or path.stat().st_size == 0:
            raise FileNotFoundError(f"质检视频文件不存在或为空：{path}")

        # Validate guardrails BEFORE uploading to fail fast if caller passed low/medium or deprecated model
        layers = ["frames", "audio"] if keep_audio else ["frames"]
        validate_stage_guardrails(
            stage="L4-2",
            model=model,
            fps=fps,
            resolution=resolution,
            content_layers=layers,
            thinking_level=thinking_level,
            allow_audio_for_lipsync=allow_audio_for_lipsync,
        )

        check_official_gemini_budget(
            episode=episode, override=budget_override, ledger_path=global_ledger_path,
        )
        mime = _guess_video_mime(path)
        fp, _ = _file_fingerprint(path)
        display_name = f"qc_tmp_{int(time.time())}_{fp[:8]}{path.suffix.lower() or '.mp4'}"
        uploaded = self._upload_and_poll(path, mime, display_name)
        file_name = getattr(uploaded, "name", None)
        file_uri = getattr(uploaded, "uri", None)
        real_mime = getattr(uploaded, "mime_type", None) or mime
        deleted = False
        try:
            result = self.analyze_segment(
                file_uri=file_uri,
                mime_type=real_mime,
                prompt=prompt,
                stage="L4-2",
                fps=fps,
                resolution="high",
                content_layers=layers,
                model=model,
                thinking_level=thinking_level,
                json_mode=json_mode,
                json_schema=json_schema,
                system_instruction=system_instruction,
                tag=tag,
                episode=episode,
                budget_override=budget_override,
                global_ledger_path=global_ledger_path,
                service_tier=service_tier,
                allow_standard_fallback=allow_standard_fallback,
                allow_audio_for_lipsync=allow_audio_for_lipsync,
            )
            return result
        finally:
            if file_name:
                try:
                    self._get_client().files.delete(name=file_name)
                    deleted = True
                    _log(f"L4-2 临时质检文件已自动清理：{file_name}")
                except Exception as exc:
                    _log(f"WARNING: 清理临时文件 {file_name} 失败：{exc}")
            if "result" in locals():
                result["temp_file_deleted"] = deleted
                result["temp_file_name"] = file_name

    def delete_episode(
        self,
        file_name: str,
        *,
        ledger_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Delete a remote episode video from Gemini Files API and prune it from the local ledger."""
        if not file_name or not str(file_name).strip():
            raise ValueError("file_name 不能为空")
        client = self._get_client()
        try:
            client.files.delete(name=file_name)
            deleted = True
            note = "deleted"
        except Exception as exc:
            if "404" in str(exc) or "not found" in str(exc).lower():
                deleted = True
                note = "already_absent"
            else:
                raise VideoEyeError("DELETE_FAILED", f"删除云端文件 {file_name} 失败：{exc}") from exc

        pruned = 0
        if ledger_path:
            lp = Path(ledger_path)
            ledger = _read_json(lp)
            to_remove = [k for k, v in ledger.items() if isinstance(v, dict) and v.get("file_name") == file_name]
            for k in to_remove:
                del ledger[k]
                pruned += 1
            if pruned:
                _write_json_atomic(lp, ledger)
        _log(f"云端文件清理完成：{file_name} ({note}, ledger_pruned={pruned})")
        return {"file_name": file_name, "deleted": deleted, "note": note, "ledger_pruned": pruned}

    def cleanup_temp_files(
        self,
        *,
        prefix: str = "qc_tmp_",
        max_age_hours: float = 2.0,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Sweep orphaned temporary Gemini Files API uploads matching prefix older than max_age_hours."""
        client = self._get_client()
        now = _utc_now()
        matched: list[dict[str, Any]] = []
        deleted: list[str] = []
        errors: list[str] = []

        for f_obj in client.files.list():
            dname = str(getattr(f_obj, "display_name", "") or "")
            fname = str(getattr(f_obj, "name", "") or "")
            if not dname.startswith(prefix):
                continue
            create_time = getattr(f_obj, "create_time", None)
            age_hours = 0.0
            if isinstance(create_time, datetime):
                ct = create_time if create_time.tzinfo else create_time.replace(tzinfo=timezone.utc)
                age_hours = (now - ct).total_seconds() / 3600.0
            elif isinstance(create_time, str) and create_time:
                try:
                    ct = datetime.fromisoformat(create_time.replace("Z", "+00:00"))
                    age_hours = (now - ct).total_seconds() / 3600.0
                except ValueError:
                    age_hours = max_age_hours + 1.0
            if age_hours < float(max_age_hours):
                continue
            matched.append({"name": fname, "display_name": dname, "age_hours": round(age_hours, 2)})
            if not dry_run and fname:
                try:
                    client.files.delete(name=fname)
                    deleted.append(fname)
                except Exception as exc:
                    errors.append(f"{fname}: {exc}")

        return {
            "prefix": prefix,
            "max_age_hours": max_age_hours,
            "dry_run": dry_run,
            "matched_count": len(matched),
            "deleted_count": len(deleted),
            "matched": matched,
            "deleted": deleted,
            "errors": errors,
        }


def summarize_usage_log(usage_log_path: str | Path) -> dict[str, Any]:
    """Aggregate real token & USD expenditure from a video_eye_usage.jsonl ledger."""
    path = Path(usage_log_path)
    totals = {
        "calls": 0,
        "total_input_tokens": 0,
        "total_cached_tokens": 0,
        "total_output_tokens": 0,
        "total_thought_tokens": 0,
        "billed_output_tokens": 0,
        "cost_usd_standard": 0.0,
        "cost_usd_flex_batch": 0.0,
        "by_stage_model": {},
    }
    if not path.is_file():
        return totals
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        u = rec.get("usage") or {}
        totals["calls"] += 1
        for k in (
            "total_input_tokens",
            "total_cached_tokens",
            "total_output_tokens",
            "total_thought_tokens",
            "billed_output_tokens",
        ):
            totals[k] += int(u.get(k, 0))
        totals["cost_usd_standard"] += float(u.get("cost_usd_standard", 0.0))
        totals["cost_usd_flex_batch"] += float(u.get("cost_usd_flex_batch", 0.0))

        bucket_key = f"{rec.get('stage', '?')}::{rec.get('model', '?')}"
        b = totals["by_stage_model"].setdefault(
            bucket_key,
            {
                "calls": 0,
                "input_tokens": 0,
                "cached_tokens": 0,
                "billed_output_tokens": 0,
                "cost_usd_standard": 0.0,
                "cost_usd_flex_batch": 0.0,
            },
        )
        b["calls"] += 1
        b["input_tokens"] += int(u.get("total_input_tokens", 0))
        b["cached_tokens"] += int(u.get("total_cached_tokens", 0))
        b["billed_output_tokens"] += int(u.get("billed_output_tokens", 0))
        b["cost_usd_standard"] = round(b["cost_usd_standard"] + float(u.get("cost_usd_standard", 0.0)), 6)
        b["cost_usd_flex_batch"] = round(b["cost_usd_flex_batch"] + float(u.get("cost_usd_flex_batch", 0.0)), 6)

    totals["cost_usd_standard"] = round(totals["cost_usd_standard"], 6)
    totals["cost_usd_flex_batch"] = round(totals["cost_usd_flex_batch"], 6)
    return totals
