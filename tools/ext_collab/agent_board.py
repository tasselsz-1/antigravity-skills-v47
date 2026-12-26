"""Local, secret-redacting collaboration board and guard telemetry.

The JSONL journal is protected against concurrent threads in this process.
Atomic replacement is used when clearing it. Independent processes should
coordinate journal writes externally if strict cross-process ordering is needed.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "WORKER_CATALOG",
    "bj_now_iso",
    "sanitize_text",
    "default_board_events_path",
    "append_board_event",
    "read_board_events",
    "clear_board_events",
    "read_guard_telemetry",
    "build_board_snapshot",
    "handle_board_post",
]

_BJ = timezone(timedelta(hours=8), name="Asia/Shanghai")
_LOCK = threading.RLock()
_STATUSES = frozenset({"running", "done", "error", "waiting", "info"})
_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.2, 0.4)
_REDACTED = "[REDACTED]"

WORKER_CATALOG: tuple[dict[str, str], ...] = (
    {
        "id": "agy_master",
        "name": "AGY 主控",
        "channel": "Antigravity IDE",
        "duty": "状态核盘 · SOP 路由 · 派单验收",
        "default_model": "Gemini 4 Neon",
    },
    {
        "id": "gpt_api",
        "name": "GPT-API 后端",
        "channel": "openai-compatible-gateway · 私有配置共享并发池与单工作区预算",
        "duty": "后端逻辑 · 脚本 · 单测 · 机械修稿",
        "default_model": "gpt-6.3-astra",
    },
    {
        "id": "gemini_relay",
        "name": "Gemini 中转 API（已弃用）",
        "channel": "openai-compatible-gateway (v1beta · 已弃用)",
        "duty": "历史兼容槽位（静态审图已统一切至 GPT-API）",
        "default_model": "gpt-6.3-astra",
    },
    {
        "id": "gemini_official",
        "name": "官方 Gemini API（代替 AI Studio）",
        "channel": "Google 官方直连（环境隔离）",
        "duty": "仅用作视频拆分与看片写词（原生 FPS 与分辨率上传）",
        "default_model": "gemini-4-hydrogen",
    },
    {
        "id": "codex_mcp",
        "name": "Codex MCP",
        "channel": "codex_sol_bridge（豁免并发锁）",
        "duty": "点名后端重活 · 长链路重构",
        "default_model": "gpt-6.2-sol",
    },
    {
        "id": "local_script",
        "name": "本地确定性脚本",
        "channel": "Python CLI（0 LLM 额度）",
        "duty": "ext_bridge · batch_ops · flow_runner",
        "default_model": "0-token",
    },
)
_WORKERS = {item["id"]: item for item in WORKER_CATALOG}

_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_.*~+/\-]+", re.IGNORECASE),
    re.compile(r"AIza[A-Za-z0-9_\-]+"),
    re.compile(r"\bBearer\s+[^\s\"'<>`,;}\]]+", re.IGNORECASE),
    re.compile(
        r"""\b(?:x-goog-api-key|token)\b["']?\s*[:=]\s*"""
        r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s&,;<>}\]]+)""",
        re.IGNORECASE,
    ),
)
_SECRET_FIELD = re.compile(
    r"(?:^|[_\-])(?:token|secret|password|authorization|api[_\-]?key)(?:$|[_\-])",
    re.IGNORECASE,
)


def bj_now_iso() -> str:
    """Return a timezone-aware Beijing timestamp with millisecond precision."""
    return datetime.now(_BJ).isoformat(timespec="milliseconds")


def sanitize_text(text: str, max_len: int = 2000) -> str:
    """Redact recognized credentials before truncating to at most max_len."""
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    if isinstance(max_len, bool) or not isinstance(max_len, int) or max_len < 0:
        raise ValueError("max_len must be a non-negative integer")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(_REDACTED, text)
    return text[:max_len]


def _clean_json(value: Any, depth: int = 0) -> Any:
    """Copy JSON-compatible data, redacting sensitive fields and strings."""
    if depth > 32:
        raise ValueError("JSON nesting exceeds 32 levels")
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not (-float("inf") < value < float("inf")):
            raise ValueError("non-finite numbers are not supported")
        return value
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, list):
        return [_clean_json(item, depth + 1) for item in value]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON object keys must be strings")
            result[sanitize_text(key)] = (
                _REDACTED
                if _SECRET_FIELD.search(key)
                else _clean_json(item, depth + 1)
            )
        return result
    raise ValueError("value must be JSON-compatible")


def default_board_events_path(state_dir: Path | None = None) -> Path:
    override = os.environ.get("EXT_COLLAB_BOARD_EVENTS_FILE")
    if override:
        return Path(override)
    if state_dir is not None:
        return state_dir / "board_events.jsonl"
    root = Path(
        os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    )
    return root / "ext_collab_desk" / "board_events.jsonl"


def _events_path(path: Path | None) -> Path:
    return path if path is not None else default_board_events_path()


def _retry_permission(operation: Any) -> Any:
    """Retry transient Windows sharing violations; propagate final failures."""
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            return operation()
        except PermissionError:
            if attempt == len(_RETRY_DELAYS):
                raise
            time.sleep(_RETRY_DELAYS[attempt])
    raise RuntimeError("unreachable retry state")


def _optional_string(name: str, value: str | None) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{name} must be a string or null")
    return sanitize_text(value) if value is not None else None


def append_board_event(
    *,
    worker: str,
    status: str,
    title: str,
    task: str = "",
    model: str | None = None,
    output_preview: str = "",
    artifacts: list[str] | None = None,
    duration_ms: int | None = None,
    tokens: dict[str, Any] | None = None,
    episode: str | None = None,
    stage: str | None = None,
    run_id: str | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """Append and durably flush one sanitized JSONL record."""
    if not isinstance(worker, str) or worker not in _WORKERS:
        raise ValueError("unknown worker")
    if not isinstance(status, str) or status not in _STATUSES:
        raise ValueError("invalid status")
    for name, value in (
        ("title", title),
        ("task", task),
        ("output_preview", output_preview),
    ):
        if not isinstance(value, str):
            raise ValueError(f"{name} must be a string")
    if artifacts is not None and (
        not isinstance(artifacts, list)
        or any(not isinstance(item, str) for item in artifacts)
    ):
        raise ValueError("artifacts must be a list of strings")
    if duration_ms is not None and (
        isinstance(duration_ms, bool)
        or not isinstance(duration_ms, int)
        or duration_ms < 0
    ):
        raise ValueError("duration_ms must be a non-negative integer or null")
    if tokens is not None and not isinstance(tokens, dict):
        raise ValueError("tokens must be an object or null")

    event: dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "worker": worker,
        "status": status,
        "title": sanitize_text(title),
        "task": sanitize_text(task),
        "model": _optional_string("model", model)
        or _WORKERS[worker]["default_model"],
        "output_preview": sanitize_text(output_preview),
        "artifacts": [sanitize_text(item) for item in artifacts or []],
        "duration_ms": duration_ms,
        "tokens": _clean_json(tokens),
        "episode": _optional_string("episode", episode),
        "stage": _optional_string("stage", stage),
        "run_id": _optional_string("run_id", run_id),
    }
    destination = _events_path(path)
    with _LOCK:
        event["ts"] = bj_now_iso()
        event["started_ts"] = event["ts"]
        payload = (
            json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n"
        ).encode("utf-8")
        destination.parent.mkdir(parents=True, exist_ok=True)

        def write() -> None:
            stream = _retry_permission(lambda: destination.open("ab"))
            with stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())

        write()
    return event


def _validate_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ValueError("limit must be a non-negative integer")


def _timestamp_key(value: Any) -> float:
    if not isinstance(value, str):
        return 0.0
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=_BJ)
        return stamp.timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def _read_folded(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    runs: dict[str, dict[str, Any]] = {}
    with _LOCK:
        try:
            with path.open("r", encoding="utf-8-sig", errors="replace") as stream:
                for line in stream:
                    try:
                        raw = json.loads(line)
                        if not isinstance(raw, dict):
                            continue
                        event = _clean_json(raw)
                    except (ValueError, TypeError, RecursionError):
                        continue
                    run = event.get("run_id")
                    if not isinstance(run, str) or not run.strip():
                        records.append(event)
                        continue
                    previous = runs.get(run)
                    if previous is None:
                        event.setdefault("started_ts", event.get("ts"))
                        runs[run] = event
                        records.append(event)
                        continue
                    starts = [
                        stamp
                        for stamp in (
                            previous.get("started_ts", previous.get("ts")),
                            event.get("started_ts", event.get("ts")),
                        )
                        if isinstance(stamp, str) and stamp
                    ]
                    previous.update(event)
                    if starts:
                        previous["started_ts"] = min(starts, key=_timestamp_key)
        except OSError:
            return []
    records.reverse()
    records.sort(key=lambda item: _timestamp_key(item.get("ts")), reverse=True)
    return records


def read_board_events(
    path: Path | None = None, limit: int = 80
) -> list[dict[str, Any]]:
    """Read, sanitize and fold the journal; malformed JSON lines are ignored."""
    _validate_limit(limit)
    if limit == 0:
        return []
    return _read_folded(_events_path(path))[:limit]


def clear_board_events(path: Path | None = None) -> dict[str, Any]:
    """Atomically replace the journal with an empty file."""
    destination = _events_path(path)
    with _LOCK:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(
            f".{destination.name}.{uuid.uuid4().hex}.tmp"
        )
        try:
            with temporary.open("xb") as stream:
                stream.flush()
                os.fsync(stream.fileno())
            _retry_permission(lambda: os.replace(temporary, destination))
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    return {"ok": True, "cleared": True}


def _load_object(path: Path) -> dict[str, Any]:
    """Private loader: callers must explicitly whitelist returned fields."""
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {}


def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        number = float(value)
        return number if -float("inf") < number < float("inf") else default
    except (OverflowError, ValueError):
        return default


def _count(value: Any) -> int:
    return max(0, int(_number(value)))


def _build_gemini_official_telemetry(
    events: list[dict[str, Any]],
    *,
    active_episode: str | None = None,
) -> dict[str, Any]:
    buckets: dict[str, dict[str, Any]] = {}
    recent_scenes: list[dict[str, Any]] = []
    matching_count = 0
    eligible_events = [
        event for event in events
        if event.get("worker") == "gemini_official"
        and event.get("status") == "done"
        and isinstance(event.get("tokens"), dict)
    ]
    episode_events = [
        event for event in eligible_events
        if active_episode and event.get("episode") == active_episode
    ]
    scope = "episode" if episode_events else "all"
    scoped_events = episode_events if episode_events else eligible_events
    turn_counts = {
        "turn1": {"runs": 0, "input": 0, "cached": 0},
        "followup": {"runs": 0, "input": 0, "cached": 0},
    }

    for event in scoped_events:
        if (
            event.get("worker") != "gemini_official"
            or event.get("status") != "done"
            or not isinstance(event.get("tokens"), dict)
        ):
            continue

        matching_count += 1
        toks = event["tokens"]
        raw_model = event.get("model")
        model = (
            sanitize_text(raw_model).strip()
            if isinstance(raw_model, str) and raw_model.strip()
            else "gemini-4-hydrogen"
        )
        if not model:
            model = "gemini-4-hydrogen"

        inp = _count(toks.get("input", toks.get("prompt", 0)))
        cached = _count(toks.get("cached", 0))
        out = _count(toks.get("output", toks.get("completion", 0)))
        thought = _count(toks.get("thought", 0))

        is_followup = (
            bool(toks["is_followup"])
            if "is_followup" in toks
            else (toks.get("prefix_anchor") is False)
        )
        turn = turn_counts["followup" if is_followup else "turn1"]
        turn["runs"] += 1
        turn["input"] += inp
        turn["cached"] += cached

        bucket = buckets.setdefault(
            model,
            {
                "model": model,
                "runs": 0,
                "total_input_tokens": 0,
                "total_cached_tokens": 0,
                "total_output_tokens": 0,
                "total_thought_tokens": 0,
            },
        )
        bucket["runs"] += 1
        bucket["total_input_tokens"] += inp
        bucket["total_cached_tokens"] += cached
        bucket["total_output_tokens"] += out
        bucket["total_thought_tokens"] += thought

        billed_out = _count(toks.get("billed_output", out + thought))
        billed_out = max(billed_out, out + thought)
        cache_ratio = round(cached / inp, 4) if inp > 0 else 0.0
        thought_ratio = (
            round(thought / billed_out, 4) if billed_out > 0 else 0.0
        )

        raw_task_id = toks.get("task_id")
        if isinstance(raw_task_id, str) and raw_task_id.strip():
            task_id = sanitize_text(raw_task_id).strip()
        else:
            title = event.get("title", "")
            title = title if isinstance(title, str) else ""
            task_id = sanitize_text(
                title.removeprefix("官方视频拆片 · ")
            ).strip()

        raw_thinking_level = toks.get("thinking_level")
        thinking_level = (
            sanitize_text(raw_thinking_level).strip()
            if isinstance(raw_thinking_level, str)
            and raw_thinking_level.strip()
            else "default"
        )
        raw_video_processing = toks.get("video_processing")
        video_processing = (
            sanitize_text(raw_video_processing).strip()
            if isinstance(raw_video_processing, str)
            and raw_video_processing.strip()
            else None
        )

        raw_fps = _number(toks.get("video_fps"))
        if raw_fps > 0:
            video_fps: int | float = (
                int(raw_fps) if raw_fps.is_integer() else raw_fps
            )
        else:
            video_fps = None

        if (
            "hydrogen" in model.lower()
            and thinking_level in ("high", "xhigh", "default")
            and thought_ratio >= 0.55
            and (video_fps is None or video_fps <= 2)
        ):
            tune_hint = "思考占比高 · 常规场可试降 medium"
        elif (
            thought_ratio >= 0.70
            and thinking_level in ("high", "xhigh", "default")
        ):
            tune_hint = "思考占比偏高 · 关注输出成本"
        elif cache_ratio >= 0.50:
            tune_hint = "前缀缓存命中良好"
        else:
            tune_hint = ""

        recent_scenes.append(
            {
                "task_id": task_id,
                "stage": event.get("stage"),
                "model": model,
                "thinking_level": thinking_level,
                "video_processing": video_processing,
                "video_fps": video_fps,
                "input_tokens": inp,
                "cached_tokens": cached,
                "cache_hit_ratio": cache_ratio,
                "output_tokens": out,
                "thought_tokens": thought,
                "billed_output_tokens": billed_out,
                "thought_ratio": thought_ratio,
                "duration_ms": event.get("duration_ms"),
                "ts": event.get("ts"),
                "tune_hint": tune_hint,
            }
        )

    by_model: list[dict[str, Any]] = []
    for bucket in buckets.values():
        total_input = bucket["total_input_tokens"]
        total_cached = bucket["total_cached_tokens"]
        total_output = bucket["total_output_tokens"]
        total_thought = bucket["total_thought_tokens"]
        total_billed = total_output + total_thought
        by_model.append(
            {
                "model": bucket["model"],
                "runs": bucket["runs"],
                "total_input_tokens": total_input,
                "total_cached_tokens": total_cached,
                "cache_hit_ratio": (
                    round(total_cached / total_input, 4)
                    if total_input > 0
                    else 0.0
                ),
                "total_output_tokens": total_output,
                "total_thought_tokens": total_thought,
                "total_billed_output_tokens": total_billed,
                "thought_ratio": (
                    round(total_thought / total_billed, 4)
                    if total_billed > 0
                    else 0.0
                ),
            }
        )

    by_model.sort(key=lambda item: (-item["runs"], item["model"]))
    total_input = sum(item["total_input_tokens"] for item in by_model)
    total_cached = sum(item["total_cached_tokens"] for item in by_model)
    total_output = sum(item["total_output_tokens"] for item in by_model)
    total_thought = sum(item["total_thought_tokens"] for item in by_model)
    total_billed = total_output + total_thought
    turn1 = turn_counts["turn1"]
    followup = turn_counts["followup"]
    return {
        "total_runs": matching_count,
        "by_model": by_model,
        "recent_scenes": recent_scenes[:30],
        "total_input_tokens": total_input,
        "total_cached_tokens": total_cached,
        "cache_hit_ratio": round(total_cached / total_input, 4) if total_input > 0 else 0.0,
        "total_output_tokens": total_output,
        "total_thought_tokens": total_thought,
        "total_billed_output_tokens": total_billed,
        "thought_ratio": round(total_thought / total_billed, 4) if total_billed > 0 else 0.0,
        "scope": scope,
        "episode": active_episode,
        "turn1_runs": turn1["runs"],
        "turn1_cache_hit_ratio": (
            round(turn1["cached"] / turn1["input"], 4) if turn1["input"] > 0 else 0.0
        ),
        "followup_runs": followup["runs"],
        "followup_cache_hit_ratio": (
            round(followup["cached"] / followup["input"], 4) if followup["input"] > 0 else 0.0
        ),
    }


def _active_slots(state: dict[str, Any], maximum: int) -> int:
    value = state.get("active_owners", state.get("active_slots", state.get("slots", 0)))
    if isinstance(value, (list, dict)):
        return min(maximum, len(value))
    return min(maximum, _count(value))


def read_guard_telemetry() -> dict[str, Any]:
    """Read only allowlisted telemetry; credentials are never returned."""
    try:
        home = Path.home() / ".gemini"
        primary = _load_object(home / "primary_api_guard_state.json")
        secondary_api = _load_object(home / "secondary_api_guard_state.json")
    except (OSError, RuntimeError):
        primary, secondary_api = {}, {}
    now = time.time()
    hour = datetime.now(_BJ).hour
    try:
        from tools.openai_api_guard.guard import (
            DEFAULT_MAX_CONCURRENCY as _PRIMARY_DEFAULT_CONC,
            HARD_MAX_CONCURRENCY as _PRIMARY_HARD_MAX_CONC,
            OpenAIApiGuardConfig,
        )
        primary_limit = OpenAIApiGuardConfig.from_env().max_concurrency
        primary_hard_max = _PRIMARY_HARD_MAX_CONC
    except Exception:
        primary_limit = 100
        primary_hard_max = 100
    try:
        from tools.secondary_api_guard.policy import HARD_SECONDARY_MAX_CONCURRENCY as _SECONDARY_API_HARD_MAX
        secondary_api_limit = int(_SECONDARY_API_HARD_MAX)
    except Exception:
        secondary_api_limit = 5
    active = _active_slots(primary, primary_limit)
    cooldown_until = _number(primary.get("cooldown_until"))
    cooldown = max(0.0, cooldown_until - now)
    circuit_until = _number(
        secondary_api.get("circuit_open_until", secondary_api.get("circuit_until"))
    )
    return {
        "primary_api": {
            "max_concurrency": primary_limit,
            "hard_max_concurrency": primary_hard_max,
            "active_slots": active,
            "available_slots": max(0, primary_limit - active),
            "cooldown_remaining_sec": round(cooldown, 3),
            "consecutive_429": _count(primary.get("consecutive_429")),
            "total_requests": _count(primary.get("total_requests")),
            "total_429": _count(primary.get("total_429")),
            "shared_workers": ["gpt_api"],
            "official_gemini_isolated": not bool(
                os.environ.get("GOOGLE_GEMINI_BASE_URL", "").strip()
            ),
            "openai_key_set": bool(os.environ.get("OPENAI_API_KEY", "").strip()),
            "gemini_relay_key_set": bool(
                os.environ.get("GEMINI_RELAY_API_KEY", "").strip()
            ),
        },
        "secondary_api": {
            "beijing_hour": hour,
            "is_peak_banned": hour >= 15,
            "window_label": (
                "configurable_peak_window 北京时间（禁用）"
                if hour >= 15
                else "00:00-15:00 北京时间（可用）"
            ),
            "circuit_open": (
                secondary_api.get("circuit_open") is True or circuit_until > now
            ),
            "active_slots": _active_slots(secondary_api, secondary_api_limit),
            "max_concurrency": secondary_api_limit,
        },
    }


def _scene_summary(source: Any) -> dict[str, Any]:
    summary: dict[str, Any] = {"total": 0, "completed": 0, "current": None}
    if not isinstance(source, dict):
        return summary
    w3 = source.get("w3")
    if isinstance(w3, dict) and isinstance(w3.get("expected"), list):
        expected = w3.get("expected") or []
        completed_ids = (
            w3.get("completed_ids")
            if isinstance(w3.get("completed_ids"), list)
            else []
        )
        pending_ids = (
            w3.get("pending_ids")
            if isinstance(w3.get("pending_ids"), list)
            else []
        )
        summary["total"] = len(expected)
        summary["completed"] = min(len(completed_ids), len(expected))
        if pending_ids and isinstance(pending_ids[0], str):
            summary["current"] = sanitize_text(pending_ids[0], max_len=64)
        return summary
    scenes = source.get("scenes", source.get("scene_progress"))
    if isinstance(scenes, dict):
        summary["total"] = _count(scenes.get("total"))
        summary["completed"] = _count(scenes.get("completed"))
        current = scenes.get("current")
    elif isinstance(scenes, list):
        summary["total"] = len(scenes)
        current = None
        for index, scene in enumerate(scenes):
            if not isinstance(scene, dict):
                continue
            status = scene.get("status")
            if status in ("done", "completed", "complete"):
                summary["completed"] += 1
            elif current is None and status in ("running", "in_progress"):
                current = scene.get("id", scene.get("name", index + 1))
    else:
        summary["total"] = _count(source.get("total_scenes"))
        summary["completed"] = _count(source.get("completed_scenes"))
        current = source.get("current_scene")
    summary["completed"] = min(summary["completed"], summary["total"])
    if isinstance(current, str):
        summary["current"] = sanitize_text(current)
    elif isinstance(current, int) and not isinstance(current, bool):
        summary["current"] = current
    return summary


def _format_last_stop(raw_stop: Any) -> str | None:
    if raw_stop is None:
        return None
    if isinstance(raw_stop, str):
        cleaned = sanitize_text(raw_stop, max_len=400).strip()
        return cleaned or None
    if isinstance(raw_stop, dict):
        parts = [
            str(raw_stop.get(k)).strip()
            for k in ("stage", "code", "reason", "message")
            if raw_stop.get(k)
        ]
        # Avoid repeating identical reason/message.
        deduped: list[str] = []
        for p in parts:
            if p not in deduped:
                deduped.append(p)
        if deduped:
            return sanitize_text(" · ".join(deduped), max_len=400)
    return None


def _compact_last_stop_detail(raw_stop: Any) -> dict[str, Any] | None:
    if raw_stop is None:
        return None
    if isinstance(raw_stop, str):
        cleaned = sanitize_text(raw_stop, max_len=600).strip()
        return {"code": "STOP", "reason": cleaned} if cleaned else None
    if not isinstance(raw_stop, dict):
        return None
    out: dict[str, Any] = {}
    for key, limit in (
        ("code", 80),
        ("stage", 120),
        ("task_id", 120),
        ("reason", 600),
        ("message", 600),
        ("at", 64),
        ("stop_record", 400),
        ("actionable_hint", 400),
        ("suggested_command", 500),
    ):
        val = raw_stop.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = sanitize_text(val.strip(), max_len=limit)
    if "can_retry" in raw_stop:
        out["can_retry"] = bool(raw_stop.get("can_retry"))
    if raw_stop.get("details") is not None:
        try:
            out["details"] = _clean_json(raw_stop["details"])
        except (ValueError, RecursionError):
            out["details"] = sanitize_text(str(raw_stop["details"]), max_len=1000)
    if isinstance(raw_stop.get("lock_owner"), dict):
        try:
            out["lock_owner"] = _clean_json(raw_stop["lock_owner"])
        except (ValueError, RecursionError):
            pass
    if isinstance(raw_stop.get("log_tail"), list):
        out["log_tail"] = [
            sanitize_text(str(line), max_len=400)
            for line in raw_stop["log_tail"][-20:]
        ]
    return out or None


def _compact_task(raw_task: Any) -> dict[str, Any] | None:
    if not isinstance(raw_task, dict):
        return None
    return {
        "task_id": sanitize_text(str(raw_task.get("task_id") or ""), max_len=120)
        or None,
        "stage": sanitize_text(str(raw_task.get("stage") or ""), max_len=64)
        or None,
        "mode": sanitize_text(str(raw_task.get("mode") or ""), max_len=64)
        or None,
        "backend": sanitize_text(str(raw_task.get("backend") or ""), max_len=64)
        or None,
        "scope": sanitize_text(str(raw_task.get("scope") or ""), max_len=64)
        or None,
        "reply_present": bool(raw_task.get("reply_present")),
    }


_PART_RE = re.compile(r"\.p(\d+)of(\d+)$", re.IGNORECASE)
_CHUNK_RE = re.compile(r"\.c(\d+)of(\d+)$", re.IGNORECASE)
_SCOPE_ID_RE = re.compile(r"^(?:stage_a|ms_\d+)$")


def _compact_active_job(raw_job: Any) -> dict[str, Any] | None:
    if not isinstance(raw_job, dict):
        return None
    elapsed = _number(raw_job.get("elapsed_sec"), default=-1.0)
    return {
        "action": sanitize_text(str(raw_job.get("action") or ""), max_len=64) or None,
        "started_at": sanitize_text(str(raw_job.get("started_at") or ""), max_len=64) or None,
        "elapsed_sec": round(elapsed, 1) if elapsed >= 0 else None,
        "stage": sanitize_text(str(raw_job.get("stage") or ""), max_len=64) or None,
    }


def _checkpoint_subpart_progress(
    cp_steps: dict[str, Any], prefix: str
) -> tuple[int, int, str | None]:
    """Summarize sub-parts like p1_audit.stage_a.p01of07 or w2.p01of07."""
    done = 0
    total = 0
    latest_part: str | None = None
    best_idx = -1
    for name, rec in cp_steps.items():
        if not isinstance(name, str) or not name.startswith(prefix) or not isinstance(rec, dict):
            continue
        m = _PART_RE.search(name) or _CHUNK_RE.search(name)
        if not m:
            continue
        idx, tot = int(m.group(1)), int(m.group(2))
        total = max(total, tot)
        if rec.get("status") == "COMPLETE":
            done += 1
        if idx > best_idx:
            best_idx = idx
            latest_part = name
    return done, total, latest_part


def _build_episode_progress(
    *,
    state: dict[str, Any],
    checkpoint: dict[str, Any],
    bible: dict[str, Any],
    pipeline: list[dict[str, Any]],
    scenes: dict[str, Any],
    current_task: dict[str, Any] | None,
    active_job: dict[str, Any] | None,
    last_stop_str: str | None,
) -> dict[str, Any]:
    cp_steps = checkpoint.get("steps") if isinstance(checkpoint.get("steps"), dict) else {}
    bible_scopes: list[str] = []
    if isinstance(bible, dict) and isinstance(bible.get("micro_scenes"), list):
        for item in bible["micro_scenes"]:
            if not isinstance(item, dict):
                continue
            sid = item.get("micro_scene_id") or item.get("id")
            if isinstance(sid, str) and _SCOPE_ID_RE.fullmatch(sid):
                bible_scopes.append(sid)

    # Refresh W3 scenes from live checkpoint when ext_state.json is missing or stale.
    has_cp_w3 = (
        any(isinstance(k, str) and k.startswith("w3.") for k in cp_steps)
        or (isinstance(cp_steps.get("p1_validate"), dict) and cp_steps["p1_validate"].get("status") == "COMPLETE")
    )
    if bible_scopes and has_cp_w3:
        cp_done_ids = [
            s for s in bible_scopes
            if isinstance(cp_steps.get(f"w3.{s}"), dict)
            and cp_steps[f"w3.{s}"].get("status") == "COMPLETE"
        ]
        cp_pending_ids = [s for s in bible_scopes if s not in cp_done_ids]
        if (
            scenes["total"] == 0
            or len(cp_done_ids) > scenes["completed"]
            or len(bible_scopes) != scenes["total"]
        ):
            scenes["total"] = len(bible_scopes)
            scenes["completed"] = len(cp_done_ids)
            scenes["current"] = sanitize_text(cp_pending_ids[0], max_len=64) if cp_pending_ids else None

    # Enrich p1_audit detail with active sub-part counts (e.g. stage_a 1/7 块).
    audit_sub_label = ""
    audit_sub_step: str | None = None
    audit_sub_done = 0
    audit_sub_total = 0
    if cp_steps:
        audit_scopes = ["stage_a", *bible_scopes] if bible_scopes else ["stage_a"]
        for scope in audit_scopes:
            scope_rec = cp_steps.get(f"p1_audit.{scope}")
            if isinstance(scope_rec, dict) and scope_rec.get("status") == "COMPLETE":
                continue
            p_done, p_total, _ = _checkpoint_subpart_progress(cp_steps, f"p1_audit.{scope}.")
            if p_total > 0:
                audit_sub_done, audit_sub_total = p_done, p_total
                audit_sub_label = f"{scope} {p_done}/{p_total} 块"
                next_idx = min(p_total, p_done + 1)
                audit_sub_step = f"p1_audit.{scope}.p{next_idx:02d}of{p_total:02d}"
                break

    for step in pipeline:
        if step.get("id") == "p1_audit" and audit_sub_label:
            base = step.get("detail") or ""
            if audit_sub_label not in base:
                step["detail"] = sanitize_text(
                    f"{base} · {audit_sub_label}" if base else audit_sub_label,
                    max_len=120,
                )

    total_stages = len(pipeline)
    done_stages = sum(1 for item in pipeline if item.get("status") == "done")
    active_pipe = next(
        (
            item
            for item in pipeline
            if item.get("status") in ("active", "awaiting", "repair", "rejected", "blocked")
        ),
        None,
    )
    if active_pipe is None:
        active_pipe = next((item for item in pipeline if item.get("status") != "done"), None)
    if active_pipe is None and pipeline:
        active_pipe = pipeline[-1]

    cur_stage_id = active_pipe.get("id") if active_pipe else None
    cur_stage_label = active_pipe.get("label") if active_pipe else None
    cur_stage_status = active_pipe.get("status") if active_pipe else "pending"

    stage_completed = 0
    stage_total = 0
    stage_fraction = 0.0
    if cur_stage_id == "w3" and scenes["total"] > 0:
        stage_completed = scenes["completed"]
        stage_total = scenes["total"]
        stage_fraction = stage_completed / stage_total
    elif cur_stage_id == "w2" and cp_steps:
        w2_done, w2_total, _ = _checkpoint_subpart_progress(cp_steps, "w2.")
        if w2_total > 0:
            stage_completed, stage_total = w2_done, w2_total
            stage_fraction = w2_done / w2_total
    elif cur_stage_id == "p1_audit":
        audit_scopes = ["stage_a", *bible_scopes] if bible_scopes else ["stage_a"]
        done_scopes = sum(
            1
            for s in audit_scopes
            if isinstance(cp_steps.get(f"p1_audit.{s}"), dict)
            and cp_steps[f"p1_audit.{s}"].get("status") == "COMPLETE"
        )
        if audit_scopes:
            stage_completed = done_scopes
            stage_total = len(audit_scopes)
            sub_frac = (audit_sub_done / audit_sub_total) if audit_sub_total > 0 else 0.0
            stage_fraction = min(1.0, (done_scopes + sub_frac) / len(audit_scopes))

    if total_stages > 0:
        if done_stages >= total_stages:
            overall_pct = 100.0
        else:
            overall_pct = round(
                min(99.9, max(0.0, ((done_stages + stage_fraction) / total_stages) * 100.0)),
                1,
            )
    elif scenes["total"] > 0:
        overall_pct = round((scenes["completed"] / scenes["total"]) * 100.0, 1)
    else:
        overall_pct = 0.0

    # Determine the most specific active step name.
    pending_step = next(
        (
            name
            for name, rec in cp_steps.items()
            if isinstance(name, str) and isinstance(rec, dict) and rec.get("pending_submission")
        ),
        None,
    )
    raw_stop = state.get("last_stop")
    if not isinstance(raw_stop, dict) and isinstance(checkpoint.get("last_stop"), dict):
        raw_stop = checkpoint.get("last_stop")
    stop_stage = (
        sanitize_text(str(raw_stop.get("task_id") or raw_stop.get("stage") or ""), max_len=120)
        if isinstance(raw_stop, dict)
        else ""
    )
    current_step: str | None = None
    if current_task and current_task.get("task_id"):
        current_step = current_task["task_id"]
    elif pending_step:
        current_step = sanitize_text(pending_step, max_len=120)
    elif stop_stage and last_stop_str:
        current_step = stop_stage
    elif cur_stage_id == "p1_audit" and audit_sub_step:
        current_step = audit_sub_step
    elif cur_stage_id == "w3" and scenes.get("current"):
        current_step = f"w3.{scenes['current']}" if not str(scenes["current"]).startswith("w3.") else str(scenes["current"])
    elif cur_stage_id:
        current_step = cur_stage_id

    busy = bool(state.get("busy"))
    external_lock = state.get("external_lock") if isinstance(state.get("external_lock"), dict) else None
    ext_locked = bool(external_lock and external_lock.get("locked"))
    visual_rejections = state.get("visual_rejections") if isinstance(state.get("visual_rejections"), list) else []
    if busy:
        state_label = "后台推进中"
    elif ext_locked:
        state_label = "外部进程推进中"
    elif current_task:
        state_label = "盲审返工中" if current_task.get("mode") == "visual_repair" else "等待人工回执"
    elif visual_rejections:
        state_label = f"盲审退回待修 ({len(visual_rejections)})"
    elif last_stop_str:
        state_label = "停机告警"
    elif total_stages > 0 and done_stages == total_stages:
        state_label = "P1 已完成"
    elif total_stages > 0:
        state_label = "就绪待推进"
    else:
        state_label = "未加载剧集"

    stage_detail = (active_pipe.get("detail") if active_pipe else "") or audit_sub_label
    if not stage_detail and stage_total > 0:
        unit = "场" if cur_stage_id == "w3" else "块"
        stage_detail = f"{stage_completed}/{stage_total} {unit}"

    cp_updated = checkpoint.get("updated_at")
    return {
        "overall_pct": overall_pct,
        "done_stages": done_stages,
        "total_stages": total_stages,
        "current_stage_id": cur_stage_id,
        "current_stage_label": cur_stage_label,
        "current_stage_status": cur_stage_status,
        "current_step": current_step,
        "stage_completed": stage_completed,
        "stage_total": stage_total,
        "stage_detail": sanitize_text(stage_detail, max_len=120),
        "state_label": state_label,
        "elapsed_sec": active_job.get("elapsed_sec") if active_job else None,
        "checkpoint_updated_at": sanitize_text(cp_updated, max_len=64) if isinstance(cp_updated, str) and cp_updated else None,
    }


def build_board_snapshot(
    desk: Any = None,
    *,
    events_path: Path | None = None,
    limit: int = 80,
    episodes: list[dict[str, Any]] | None = None,
    active_episode: str | None = None,
    project_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build cards from the entire folded journal, independently of event limit."""
    _validate_limit(limit)
    state: dict[str, Any] = {}
    external: dict[str, Any] = {}
    checkpoint: dict[str, Any] = {}
    bible: dict[str, Any] = {}
    if desk is not None:
        try:
            candidate = desk.state()
            if isinstance(candidate, dict):
                state = candidate
        except Exception:
            pass
        try:
            handoff_dir = Path(desk.paths.handoff_dir)
            external = _load_object(handoff_dir / "ext_state.json")
            checkpoint = _load_object(handoff_dir / "autopilot" / "checkpoint.json")
        except Exception:
            pass
        try:
            bible = _load_object(Path(desk.paths.work_dir) / "episode_director_bible.json")
        except Exception:
            pass

    raw_episode = state.get("episode", state.get("episode_name"))
    ep_name: str | None = None
    if isinstance(raw_episode, str):
        ep_name = sanitize_text(raw_episode, max_len=160)
    elif isinstance(raw_episode, dict):
        name = raw_episode.get("name", raw_episode.get("episode_name"))
        if isinstance(name, str):
            ep_name = sanitize_text(name, max_len=160)

    raw_pipeline = state.get("pipeline")
    pipeline: list[dict[str, Any]] = []
    if isinstance(raw_pipeline, list):
        for item in raw_pipeline:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or item.get("id") or "")
            pipeline.append(
                {
                    "key": sanitize_text(key, max_len=64),
                    "id": sanitize_text(key, max_len=64),
                    "label": sanitize_text(
                        str(item.get("label") or key), max_len=64
                    ),
                    "status": sanitize_text(
                        str(item.get("status") or "pending"), max_len=32
                    ),
                    "detail": sanitize_text(
                        str(item.get("detail") or ""), max_len=120
                    ),
                }
            )

    opts = state.get("options") if isinstance(state.get("options"), dict) else {}
    sidepanel = (
        state.get("sidepanel_info")
        if isinstance(state.get("sidepanel_info"), dict)
        else {}
    )
    work_dir = state.get("work_dir")
    desk_url = sidepanel.get("url") or (
        getattr(desk, "url", None) if desk is not None else None
    )
    scenes = _scene_summary(
        external or (raw_episode if isinstance(raw_episode, dict) else state)
    )
    current_task = _compact_task(state.get("current_task"))
    active_job = _compact_active_job(state.get("active_job"))
    raw_last_stop = state.get("last_stop")
    if raw_last_stop is None and isinstance(checkpoint.get("last_stop"), dict):
        raw_last_stop = checkpoint.get("last_stop")
    last_stop_str = _format_last_stop(raw_last_stop)
    last_stop_detail = _compact_last_stop_detail(raw_last_stop)
    raw_ext_lock = state.get("external_lock")
    external_lock = (
        _clean_json(raw_ext_lock)
        if isinstance(raw_ext_lock, dict) and raw_ext_lock.get("locked")
        else None
    )
    progress = _build_episode_progress(
        state=state,
        checkpoint=checkpoint,
        bible=bible,
        pipeline=pipeline,
        scenes=scenes,
        current_task=current_task,
        active_job=active_job,
        last_stop_str=last_stop_str,
    )
    if scenes["current"] is None and current_task and current_task.get("task_id"):
        scenes["current"] = current_task["task_id"]

    episode: dict[str, Any] = {
        "name": ep_name,
        "work_dir": sanitize_text(str(work_dir), max_len=400)
        if work_dir
        else None,
        "account": sanitize_text(str(opts.get("account") or ""), max_len=32)
        or None,
        "busy": bool(state.get("busy")),
        "read_only": bool(state.get("read_only_pilot")),
        "desk_url": sanitize_text(str(desk_url), max_len=120)
        if desk_url
        else None,
        "pipeline": pipeline,
        "current_task": current_task,
        "active_job": active_job,
        "external_lock": external_lock,
        "scenes": scenes,
        "progress": progress,
        "last_stop": last_stop_str,
        "last_stop_detail": last_stop_detail,
    }

    events = _read_folded(_events_path(events_path))
    cards: list[dict[str, Any]] = []
    for worker in WORKER_CATALOG:
        matching = [event for event in events if event.get("worker") == worker["id"]]
        latest = matching[0] if matching else {}
        latest_ts_num = _timestamp_key(latest.get("ts")) if matching else 0.0
        active_running = [
            event
            for event in matching
            if event.get("status") == "running"
            and (
                event is latest
                or (latest_ts_num - _timestamp_key(event.get("ts"))) <= 3600.0
            )
        ]
        primary = active_running[0] if active_running else latest
        status = (
            "running"
            if active_running
            else (primary.get("status", "idle") if matching else "idle")
        )
        model = primary.get("model")
        cards.append(
            {
                "id": worker["id"],
                "name": worker["name"],
                "channel": worker["channel"],
                "duty": worker["duty"],
                "model": model
                if isinstance(model, str) and model
                else worker["default_model"],
                "status": status
                if isinstance(status, str)
                and (status in _STATUSES or status == "idle")
                else "idle",
                "last_title": primary.get("title", ""),
                "last_task": primary.get("task", ""),
                "last_stage": primary.get("stage"),
                "last_output_preview": sanitize_text(
                    str(primary.get("output_preview") or ""), max_len=240
                ),
                "last_ts": primary.get("ts"),
                "last_started_ts": primary.get("started_ts") or primary.get("ts"),
                "last_duration_ms": primary.get("duration_ms"),
                "running_count": len(active_running),
                "done_count": sum(
                    event.get("status") == "done" for event in matching
                ),
                "runs_count": len(matching),
                "error_count": sum(
                    event.get("status") == "error" for event in matching
                ),
            }
        )

    worker_summary = {
        "total": len(cards),
        "running": sum(1 for item in cards if item["status"] == "running"),
        "done": sum(1 for item in cards if item["status"] == "done"),
        "error": sum(1 for item in cards if item["status"] == "error"),
        "waiting": sum(1 for item in cards if item["status"] == "waiting"),
        "info": sum(1 for item in cards if item["status"] == "info"),
        "idle": sum(1 for item in cards if item["status"] == "idle"),
        "active_workers": [item["id"] for item in cards if item["status"] == "running"],
    }

    logs: list[Any] = []
    raw_logs = state.get("desk_logs", state.get("logs", []))
    if isinstance(raw_logs, list):
        for item in raw_logs[-limit:] if limit else []:
            try:
                logs.append(_clean_json(item))
            except (ValueError, RecursionError):
                continue
    if episodes is None and desk is not None:
        try:
            registry = getattr(desk, "_registry", None)
            if registry is not None:
                episodes = registry.list_episodes(current_episode=desk.paths.episode)
                if active_episode is None:
                    active_episode = registry.active_episode
                if project_dir is None:
                    project_dir = registry.project_dir
            else:
                from ext_collab.multi_episode import list_standalone_episodes
                episodes = list_standalone_episodes(desk)
        except Exception:
            episodes = []
    episodes = _clean_json(episodes or [])
    if active_episode is None and desk is not None:
        active_episode = getattr(getattr(desk, "paths", None), "episode", None)
    if project_dir is None and desk is not None:
        project_dir = getattr(getattr(desk, "paths", None), "project_dir", None)
    return {
        "ok": True,
        "now_iso": bj_now_iso(),
        "mode": {
            "name": "agy_local_board",
            "label": "AGY 主控 + 本地看板（OpenAgents 已弃用）",
            "openagents_deprecated": True,
            "token_cost_note": "本地看板轮询 0 Token",
        },
        "episode": episode,
        "project_dir": sanitize_text(str(project_dir)) if project_dir is not None else None,
        "active_episode": sanitize_text(str(active_episode)) if active_episode is not None else None,
        "episodes": episodes,
        "guards": read_guard_telemetry(),
        "workers": cards,
        "worker_summary": worker_summary,
        "events": events[:limit],
        "desk_logs": logs,
        "gemini_official_telemetry": _build_gemini_official_telemetry(events, active_episode=active_episode),
    }


def handle_board_post(
    body: dict[str, Any],
    *,
    episode_name: str | None = None,
    events_path: Path | None = None,
) -> dict[str, Any]:
    """Dispatch a validated note or clear request; filesystem errors propagate."""
    if not isinstance(body, dict):
        raise ValueError("body must be an object")
    action = body.get("action")
    if action == "clear":
        return clear_board_events(events_path)
    if action != "note":
        raise ValueError("action must be 'note' or 'clear'")
    title = body.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("note title must be a non-empty string")
    event = append_board_event(
        worker=body.get("worker", "agy_master"),
        status=body.get("status", "info"),
        title=title,
        task=body.get("task", ""),
        model=body.get("model"),
        output_preview=body.get("output_preview", ""),
        artifacts=body.get("artifacts"),
        duration_ms=body.get("duration_ms"),
        tokens=body.get("tokens"),
        episode=body.get("episode", episode_name),
        stage=body.get("stage"),
        run_id=body.get("run_id"),
        path=events_path,
    )
    return {"ok": True, "event": event}
