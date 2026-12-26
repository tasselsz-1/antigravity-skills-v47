from __future__ import annotations

import hashlib
import json
import math
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4


class AdapterErrorCode(StrEnum):
    AUTH_REQUIRED = "AUTH_REQUIRED"
    CAPTCHA_DETECTED = "CAPTCHA_DETECTED"
    RATE_LIMITED = "RATE_LIMITED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
    UPLOAD_FAILED = "UPLOAD_FAILED"
    UPLOAD_TIMEOUT = "UPLOAD_TIMEOUT"
    GENERATION_TIMEOUT = "GENERATION_TIMEOUT"
    SELECTOR_BROKEN = "SELECTOR_BROKEN"
    CONTENT_REFUSED = "CONTENT_REFUSED"
    JSON_EXTRACT_FAILED = "JSON_EXTRACT_FAILED"
    SUBMISSION_UNCERTAIN = "SUBMISSION_UNCERTAIN"
    USER_CANCELLED = "USER_CANCELLED"
    DEPENDENCY_MISSING = "DEPENDENCY_MISSING"
    RESOURCE_BUSY = "RESOURCE_BUSY"
    AWAITING_HUMAN_REPLY = "AWAITING_HUMAN_REPLY"


class AdapterStopError(RuntimeError):
    def __init__(
        self, code: AdapterErrorCode, message: str, *,
        retryable_candidate: bool = False, debug_screenshot: str | None = None,
        session_url: str | None = None, session: SessionHandle | None = None,
        details: Any = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable_candidate = retryable_candidate
        self.debug_screenshot = debug_screenshot
        self.session_url = session_url
        self.session = session
        self.details = details


@dataclass(frozen=True)
class SessionHandle:
    backend_id: str
    url: str
    user_count: int = 0
    answer_count: int = 0
    model: str | None = None
    corrections: int = 0


@dataclass(frozen=True)
class AdapterRequest:
    task_id: str
    stage: str
    prompt_text: str
    attachments: list[Path]
    expected_json_blocks: int | tuple[int, ...] = 1
    model_hint: str | None = None
    timeout_sec: float = 300
    debug_dir: Path | None = None
    expected_output: Path | None = None
    on_submission: Callable[[dict[str, Any]], None] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AdapterResponse:
    raw_text: str
    json_blocks: list[dict[str, Any]]
    agent_name: str
    run_id: str
    artifacts: dict[str, str] = field(default_factory=dict)
    session: SessionHandle | None = None
    model: str | None = None


class BaseAdapter(ABC):
    backend_id: str

    @abstractmethod
    def run(self, req: AdapterRequest, session: SessionHandle | None = None) -> AdapterResponse:
        ...

    def follow_up(
        self, session: SessionHandle, correction_prompt: str, req: AdapterRequest,
    ) -> AdapterResponse:
        raise AdapterStopError(AdapterErrorCode.USER_CANCELLED, "此适配器不支持会话内修正")

    @abstractmethod
    def doctor(self) -> dict[str, Any]:
        ...

    def close(self) -> None:
        pass


def new_run_id() -> str:
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{now}_{uuid4().hex}"


def strict_json(text: str) -> Any:
    def unique_pairs(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"重复 JSON 键 {key!r}")
            obj[key] = value
        return obj

    def invalid_constant(value):
        raise ValueError(f"非法 JSON 常量 {value}")

    def finite_float(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("JSON 数值溢出")
        return result

    return json.loads(text, object_pairs_hook=unique_pairs, parse_constant=invalid_constant,
                      parse_float=finite_float)


_FENCE = chr(96) * 3
_FENCE_OPEN_RE = re.compile(rf"^[ \t]*{_FENCE}json[ \t]*\r?$", re.IGNORECASE)
_FENCE_CLOSE_RE = re.compile(rf"^[ \t]*{_FENCE}[ \t]*\r?$")


def _scan_json_fenced_blocks(text: str) -> list[tuple[int, int, str]]:
    """Find ```json ... ``` blocks without closing prematurely on triple backticks inside JSON strings."""
    lines = text.splitlines(keepends=True)
    results: list[tuple[int, int, str]] = []
    pos = 0
    idx = 0
    total = len(lines)
    while idx < total:
        line = lines[idx]
        if _FENCE_OPEN_RE.match(line):
            start_offset = pos
            pos += len(line)
            idx += 1
            body_chunks: list[str] = []
            in_string = False
            escape = False
            brace_depth = 0
            saw_open_brace = False
            closed = False
            fallback_close: tuple[int, int, int] | None = None
            while idx < total:
                cur = lines[idx]
                if _FENCE_CLOSE_RE.match(cur):
                    if not in_string and (brace_depth <= 0 or not saw_open_brace):
                        end_offset = pos + len(cur)
                        results.append((start_offset, end_offset, "".join(body_chunks)))
                        pos = end_offset
                        idx += 1
                        closed = True
                        break
                    fallback_close = (idx, pos + len(cur), len(body_chunks))
                body_chunks.append(cur)
                for ch in cur:
                    if in_string:
                        if escape:
                            escape = False
                        elif ch == "\\":
                            escape = True
                        elif ch == '"':
                            in_string = False
                    else:
                        if ch == '"':
                            in_string = True
                        elif ch in "{[":
                            brace_depth += 1
                            saw_open_brace = True
                        elif ch in "}]":
                            brace_depth -= 1
                pos += len(cur)
                idx += 1
            if not closed and fallback_close is not None:
                fb_idx, fb_end, fb_len = fallback_close
                results.append((start_offset, fb_end, "".join(body_chunks[:fb_len])))
                pos = fb_end
                idx = fb_idx + 1
            continue
        pos += len(line)
        idx += 1
    return results
_REFUSAL_PATTERNS = (
    re.compile(r"我是一个文本\s*AI.*?(?:超出|无法|不能|没办法)", re.I | re.S),
    re.compile(r"(?:身为|作为|我只是)一个语言模型.*?(?:没办法|无法|不能|帮不了)", re.I | re.S),
    re.compile(r"(?:这)?超出了我的能力范围", re.I),
    re.compile(r"(?:没办法|无法|没法)(?:为您)?提供这方面的帮助", re.I),
    re.compile(r"由于程序代码的局限.*?(?:没法|无法|不能|办不到)", re.I | re.S),
    re.compile(r"I(?:'m| am) (?:a text-based AI|just a language model).*?(?:outside of my capabilities|can(?:'t|not) help|cannot assist)", re.I | re.S),
    re.compile(r"I can(?:'t|not) help with that|I cannot assist with that", re.I),
)


def detect_model_refusal(text: str) -> str | None:
    """Detect short non-JSON policy/capability refusal replies so we stop clearly instead of blind-retrying."""
    cleaned = str(text or "").strip()
    if not cleaned or len(cleaned) > 400:
        return None
    if "{" in cleaned or f"{_FENCE}json" in cleaned.lower():
        return None
    if any(pat.search(cleaned) for pat in _REFUSAL_PATTERNS):
        return re.sub(r"\s+", " ", cleaned)[:240]
    return None


def extract_json_blocks(text: str, expected: int | tuple[int, ...] = 1, *, allow_polite_prefix: bool = False) -> list[dict[str, Any]]:
    counts = (expected,) if isinstance(expected, int) else expected
    try:
        text = text.strip()
        spans = _scan_json_fenced_blocks(text)
        if spans:
            residue_parts: list[str] = []
            cursor = 0
            for start, end, _ in spans:
                residue_parts.append(text[cursor:start])
                cursor = end
            residue_parts.append(text[cursor:])
            residue = "".join(residue_parts)
            prefix, suffix = text[:spans[0][0]].strip(), text[spans[-1][1]:].strip()
            allowed_prefix = (allow_polite_prefix and counts == (1,) and len(spans) == 1 and not suffix
                              and len(prefix) <= 96 and re.fullmatch(
                                  r"(?:好的[，,。 ]*)?(?:以下是(?:独立)?(?:审校|盲审|审核|质检)(?:结果|报告)|审校结果|Here (?:is|are) the (?:audit|review) results?)[：:。]?",
                                  prefix, re.I))
            if residue.strip() and not allowed_prefix:
                raise ValueError("JSON 代码块之外存在文字或未闭合代码块")
            payloads = [body for _, _, body in spans]
        else:
            bare_match = re.fullmatch(rf"{_FENCE}[ \t]*\r?\n([\s\S]+?)\r?\n{_FENCE}", text)
            payloads = [bare_match.group(1).strip()] if bare_match else [text]
        if len(payloads) not in counts:
            raise ValueError(f"预期 JSON 块数量 {counts}，实际 {len(payloads)}")
        blocks = [strict_json(payload) for payload in payloads]
        if not all(isinstance(block, dict) for block in blocks):
            raise ValueError("每个 JSON 块的顶层必须是对象")
        return blocks
    except ValueError as exc:
        raise AdapterStopError(
            AdapterErrorCode.JSON_EXTRACT_FAILED, str(exc), retryable_candidate=True,
        ) from exc


def load_selectors_config(path: Path) -> tuple[dict[str, Any], str]:
    try:
        import yaml
    except ImportError as exc:
        raise AdapterStopError(
            AdapterErrorCode.DEPENDENCY_MISSING,
            r"缺少 PyYAML，请用 tools/ext_collab/.venv/Scripts/python.exe 运行 Chrome 命令",
        ) from exc
    try:
        raw = Path(path).read_bytes()
        config = yaml.safe_load(raw)
        if not isinstance(config, dict) or config.get("schema_version") != 1:
            raise ValueError("选择器配置须为 schema_version: 1")
        if not isinstance(config.get("profiles"), dict):
            raise ValueError("选择器配置缺少 profiles")
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise AdapterStopError(AdapterErrorCode.SELECTOR_BROKEN, str(exc)) from exc
    return config, hashlib.sha256(raw).hexdigest().upper()


def write_thought_summary_sidecar(
    req: AdapterRequest,
    *,
    backend_id: str,
    model: str | None,
    run_id: str,
    thinking_level: str | None,
    thought_text: str,
) -> str | None:
    """Persist Gemini thinking summary as a sidecar Markdown file without polluting JSON replies."""
    cleaned = (thought_text or "").strip()
    if not cleaned:
        return None
    if req.debug_dir is not None:
        thoughts_dir = Path(req.debug_dir).parent / "thoughts"
    elif req.expected_output is not None:
        thoughts_dir = Path(req.expected_output).parent / "_thoughts"
    else:
        return None
    from ext_collab.common import utc_now_iso, write_text_atomic

    safe_task = re.sub(r"[^A-Za-z0-9._-]+", "_", str(req.task_id or "task")).strip("_") or "task"
    out_path = thoughts_dir / f"{safe_task}_{run_id}.md"
    content = (
        f"# Thinking Summary — {req.task_id}\n\n"
        f"- **Backend**: `{backend_id}`\n"
        f"- **Model**: `{model or ''}`\n"
        f"- **Stage**: `{req.stage}`\n"
        f"- **Thinking Level**: `{thinking_level or 'default'}`\n"
        f"- **Run ID**: `{run_id}`\n"
        f"- **Recorded At (UTC)**: `{utc_now_iso()}`\n\n"
        "---\n\n"
        f"{cleaned}\n"
    )
    write_text_atomic(out_path, content)
    return str(out_path)
