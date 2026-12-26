"""Guarded GPT API (openai-compatible-gateway primary) + SecondaryAPI (api.secondary-gateway.example backup) runner for Supervisor MCP.

Hard compliance rules enforced here:
- Primary channel: OPENAI_API_KEY + OPENAI_BASE_URL (default https://api.openai.com/v1), model gpt-6.3-astra
  (batch default high; deep review supports max via /v1/responses SSE + low concurrency <= 3),
  strictly routed through tools.openai_api_guard (configurable shared pool and worker budget cross-process lock + FIFO + 429 backoff).
- Backup channel: SECONDARY_API_KEY + SECONDARY_API_BASE_URL (default https://api.secondary-gateway.example/v1), model gpt-6.1-sol,
  strictly routed through tools.secondary_api_guard (independent 5-slot lock + HARD Beijing configurable_peak_window peak block
  + non-peak speed probe & 10m degraded circuit breaker).
- Strict key isolation: SECONDARY_API_KEY never falls back to OPENAI_API_KEY and is never sent to openai-compatible-gateway.
- Deprecated gemini-relay is NEVER called.
- Secret zero-leakage: all errors, outputs, and status payloads are redacted.
"""

from __future__ import annotations

import base64
import concurrent.futures
import io
import json
import mimetypes
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable
from uuid import uuid4

from PIL import Image

from .config import SupervisorConfig, ensure_safe_path, redact_secrets

DEFAULT_OPENAI_MODEL = "gpt-6.3-astra"
DEFAULT_SECONDARY_API_MODEL = "gpt-6.1-sol"
DEFAULT_REASONING_EFFORT = "high"
DEFAULT_DEEP_REASONING_EFFORT = "max"
DEFAULT_MAX_EFFORT_TIMEOUT_SEC = 480.0
DEFAULT_MAX_EFFORT_CONCURRENCY = 3
DEFAULT_RESPONSES_MAX_OUTPUT_TOKENS = 20000

_VALID_BACKENDS = frozenset({"auto", "openai_api", "secondary_api"})
_VALID_EFFORTS = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})
_EFFORT_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<level>xhigh|high|medium|low|minimal|max)$", re.IGNORECASE)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)

_TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504, 520, 522, 524})
_RETRYABLE_OVERLOAD_TOKENS = ("gateway_queue_full", "server_error", "overloaded", "rate_limit", "too many requests")
_SECONDARY_API_MAX_IMAGE_BYTES = 1_000_000  # 1 MiB upstream ceiling minus safety margin
_OPENAI_MAX_IMAGE_BYTES = 6_000_000  # Keep base64 payloads reasonable for high-res boards
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})


class GptCallError(RuntimeError):
    """Structured error carrying HTTP status & fallback eligibility."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        fallback_eligible: bool = False,
        backend: str = "",
    ) -> None:
        super().__init__(redact_secrets(message))
        self.status_code = status_code
        self.fallback_eligible = fallback_eligible
        self.backend = backend


def _ensure_workspace_sys_path(workspace_root: Path) -> None:
    for candidate in (str(workspace_root), str(workspace_root / "tools")):
        if candidate not in sys.path:
            sys.path.insert(0, candidate)


def _normalize_effort(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if not cleaned or cleaned in {"none", "off", "false", "unspecified"}:
        return None
    if cleaned not in _VALID_EFFORTS:
        raise ValueError(f"无效 reasoning_effort: {value!r}（可选 minimal/low/medium/high/xhigh/max/none）")
    return cleaned


def _is_transient_overload_text(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(tok in lowered for tok in _RETRYABLE_OVERLOAD_TOKENS)


def _split_model_effort(
    model_raw: str | None,
    explicit_effort: str | None,
    *,
    default_model: str,
    model_env: str,
    default_effort: str | None = DEFAULT_REASONING_EFFORT,
) -> tuple[str, str | None]:
    raw = str(model_raw or os.environ.get(model_env) or default_model).strip()
    if not raw or len(raw) > 160 or any(ch.isspace() for ch in raw):
        raise ValueError(f"无效模型名: {raw!r}")
    suffix_effort: str | None = None
    m = _EFFORT_SUFFIX_RE.match(raw)
    if m:
        raw = m.group("base")
        suffix_effort = m.group("level").lower()
    if explicit_effort is not None and str(explicit_effort).strip():
        effort = _normalize_effort(explicit_effort)
    elif suffix_effort is not None:
        effort = _normalize_effort(suffix_effort)
    else:
        effort = _normalize_effort(default_effort)
    return raw, effort


def _encode_image_data_uri(path: Path, *, max_bytes: int, max_long_edge: int = 2048) -> tuple[str, dict[str, Any]]:
    if not path.is_file() or path.stat().st_size <= 0:
        raise ValueError(f"图片不存在或为空: {path}")
    if path.suffix.lower() not in _IMAGE_EXTS:
        raise ValueError(f"仅支持图片附件 ({', '.join(sorted(_IMAGE_EXTS))}): {path.name}")

    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    raw = path.read_bytes()
    orig_bytes = len(raw)

    # Fast path when already within byte ceiling and reasonably sized
    with Image.open(io.BytesIO(raw)) as img:
        orig_w, orig_h = img.size
        needs_resize = max(orig_w, orig_h) > max_long_edge
        needs_shrink = orig_bytes > max_bytes

        if not needs_resize and not needs_shrink:
            b64 = base64.b64encode(raw).decode("ascii")
            return f"data:{mime};base64,{b64}", {
                "filename": path.name,
                "orig_size": [orig_w, orig_h],
                "sent_size": [orig_w, orig_h],
                "bytes": orig_bytes,
                "mime": mime,
            }

        has_alpha = "A" in img.getbands() or (img.mode == "P" and "transparency" in img.info)
        if has_alpha:
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            work = bg
        else:
            work = img.convert("RGB")

        if needs_resize:
            scale = max_long_edge / float(max(orig_w, orig_h))
            work = work.resize(
                (max(64, int(orig_w * scale)), max(64, int(orig_h * scale))),
                Image.Resampling.LANCZOS,
            )

        best_bytes = b""
        best_size = list(work.size)
        for quality in (88, 82, 75, 68):
            buf = io.BytesIO()
            work.save(buf, format="JPEG", quality=quality, optimize=True)
            cand = buf.getvalue()
            best_bytes = cand
            if len(cand) <= max_bytes:
                b64 = base64.b64encode(cand).decode("ascii")
                return f"data:image/jpeg;base64,{b64}", {
                    "filename": path.name,
                    "orig_size": [orig_w, orig_h],
                    "sent_size": best_size,
                    "bytes": len(cand),
                    "mime": "image/jpeg",
                }

        cur = work
        for _ in range(6):
            cur = cur.resize(
                (max(64, int(cur.width * 0.85)), max(64, int(cur.height * 0.85))),
                Image.Resampling.LANCZOS,
            )
            buf = io.BytesIO()
            cur.save(buf, format="JPEG", quality=80, optimize=True)
            cand = buf.getvalue()
            best_bytes = cand
            best_size = list(cur.size)
            if len(cand) <= max_bytes:
                b64 = base64.b64encode(cand).decode("ascii")
                return f"data:image/jpeg;base64,{b64}", {
                    "filename": path.name,
                    "orig_size": [orig_w, orig_h],
                    "sent_size": best_size,
                    "bytes": len(cand),
                    "mime": "image/jpeg",
                }

    if len(best_bytes) > max_bytes:
        raise ValueError(f"图片压缩后仍超出上限 ({len(best_bytes)} > {max_bytes} bytes): {path.name}")
    b64 = base64.b64encode(best_bytes).decode("ascii")
    return f"data:image/jpeg;base64,{b64}", {
        "filename": path.name,
        "orig_size": [orig_w, orig_h],
        "sent_size": best_size,
        "bytes": len(best_bytes),
        "mime": "image/jpeg",
    }


def _parse_chat_sse_lines(lines: Iterable[str | bytes]) -> tuple[str, dict[str, int]]:
    pieces: list[str] = []
    usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    saw_done = False
    saw_finish = False
    fallback_content = ""
    data_lines: list[str] = []

    def _consume_payload(raw: str) -> None:
        nonlocal saw_done, saw_finish, fallback_content
        raw = raw.strip()
        if not raw:
            return
        if raw == "[DONE]":
            saw_done = True
            return
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(obj, dict):
            return
        if obj.get("error"):
            err = obj["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise GptCallError(f"OpenAI SSE 错误: {msg}", fallback_eligible=True, backend="openai_api")
        meta = obj.get("usage")
        if isinstance(meta, dict):
            usage["prompt_tokens"] = int(meta.get("prompt_tokens") or usage["prompt_tokens"] or 0)
            usage["completion_tokens"] = int(meta.get("completion_tokens") or usage["completion_tokens"] or 0)
            usage["total_tokens"] = int(
                meta.get("total_tokens")
                or (usage["prompt_tokens"] + usage["completion_tokens"])
                or 0
            )
        for choice in obj.get("choices") or ():
            if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                continue
            if choice.get("finish_reason"):
                saw_finish = True
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if isinstance(content, str):
                pieces.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        pieces.append(part["text"])
            msg_obj = choice.get("message")
            if isinstance(msg_obj, dict) and isinstance(msg_obj.get("content"), str) and msg_obj["content"]:
                fallback_content = msg_obj["content"]

    def _flush() -> None:
        if not data_lines:
            return
        raw = "\n".join(data_lines).strip()
        lines_copy = list(data_lines)
        data_lines.clear()
        if not raw:
            return
        if raw == "[DONE]":
            _consume_payload(raw)
            return
        try:
            json.loads(raw)
        except json.JSONDecodeError:
            for single in lines_copy:
                _consume_payload(single)
            return
        _consume_payload(raw)

    for raw_line in lines:
        line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else str(raw_line)
        line = line.rstrip("\r\n")
        if not line:
            _flush()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            part = line[5:].lstrip()
            if part == "[DONE]":
                _flush()
                saw_done = True
            else:
                data_lines.append(part)
    _flush()

    text = "".join(pieces) or fallback_content
    if not text and not (saw_done or saw_finish):
        raise GptCallError("OpenAI SSE 流在结束前中断且无内容", fallback_eligible=True, backend="openai_api")
    return text, usage


def _extract_responses_text(obj: dict[str, Any]) -> str:
    direct = obj.get("output_text")
    if isinstance(direct, str) and direct:
        return direct
    parts: list[str] = []
    for item in obj.get("output") or ():
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
        elif isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "".join(parts)


def _parse_responses_sse_lines(
    lines: Iterable[str | bytes],
    *,
    backend: str = "secondary_api",
    fallback_eligible: bool = False,
    deadline: float | None = None,
) -> tuple[str, dict[str, int]]:
    chunks: list[str] = []
    done_texts: list[str] = []
    completed_text = ""
    usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    saw_end = False
    data_lines: list[str] = []
    label = "OpenAI" if backend == "openai_api" else "SecondaryAPI"

    def _consume_payload(raw: str) -> None:
        nonlocal completed_text, saw_end
        raw = raw.strip()
        if not raw:
            return
        if raw == "[DONE]":
            saw_end = True
            return
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(obj, dict):
            return
        etype = str(obj.get("type") or "")
        if etype in {"response.failed", "error"} or obj.get("error"):
            err = obj.get("error") or (obj.get("response") or {}).get("error")
            if isinstance(err, dict):
                code = str(err.get("code") or "").strip()
                msg = str(err.get("message") or "").strip() or str(err)
                detail = f"{code}: {msg}" if code and code not in msg else msg
            else:
                detail = str(err)
            status_code = 503 if _is_transient_overload_text(detail) else None
            raise GptCallError(
                f"{label} Responses SSE 错误: {detail}",
                status_code=status_code,
                fallback_eligible=fallback_eligible,
                backend=backend,
            )
        if etype == "response.output_text.delta" and isinstance(obj.get("delta"), str):
            chunks.append(obj["delta"])
        elif etype == "response.output_text.done" and isinstance(obj.get("text"), str):
            done_texts.append(obj["text"])
        elif etype in {"response.completed", "response.incomplete"}:
            resp = obj.get("response")
            if isinstance(resp, dict):
                completed_text = _extract_responses_text(resp) or completed_text
                u = resp.get("usage")
                if isinstance(u, dict):
                    usage["prompt_tokens"] = int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
                    usage["completion_tokens"] = int(u.get("output_tokens") or u.get("completion_tokens") or 0)
                    usage["total_tokens"] = int(
                        u.get("total_tokens") or (usage["prompt_tokens"] + usage["completion_tokens"]) or 0
                    )
                if etype == "response.incomplete":
                    partial = "".join(chunks) or "".join(done_texts) or completed_text
                    if not partial:
                        reason = str((resp.get("incomplete_details") or {}).get("reason") or "incomplete")
                        raise GptCallError(
                            f"{label} Responses SSE 未完成且无输出: {reason}",
                            status_code=503,
                            fallback_eligible=fallback_eligible,
                            backend=backend,
                        )
            saw_end = True
        else:
            u = obj.get("usage")
            if isinstance(u, dict):
                usage["prompt_tokens"] = int(u.get("input_tokens") or u.get("prompt_tokens") or usage["prompt_tokens"] or 0)
                usage["completion_tokens"] = int(
                    u.get("output_tokens") or u.get("completion_tokens") or usage["completion_tokens"] or 0
                )
                usage["total_tokens"] = int(
                    u.get("total_tokens") or (usage["prompt_tokens"] + usage["completion_tokens"]) or 0
                )

    def _flush() -> None:
        if not data_lines:
            return
        raw = "\n".join(data_lines).strip()
        lines_copy = list(data_lines)
        data_lines.clear()
        if not raw:
            return
        if raw == "[DONE]":
            _consume_payload(raw)
            return
        try:
            json.loads(raw)
        except json.JSONDecodeError:
            for single in lines_copy:
                _consume_payload(single)
            return
        _consume_payload(raw)

    for raw_line in lines:
        if deadline is not None and time.monotonic() > deadline:
            raise GptCallError(
                f"{label} Responses SSE 超过墙钟上限",
                status_code=524,
                fallback_eligible=fallback_eligible,
                backend=backend,
            )
        line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else str(raw_line)
        line = line.rstrip("\r\n")
        if not line:
            _flush()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            part = line[5:].lstrip()
            if part == "[DONE]":
                _flush()
                saw_end = True
            else:
                data_lines.append(part)
    _flush()

    text = "".join(chunks) or "".join(done_texts) or completed_text
    if not text and not saw_end:
        raise GptCallError(
            f"{label} SSE 流在结束前中断且无内容",
            fallback_eligible=fallback_eligible,
            backend=backend,
        )
    return text, usage


def parse_json_from_text(text: str) -> Any:
    """Extract JSON object/array from raw text or ```json ...``` fenced block."""
    stripped = (text or "").strip()
    if not stripped:
        raise ValueError("模型输出为空，无法解析 JSON")
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    matches = _FENCED_JSON_RE.findall(stripped)
    for block in matches:
        try:
            return json.loads(block.strip())
        except json.JSONDecodeError:
            continue
    # Last resort: find outermost { ... } or [ ... ]
    first_obj = stripped.find("{")
    last_obj = stripped.rfind("}")
    if first_obj != -1 and last_obj > first_obj:
        try:
            return json.loads(stripped[first_obj : last_obj + 1])
        except json.JSONDecodeError:
            pass
    first_arr = stripped.find("[")
    last_arr = stripped.rfind("]")
    if first_arr != -1 and last_arr > first_arr:
        try:
            return json.loads(stripped[first_arr : last_arr + 1])
        except json.JSONDecodeError:
            pass
    raise ValueError("未能从模型输出中解析出合法 JSON")


def _emit_board_event_safe(
    config: SupervisorConfig,
    *,
    worker: str,
    model: str,
    title: str,
    task: str,
    status: str,
    run_id: str,
    duration_ms: int = 0,
    output_preview: str = "",
    artifacts: list[str] | None = None,
) -> None:
    if ("unittest" in sys.modules) or bool(os.environ.get("PYTEST_CURRENT_TEST")):
        return
    try:
        _ensure_workspace_sys_path(config.workspace_root)
        from ext_collab.agent_board import append_board_event

        append_board_event(
            worker=worker,
            model=model,
            title=title[:140],
            task=task[:200],
            stage="supervisor_gpt",
            status=status,
            run_id=run_id,
            duration_ms=duration_ms,
            output_preview=redact_secrets(output_preview)[:260],
            artifacts=artifacts or [],
        )
    except Exception:
        pass


def _call_openai_api(
    config: SupervisorConfig,
    *,
    prompt: str,
    system_prompt: str,
    image_paths: list[Path],
    model: str,
    reasoning_effort: str | None,
    timeout_sec: float,
    client_factory: Callable[..., Any] | None = None,
) -> tuple[str, dict[str, int], list[dict[str, Any]]]:
    _ensure_workspace_sys_path(config.workspace_root)
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key and client_factory is None:
        raise GptCallError(
            "环境变量 OPENAI_API_KEY 未配置，无法调用主力 openai-compatible-gateway 通道",
            status_code=401,
            fallback_eligible=True,
            backend="openai_api",
        )
    base_url = (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").strip().rstrip("/")

    use_responses = reasoning_effort == "max"
    img_metas: list[dict[str, Any]] = []
    if use_responses:
        input_items: list[dict[str, Any]] = []
        if system_prompt.strip():
            input_items.append(
                {"role": "system", "content": [{"type": "input_text", "text": system_prompt.strip()}]}
            )
        user_blocks: list[dict[str, Any]] = [{"type": "input_text", "text": prompt}]
        for img_path in image_paths:
            uri, meta = _encode_image_data_uri(img_path, max_bytes=_OPENAI_MAX_IMAGE_BYTES)
            img_metas.append(meta)
            user_blocks.append({"type": "input_image", "image_url": uri, "detail": "high"})
        input_items.append({"role": "user", "content": user_blocks})
        endpoint = f"{base_url}/responses"
        payload: dict[str, Any] = {
            "model": model,
            "input": input_items,
            "reasoning": {"effort": reasoning_effort},
            "max_output_tokens": DEFAULT_RESPONSES_MAX_OUTPUT_TOKENS,
            "stream": True,
        }
    else:
        user_content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for img_path in image_paths:
            uri, meta = _encode_image_data_uri(img_path, max_bytes=_OPENAI_MAX_IMAGE_BYTES)
            img_metas.append(meta)
            user_content.append({"type": "image_url", "image_url": {"url": uri, "detail": "high"}})

        messages: list[dict[str, Any]] = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt.strip()})
        messages.append({"role": "user", "content": user_content if image_paths else prompt})

        endpoint = f"{base_url}/chat/completions"
        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort

    headers = {
        "Authorization": f"Bearer {api_key or 'test-key'}",
        "Accept": "text/event-stream, application/json",
        "Content-Type": "application/json",
    }
    max_attempts = 3 if use_responses else 1
    in_test = ("unittest" in sys.modules) or bool(os.environ.get("PYTEST_CURRENT_TEST"))
    last_err: GptCallError | None = None
    for attempt in range(max_attempts):
        if client_factory is not None:
            client = client_factory(timeout=timeout_sec)
        else:
            from tools.openai_api_guard import make_guarded_httpx_client

            client = make_guarded_httpx_client(timeout=timeout_sec)
        deadline = time.monotonic() + float(timeout_sec)
        try:
            with client:
                with client.stream("POST", endpoint, headers=headers, json=payload) as resp:
                    status = int(resp.status_code)
                    if not 200 <= status < 300:
                        body_preview = ""
                        try:
                            body_preview = redact_secrets(resp.read().decode("utf-8", errors="replace"))[:300]
                        except Exception:
                            pass
                        raise GptCallError(
                            f"openai-compatible-gateway HTTP {status}: {body_preview or '请求失败'}",
                            status_code=status,
                            fallback_eligible=(status in _TRANSIENT_STATUSES or status in {401, 403, 404}),
                            backend="openai_api",
                        )
                    ctype = str(resp.headers.get("content-type", "") or "").lower()
                    if use_responses:
                        if "text/event-stream" in ctype:
                            text, usage = _parse_responses_sse_lines(
                                resp.iter_lines(),
                                backend="openai_api",
                                fallback_eligible=True,
                                deadline=deadline,
                            )
                        else:
                            raw_body = resp.read()
                            data = json.loads(raw_body.decode("utf-8", errors="replace"))
                            text = _extract_responses_text(data)
                            u = data.get("usage") or {}
                            usage = {
                                "prompt_tokens": int(u.get("input_tokens") or u.get("prompt_tokens") or 0),
                                "completion_tokens": int(u.get("output_tokens") or u.get("completion_tokens") or 0),
                                "total_tokens": int(
                                    u.get("total_tokens")
                                    or (
                                        int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
                                        + int(u.get("output_tokens") or u.get("completion_tokens") or 0)
                                    )
                                    or 0
                                ),
                            }
                            if not text:
                                raise GptCallError(
                                    "openai-compatible-gateway Responses 回包缺少输出内容",
                                    fallback_eligible=True,
                                    backend="openai_api",
                                )
                    elif "text/event-stream" in ctype:
                        text, usage = _parse_chat_sse_lines(resp.iter_lines())
                    else:
                        raw_body = resp.read()
                        data = json.loads(raw_body.decode("utf-8", errors="replace"))
                        choice = (data.get("choices") or [{}])[0]
                        msg = choice.get("message") or {}
                        text = str(msg.get("content") or "")
                        u = data.get("usage") or {}
                        usage = {
                            "prompt_tokens": int(u.get("prompt_tokens") or 0),
                            "completion_tokens": int(u.get("completion_tokens") or 0),
                            "total_tokens": int(u.get("total_tokens") or 0),
                        }
                        if not text:
                            raise GptCallError(
                                "openai-compatible-gateway 回包缺少 assistant 内容",
                                fallback_eligible=True,
                                backend="openai_api",
                            )
                    return text, usage, img_metas
        except GptCallError as exc:
            last_err = exc
            retryable = (
                use_responses
                and attempt + 1 < max_attempts
                and (
                    (exc.status_code in _TRANSIENT_STATUSES)
                    or _is_transient_overload_text(str(exc))
                )
            )
            if retryable:
                if not in_test:
                    time.sleep(2.0 * (attempt + 1))
                continue
            raise
        except Exception as exc:
            err = GptCallError(
                f"openai-compatible-gateway 调用异常 ({type(exc).__name__}): {exc}",
                fallback_eligible=True,
                backend="openai_api",
            )
            last_err = err
            if use_responses and attempt + 1 < max_attempts:
                if not in_test:
                    time.sleep(2.0 * (attempt + 1))
                continue
            raise err from exc
    assert last_err is not None
    raise last_err


def _call_secondary_api(
    config: SupervisorConfig,
    *,
    prompt: str,
    system_prompt: str,
    image_paths: list[Path],
    model: str,
    reasoning_effort: str | None,
    timeout_sec: float,
    secondary_api_guard: Any = None,
    client_factory: Callable[..., Any] | None = None,
) -> tuple[str, dict[str, int], list[dict[str, Any]]]:
    _ensure_workspace_sys_path(config.workspace_root)
    try:
        from tools.secondary_api_guard import get_secondary_guard, resolve_secondary_api_key, resolve_secondary_base_url
    except ImportError:
        if secondary_api_guard is None:
            raise GptCallError("备用 API 守卫保留在私有运行环境，本公开分支默认未启用", fallback_eligible=False, backend="secondary_api")
        get_secondary_guard = None
        resolve_secondary_api_key = lambda: os.environ.get("SECONDARY_API_KEY", "").strip()
        resolve_secondary_base_url = lambda: (os.environ.get("SECONDARY_API_BASE_URL") or "https://api.secondary-gateway.example/v1").strip()

    guard = secondary_api_guard if secondary_api_guard is not None else get_secondary_guard()
    # Hard policy gate: enforces Beijing configurable_peak_window peak block (0 network!), speed probe, degraded circuit
    route = guard.select_route(probe_if_stale=(client_factory is None))
    if not route.use_secondary_api:
        raise GptCallError(
            f"SecondaryAPI 备用通道当前不可用: {route.reason}",
            fallback_eligible=False,
            backend="secondary_api",
        )

    api_key = resolve_secondary_api_key()
    if not api_key and client_factory is None:
        raise GptCallError(
            "环境变量 SECONDARY_API_KEY 未配置（严禁回退 OPENAI_API_KEY）",
            status_code=401,
            fallback_eligible=False,
            backend="secondary_api",
        )
    base_url = resolve_secondary_base_url().rstrip("/")

    input_items: list[dict[str, Any]] = []
    if system_prompt.strip():
        input_items.append(
            {
                "role": "system",
                "content": [{"type": "input_text", "text": system_prompt.strip()}],
            }
        )
    user_blocks: list[dict[str, Any]] = [{"type": "input_text", "text": prompt}]
    img_metas: list[dict[str, Any]] = []
    for img_path in image_paths:
        uri, meta = _encode_image_data_uri(img_path, max_bytes=_SECONDARY_API_MAX_IMAGE_BYTES)
        img_metas.append(meta)
        user_blocks.append({"type": "input_image", "image_url": uri, "detail": "high"})
    input_items.append({"role": "user", "content": user_blocks})

    payload: dict[str, Any] = {
        "model": model,
        "input": input_items,
        "stream": True,
    }
    if reasoning_effort:
        payload["reasoning"] = {"effort": reasoning_effort}

    if client_factory is not None:
        client = client_factory(timeout=timeout_sec)
    else:
        client = guard.make_httpx_client(timeout=timeout_sec)

    headers = {
        "Authorization": f"Bearer {api_key or 'test-secondary_api-key'}",
        "Accept": "text/event-stream, application/json",
        "Content-Type": "application/json",
    }
    t0 = time.monotonic()
    try:
        with client:
            with client.stream("POST", f"{base_url}/responses", headers=headers, json=payload) as resp:
                ttfb_ms = (time.monotonic() - t0) * 1000.0
                status = int(resp.status_code)
                if not 200 <= status < 300:
                    try:
                        guard.record_live_latency(ttfb_ms=ttfb_ms, status_code=status)
                    except Exception:
                        pass
                    body_preview = ""
                    try:
                        body_preview = redact_secrets(resp.read().decode("utf-8", errors="replace"))[:300]
                    except Exception:
                        pass
                    raise GptCallError(
                        f"SecondaryAPI HTTP {status}: {body_preview or '请求失败'}",
                        status_code=status,
                        fallback_eligible=False,
                        backend="secondary_api",
                    )
                ctype = str(resp.headers.get("content-type", "") or "").lower()
                if "text/event-stream" in ctype:
                    text, usage = _parse_responses_sse_lines(resp.iter_lines())
                else:
                    raw_body = resp.read()
                    data = json.loads(raw_body.decode("utf-8", errors="replace"))
                    text = _extract_responses_text(data)
                    u = data.get("usage") or {}
                    usage = {
                        "prompt_tokens": int(u.get("input_tokens") or u.get("prompt_tokens") or 0),
                        "completion_tokens": int(u.get("output_tokens") or u.get("completion_tokens") or 0),
                        "total_tokens": int(u.get("total_tokens") or 0),
                    }
                    if not text:
                        raise GptCallError(
                            "SecondaryAPI 回包缺少 assistant 内容",
                            fallback_eligible=False,
                            backend="secondary_api",
                        )
                try:
                    guard.record_live_latency(ttfb_ms=ttfb_ms, status_code=status)
                except Exception:
                    pass
                return text, usage, img_metas
    except GptCallError:
        raise
    except Exception as exc:
        raise GptCallError(
            f"SecondaryAPI 调用异常 ({type(exc).__name__}): {exc}",
            fallback_eligible=False,
            backend="secondary_api",
        ) from exc


def run_gpt_request(
    config: SupervisorConfig,
    *,
    prompt: str,
    system_prompt: str = "",
    image_paths: list[str] | None = None,
    model: str = "",
    secondary_api_model: str = "",
    reasoning_effort: str = "",
    backend: str = "auto",
    expect_json: bool = False,
    out_path: str = "",
    timeout_sec: float | None = None,
    task_label: str = "Supervisor GPT",
    openai_client_factory: Callable[..., Any] | None = None,
    secondary_api_client_factory: Callable[..., Any] | None = None,
    secondary_api_guard: Any = None,
) -> dict[str, Any]:
    """Execute a single GPT text or multi-image vision request with primary/backup routing."""
    clean_prompt = str(prompt or "").strip()
    if not clean_prompt:
        raise ValueError("prompt 不能为空")
    backend_norm = str(backend or "auto").strip().lower()
    if backend_norm not in _VALID_BACKENDS:
        raise ValueError(f"无效 backend: {backend!r}（仅支持 auto / openai_api / secondary_api）")

    raw_imgs = list(image_paths or [])
    if len(raw_imgs) > config.max_gpt_images:
        raise ValueError(f"单次审图最多附带 {config.max_gpt_images} 张图片（当前 {len(raw_imgs)} 张），请分页或使用 submit_gpt_vision_batch")
    safe_imgs = [ensure_safe_path(p, config, must_exist=True) for p in raw_imgs]

    safe_out: Path | None = None
    if str(out_path or "").strip():
        safe_out = ensure_safe_path(out_path, config, must_exist=False, for_write=True)

    primary_model, effort = _split_model_effort(
        model or config.default_gpt_model,
        reasoning_effort if str(reasoning_effort).strip() else None,
        default_model=config.default_gpt_model,
        model_env="EXT_COLLAB_OPENAI_MODEL",
        default_effort=config.default_gpt_reasoning_effort,
    )
    backup_model, backup_effort = _split_model_effort(
        secondary_api_model or config.default_secondary_api_model,
        reasoning_effort if str(reasoning_effort).strip() else effort,
        default_model=config.default_secondary_api_model,
        model_env="EXT_COLLAB_SECONDARY_MODEL",
        default_effort=config.default_gpt_reasoning_effort,
    )
    default_timeout = DEFAULT_MAX_EFFORT_TIMEOUT_SEC if effort == "max" else 240.0
    timeout = max(10.0, min(float(timeout_sec if timeout_sec is not None else default_timeout), 600.0))

    run_id = uuid4().hex
    started = time.monotonic()
    task_desc = f"{task_label} · imgs={len(safe_imgs)} · backend={backend_norm}"
    _emit_board_event_safe(
        config,
        worker="secondary_api" if backend_norm == "secondary_api" else "gpt_api",
        model=backup_model if backend_norm == "secondary_api" else primary_model,
        title=f"网页端发包 · {task_label}",
        task=task_desc,
        status="running",
        run_id=run_id,
    )

    used_backend = ""
    used_model = ""
    fallback_used = False
    primary_error = ""
    fallback_skipped_reason = ""
    text = ""
    usage: dict[str, int] = {}
    img_metas: list[dict[str, Any]] = []

    try:
        if backend_norm == "secondary_api":
            text, usage, img_metas = _call_secondary_api(
                config,
                prompt=clean_prompt,
                system_prompt=system_prompt,
                image_paths=safe_imgs,
                model=backup_model,
                reasoning_effort=backup_effort,
                timeout_sec=timeout,
                secondary_api_guard=secondary_api_guard,
                client_factory=secondary_api_client_factory,
            )
            used_backend = "secondary_api"
            used_model = backup_model
        else:
            try:
                text, usage, img_metas = _call_openai_api(
                    config,
                    prompt=clean_prompt,
                    system_prompt=system_prompt,
                    image_paths=safe_imgs,
                    model=primary_model,
                    reasoning_effort=effort,
                    timeout_sec=timeout,
                    client_factory=openai_client_factory,
                )
                used_backend = "openai_api"
                used_model = primary_model
            except GptCallError as exc:
                primary_error = str(exc)
                if backend_norm != "auto" or not exc.fallback_eligible:
                    raise
                try:
                    text, usage, img_metas = _call_secondary_api(
                        config,
                        prompt=clean_prompt,
                        system_prompt=system_prompt,
                        image_paths=safe_imgs,
                        model=backup_model,
                        reasoning_effort=backup_effort,
                        timeout_sec=timeout,
                        secondary_api_guard=secondary_api_guard,
                        client_factory=secondary_api_client_factory,
                    )
                    used_backend = "secondary_api"
                    used_model = backup_model
                    fallback_used = True
                except GptCallError as fb_exc:
                    fallback_skipped_reason = str(fb_exc)
                    raise GptCallError(
                        f"主力 openai-compatible-gateway 失败 ({primary_error})；备用 SecondaryAPI 亦不可用 ({fallback_skipped_reason})",
                        status_code=exc.status_code,
                        fallback_eligible=False,
                        backend="openai_api",
                    ) from fb_exc

        parsed_json: Any = None
        if expect_json:
            parsed_json = parse_json_from_text(text)

        written_path = ""
        if safe_out is not None:
            safe_out.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = safe_out.with_suffix(safe_out.suffix + ".tmp")
            if expect_json and parsed_json is not None and safe_out.suffix.lower() == ".json":
                tmp_path.write_text(json.dumps(parsed_json, ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                tmp_path.write_text(text, encoding="utf-8")
            tmp_path.replace(safe_out)
            written_path = str(safe_out)

        duration_ms = int((time.monotonic() - started) * 1000)
        _emit_board_event_safe(
            config,
            worker="secondary_api" if used_backend == "secondary_api" else "gpt_api",
            model=used_model,
            title=f"网页端发包 · {task_label}",
            task=task_desc,
            status="done",
            run_id=run_id,
            duration_ms=duration_ms,
            output_preview=f"{used_backend} 完成 · {len(text)} 字符" + (" · 已切 SecondaryAPI 备用" if fallback_used else ""),
            artifacts=[written_path] if written_path else [],
        )

        safe_text = redact_secrets(text)
        result: dict[str, Any] = {
            "ok": True,
            "backend_used": used_backend,
            "fallback_used": fallback_used,
            "model": used_model,
            "reasoning_effort": backup_effort if used_backend == "secondary_api" else effort,
            "duration_ms": duration_ms,
            "image_count": len(img_metas),
            "images": img_metas,
            "usage": usage,
            "text_chars": len(safe_text),
            "text": safe_text[:24000],
            "text_truncated": len(safe_text) > 24000,
        }
        if expect_json:
            result["parsed_json"] = parsed_json
        if written_path:
            result["out_path"] = written_path
        if primary_error:
            result["primary_error"] = redact_secrets(primary_error)
        return result
    except Exception as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        _emit_board_event_safe(
            config,
            worker="gpt_api",
            model=primary_model,
            title=f"网页端发包 · {task_label}",
            task=task_desc,
            status="error",
            run_id=run_id,
            duration_ms=duration_ms,
            output_preview=str(exc),
        )
        raise


def run_gpt_vision_batch(
    config: SupervisorConfig,
    *,
    items: list[dict[str, Any]],
    system_prompt: str = "",
    default_prompt: str = "",
    model: str = "",
    secondary_api_model: str = "",
    reasoning_effort: str = "",
    backend: str = "auto",
    expect_json: bool = True,
    max_concurrency: int = 3,
    out_jsonl: str = "",
    timeout_sec: float = 240.0,
    openai_client_factory: Callable[..., Any] | None = None,
    secondary_api_client_factory: Callable[..., Any] | None = None,
    secondary_api_guard: Any = None,
) -> dict[str, Any]:
    """Batch GPT vision/text audit with JSONL checkpointing, resume-skip, and guarded concurrency."""
    if not isinstance(items, list) or not items:
        raise ValueError("items 必须为非空列表")
    if len(items) > config.max_gpt_batch_items:
        raise ValueError(f"单批最多处理 {config.max_gpt_batch_items} 项（当前 {len(items)} 项），请分批提交")

    _, resolved_batch_effort = _split_model_effort(
        model or config.default_gpt_model,
        reasoning_effort if str(reasoning_effort).strip() else None,
        default_model=config.default_gpt_model,
        model_env="EXT_COLLAB_OPENAI_MODEL",
        default_effort=config.default_gpt_reasoning_effort,
    )
    max_workers_cap = (
        min(config.max_gpt_batch_concurrency, DEFAULT_MAX_EFFORT_CONCURRENCY)
        if resolved_batch_effort == "max"
        else config.max_gpt_batch_concurrency
    )
    workers = max(1, min(int(max_concurrency or 3), max_workers_cap))

    safe_jsonl: Path | None = None
    completed_by_id: dict[str, dict[str, Any]] = {}
    if str(out_jsonl or "").strip():
        safe_jsonl = ensure_safe_path(out_jsonl, config, must_exist=False, for_write=True)
        if safe_jsonl.is_file():
            for raw_line in safe_jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    rec = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("ok") and rec.get("item_id"):
                    completed_by_id[str(rec["item_id"])] = rec

    normalized_items: list[dict[str, Any]] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"items[{idx - 1}] 必须是对象")
        item_id = str(item.get("item_id") or f"item_{idx:03d}").strip()
        item_prompt = str(item.get("prompt") or default_prompt or "").strip()
        if not item_prompt:
            raise ValueError(f"项 {item_id} 缺少 prompt（也未提供 default_prompt）")
        imgs = item.get("image_paths") or []
        if isinstance(imgs, str):
            imgs = [imgs]
        # Pre-validate paths upfront before spawning worker pool
        for p in imgs:
            ensure_safe_path(p, config, must_exist=True)
        if len(imgs) > config.max_gpt_images:
            raise ValueError(f"项 {item_id} 图片数 {len(imgs)} 超出单次上限 {config.max_gpt_images}")
        normalized_items.append(
            {
                "item_id": item_id,
                "prompt": item_prompt,
                "image_paths": [str(p) for p in imgs],
                "out_path": str(item.get("out_path") or "").strip(),
            }
        )

    write_lock = threading.Lock()
    results: dict[str, dict[str, Any]] = {}
    skipped_count = 0

    to_run: list[dict[str, Any]] = []
    for entry in normalized_items:
        iid = entry["item_id"]
        if iid in completed_by_id:
            results[iid] = {**completed_by_id[iid], "resumed_skip": True}
            skipped_count += 1
        else:
            to_run.append(entry)

    def _run_one(entry: dict[str, Any]) -> dict[str, Any]:
        iid = entry["item_id"]
        try:
            res = run_gpt_request(
                config,
                prompt=entry["prompt"],
                system_prompt=system_prompt,
                image_paths=entry["image_paths"],
                model=model,
                secondary_api_model=secondary_api_model,
                reasoning_effort=reasoning_effort,
                backend=backend,
                expect_json=expect_json,
                out_path=entry["out_path"],
                timeout_sec=timeout_sec,
                task_label=f"Batch/{iid}",
                openai_client_factory=openai_client_factory,
                secondary_api_client_factory=secondary_api_client_factory,
                secondary_api_guard=secondary_api_guard,
            )
            record = {
                "item_id": iid,
                "ok": True,
                "backend_used": res["backend_used"],
                "fallback_used": res["fallback_used"],
                "model": res["model"],
                "duration_ms": res["duration_ms"],
                "image_count": res["image_count"],
                "parsed_json": res.get("parsed_json"),
                "text": res["text"][:4000],
                "out_path": res.get("out_path", ""),
            }
        except Exception as exc:
            record = {
                "item_id": iid,
                "ok": False,
                "error": redact_secrets(str(exc)),
            }

        if safe_jsonl is not None:
            with write_lock:
                safe_jsonl.parent.mkdir(parents=True, exist_ok=True)
                with safe_jsonl.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    if to_run:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_run_one, entry): entry["item_id"] for entry in to_run}
            for fut in concurrent.futures.as_completed(futs):
                rec = fut.result()
                results[rec["item_id"]] = rec

    ordered = [results[entry["item_id"]] for entry in normalized_items]
    passed = sum(1 for r in ordered if r.get("ok"))
    failed = len(ordered) - passed
    return {
        "ok": failed == 0,
        "total": len(ordered),
        "succeeded": passed,
        "failed": failed,
        "resumed_skipped": skipped_count,
        "max_concurrency": workers,
        "out_jsonl": str(safe_jsonl) if safe_jsonl else "",
        "results": ordered,
    }


def get_api_channel_status(config: SupervisorConfig) -> dict[str, Any]:
    """Return sanitized zero-network diagnostic status for openai-compatible-gateway primary & SecondaryAPI backup."""
    _ensure_workspace_sys_path(config.workspace_root)
    openai_status: dict[str, Any]
    try:
        from tools.openai_api_guard import get_default_guard

        raw_oa = get_default_guard().get_status()
        openai_status = {
            "channel": "openai_api (primary)",
            "base_url": (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").strip(),
            "default_model": config.default_gpt_model,
            "key_configured": bool(raw_oa.get("env", {}).get("OPENAI_API_KEY_set")),
            "max_concurrency": raw_oa.get("max_concurrency"),
            "active_slots": raw_oa.get("active_slots"),
            "available_slots": raw_oa.get("available_slots"),
            "cooldown_remaining_sec": raw_oa.get("cooldown_remaining_sec"),
            "consecutive_429": raw_oa.get("consecutive_429"),
            "total_requests": raw_oa.get("total_requests"),
            "last_status_code": raw_oa.get("last_status_code"),
        }
    except Exception as exc:
        openai_status = {"channel": "openai_api (primary)", "error": redact_secrets(str(exc))}

    secondary_api_status: dict[str, Any]
    try:
        from tools.secondary_api_guard import get_secondary_guard

        raw_om = get_secondary_guard().get_status()
        secondary_api_status = {
            "channel": "secondary_api (backup)",
            "base_url": raw_om.get("resolved_base_url"),
            "default_model": config.default_secondary_api_model,
            "key_configured": bool(raw_om.get("env", {}).get("SECONDARY_API_KEY_set")),
            "independent_concurrency_pool": True,
            "max_concurrency": raw_om.get("max_concurrency"),
            "active_slots": raw_om.get("active_slots"),
            "available_slots": raw_om.get("available_slots"),
            "peak_window": raw_om.get("peak"),
            "degraded": raw_om.get("degraded"),
            "recommended_route": raw_om.get("recommended_route"),
            "route_reason": raw_om.get("route_reason"),
        }
    except Exception as exc:
        secondary_api_status = {"channel": "secondary_api (backup)", "error": redact_secrets(str(exc))}

    peak_blocked = bool((secondary_api_status.get("peak_window") or {}).get("is_peak"))
    summary = (
        f"主力 openai-compatible-gateway ({config.default_gpt_model}) 就绪={openai_status.get('key_configured')}，"
        f"空闲槽位={openai_status.get('available_slots')}/{openai_status.get('max_concurrency')}；"
        f"备用 SecondaryAPI ({config.default_secondary_api_model}) "
        + (
            "当前处于私有配置高峰窗口 高峰禁发期（自动跳过，0 联网）"
            if peak_blocked
            else f"非高峰期，路由建议={secondary_api_status.get('recommended_route')} ({secondary_api_status.get('route_reason')})"
        )
    )
    return {
        "policy": "primary=openai-compatible-gateway (私有配置共享并发池与单工作区预算) -> fallback=SecondaryAPI (独立并发池（私有配置）, 私有配置高峰窗口硬禁发)",
        "summary": summary,
        "primary_openai": openai_status,
        "backup_secondary_api": secondary_api_status,
        "deprecated_gemini_relay_disabled": True,
    }
