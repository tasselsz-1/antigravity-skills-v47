from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable
from uuid import uuid4

_WORKSPACE_ROOT = Path(__file__).resolve().parents[3]
if str(_WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE_ROOT))

from ext_collab.adapters.base import (
    AdapterErrorCode as Code, AdapterRequest, AdapterResponse, AdapterStopError,
    BaseAdapter, SessionHandle, extract_json_blocks, new_run_id,
)

DEFAULT_OPENAI_MODEL = "gpt-6.3-astra"
DEFAULT_OPENAI_REASONING_EFFORT = "high"
DEFAULT_RESPONSES_MAX_OUTPUT_TOKENS = 20000
_VALID_REASONING_EFFORTS = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})
_REASONING_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<level>xhigh|high|medium|low|minimal|max)$", re.IGNORECASE)
_TRANSIENT_GATEWAY_STATUSES = frozenset({502, 504, 520, 522, 524})
_TRANSIENT_OVERLOAD_TOKENS = ("gateway_queue_full", "gateway_concurrency_limit", "server_error", "overloaded", "rate_limit")


def _normalize_reasoning_effort(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if not cleaned or cleaned in ("none", "off", "unspecified", "false"):
        return None
    if cleaned not in _VALID_REASONING_EFFORTS:
        raise AdapterStopError(
            Code.MODEL_UNAVAILABLE,
            f"无效的 OpenAI/SecondaryAPI 推理强度：{value!r}（支持 minimal/low/medium/high/xhigh/max/none）",
        )
    return cleaned


def _split_model_and_effort(
    value: str | None,
    explicit_effort: str | None = None,
    *,
    default_model: str = DEFAULT_OPENAI_MODEL,
    model_env: str = "EXT_COLLAB_OPENAI_MODEL",
    default_effort: str | None = DEFAULT_OPENAI_REASONING_EFFORT,
) -> tuple[str, str | None]:
    raw = (value or os.environ.get(model_env) or default_model).strip()
    if not raw or len(raw) > 160 or any(ch.isspace() for ch in raw):
        raise AdapterStopError(Code.MODEL_UNAVAILABLE, "OpenAI 模型名无效")
    suffix_effort = None
    match = _REASONING_SUFFIX_RE.match(raw)
    if match:
        raw = match.group("base")
        suffix_effort = match.group("level").lower()
    if explicit_effort is not None and str(explicit_effort).strip():
        effort = _normalize_reasoning_effort(explicit_effort)
    elif suffix_effort is not None:
        effort = _normalize_reasoning_effort(suffix_effort)
    else:
        env_effort = os.environ.get("EXT_COLLAB_QC_REASONING_EFFORT")
        if env_effort is not None and env_effort.strip():
            effort = _normalize_reasoning_effort(env_effort)
        else:
            effort = _normalize_reasoning_effort(default_effort)
    return raw, effort


def _model(value: str | None) -> str:
    model, _ = _split_model_and_effort(value)
    return model


def _status_error(status: int) -> AdapterStopError:
    mapping = {
        400: (Code.SUBMISSION_UNCERTAIN, "OpenAI API 请求参数无效（400）"),
        401: (Code.AUTH_REQUIRED, "OpenAI API 鉴权失败（401）"),
        403: (Code.PERMISSION_DENIED, "OpenAI API 权限不足（403）"),
        404: (Code.MODEL_UNAVAILABLE, "OpenAI API 模型或端点不可用（404）"),
        429: (Code.RATE_LIMITED, "OpenAI API 请求受限（429）"),
        502: (Code.SUBMISSION_UNCERTAIN, "OpenAI API 上游网关异常（502）"),
        503: (Code.RATE_LIMITED, "OpenAI API 暂时不可用（503）"),
        504: (Code.GENERATION_TIMEOUT, "OpenAI API 网关响应超时（504）"),
        522: (Code.GENERATION_TIMEOUT, "OpenAI API 连接上游超时（522）"),
        524: (Code.GENERATION_TIMEOUT, "OpenAI API 网关响应超时（524）"),
    }
    code, message = mapping.get(status, (Code.SUBMISSION_UNCERTAIN, f"OpenAI API 请求失败（HTTP {status}）"))
    return AdapterStopError(code, message)


class OpenAIApiAdapter(BaseAdapter):
    """OpenAI-compatible chat completions adapter using the shared API guard."""

    backend_id = "openai_api"

    def __init__(self, model_hint: str | None = None, *, reasoning_effort: str | None = None,
                 api_key: str | None = None,
                 base_url: str | None = None, max_history_image_bytes: int = 8 * 1024 * 1024,
                 stream: bool = True, gateway_retries: int = 2,
                 use_responses_api: bool | None = None,
                 sleep_fn: Callable[[float], None] = time.sleep,
                 client_factory: Any = None, guard: Any = None,
                 emit_board_events: bool | None = None):
        self.model_hint, self.reasoning_effort = _split_model_and_effort(model_hint, reasoning_effort)
        self.profile = (
            f"{self.backend_id}:{self.model_hint}:{self.reasoning_effort}"
            if self.reasoning_effort
            else f"{self.backend_id}:{self.model_hint}"
        )
        self._explicit_api_key = api_key
        self.base_url = (base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.max_history_image_bytes = max(0, int(max_history_image_bytes))
        self.stream = bool(stream)
        self.gateway_retries = max(0, int(gateway_retries))
        if use_responses_api is None:
            env_resp = os.environ.get("EXT_COLLAB_OPENAI_USE_RESPONSES", "").strip().lower()
            self.use_responses_api = True if env_resp in ("1", "true", "yes") else None
        else:
            self.use_responses_api = use_responses_api
        self._sleep_fn = sleep_fn
        self._client_factory = client_factory
        self._guard = guard
        _in_test = ("unittest" in sys.modules) or bool(os.environ.get("PYTEST_CURRENT_TEST"))
        self.emit_board_events = (
            (client_factory is None and guard is None and not _in_test)
            if emit_board_events is None
            else bool(emit_board_events)
        )
        self._client = None
        self._sessions: dict[str, list[dict[str, Any]]] = {}
        self._lock = threading.RLock()

    def _key(self) -> str:
        value = self._explicit_api_key or os.environ.get("OPENAI_API_KEY", "")
        if not str(value).strip():
            raise AdapterStopError(Code.AUTH_REQUIRED, "环境变量中未找到 OpenAI API 密钥")
        return str(value).strip()

    def _httpx_client(self, timeout: float):
        with self._lock:
            if self._client is not None:
                return self._client
            if self._client_factory is not None:
                self._client = self._client_factory(timeout=timeout)
                return self._client
            try:
                import httpx
                from tools.openai_api_guard import make_guarded_httpx_client
            except ImportError:
                return None
            self._client = make_guarded_httpx_client(timeout=timeout)
            return self._client

    @staticmethod
    def _extract_status(exc: Exception) -> int | None:
        if isinstance(exc, urllib.error.HTTPError):
            return int(exc.code)
        response = getattr(exc, "response", None)
        status = (getattr(exc, "status_code", None)
                  or getattr(response, "status_code", None)
                  or getattr(exc, "code", None))
        if status:
            try:
                return int(status)
            except (TypeError, ValueError):
                return None
        return None

    @staticmethod
    def _content_type(headers: Any) -> str:
        if headers is None:
            return ""
        getter = getattr(headers, "get", None)
        if callable(getter):
            return str(getter("content-type", "") or getter("Content-Type", "") or "")
        return ""

    @classmethod
    def _parse_sse_lines(cls, lines: Iterable[str | bytes]) -> dict[str, Any]:
        chunks: list[str] = []
        fallback_content = ""
        saw_sse = False
        saw_done = False
        saw_finish_reason = False
        event_data_lines: list[str] = []

        def _consume_event() -> bool:
            nonlocal fallback_content, saw_done, saw_finish_reason
            if not event_data_lines:
                return False
            data = "\n".join(event_data_lines).strip()
            event_data_lines.clear()
            if not data:
                return False
            if data == "[DONE]":
                saw_done = True
                return True
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                return False
            if not isinstance(obj, dict):
                return False
            if obj.get("error"):
                err = obj["error"]
                if isinstance(err, dict):
                    raw_code = err.get("status") or err.get("code")
                    if isinstance(raw_code, int) and 400 <= raw_code <= 599:
                        raise _status_error(raw_code)
                raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "OpenAI API 流式返回错误")
            choices = obj.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                if choices[0].get("finish_reason"):
                    saw_finish_reason = True
                delta = choices[0].get("delta")
                if isinstance(delta, dict):
                    part = delta.get("content")
                    if isinstance(part, str):
                        chunks.append(part)
                    elif isinstance(part, list):
                        for item in part:
                            if isinstance(item, dict) and isinstance(item.get("text"), str):
                                chunks.append(item["text"])
                msg = choices[0].get("message")
                if isinstance(msg, dict) and isinstance(msg.get("content"), str) and msg["content"]:
                    fallback_content = msg["content"]
            return False

        for raw_line in lines:
            line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
            line = line.rstrip("\r\n")
            stripped = line.strip()
            if not stripped:
                if _consume_event():
                    break
                continue
            if stripped.startswith(":"):
                continue
            if not stripped.startswith("data:"):
                continue
            saw_sse = True
            # If the buffered lines already form a complete JSON object or [DONE] (compact SSE without blank delimiters),
            # flush it before accumulating the next data line.
            if event_data_lines:
                buffered = "\n".join(event_data_lines).strip()
                if buffered == "[DONE]":
                    if _consume_event():
                        break
                else:
                    try:
                        json.loads(buffered)
                    except json.JSONDecodeError:
                        pass
                    else:
                        if _consume_event():
                            break
            after_colon = stripped[5:]
            data_part = after_colon[1:] if after_colon.startswith(" ") else after_colon
            event_data_lines.append(data_part)
        if not saw_done:
            _consume_event()
        content = "".join(chunks) if chunks else fallback_content
        if not saw_sse or (not saw_done and not saw_finish_reason) or not content:
            raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "OpenAI API 流式响应提前中断或为空")
        return {"choices": [{"message": {"content": content}}]}

    @staticmethod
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

    @classmethod
    def _parse_responses_sse_lines(
        cls,
        lines: Iterable[str | bytes],
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        chunks: list[str] = []
        done_texts: list[str] = []
        completed_text = ""
        saw_sse = False
        saw_end = False
        event_data_lines: list[str] = []

        def _consume_event() -> bool:
            nonlocal completed_text, saw_end
            if not event_data_lines:
                return False
            data = "\n".join(event_data_lines).strip()
            event_data_lines.clear()
            if not data:
                return False
            if data == "[DONE]":
                saw_end = True
                return True
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                return False
            if not isinstance(obj, dict):
                return False
            etype = str(obj.get("type") or "")
            if etype in {"response.failed", "error"} or obj.get("error"):
                err = obj.get("error") or (obj.get("response") or {}).get("error")
                if isinstance(err, dict):
                    raw_status = err.get("status")
                    if isinstance(raw_status, int) and 400 <= raw_status <= 599 and raw_status not in _TRANSIENT_GATEWAY_STATUSES and raw_status != 503:
                        raise _status_error(raw_status)
                    code = str(err.get("code") or "").strip()
                    msg = str(err.get("message") or "").strip() or str(err)
                    detail = f"{code}: {msg}" if code and code not in msg else msg
                else:
                    detail = str(err)
                raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, f"OpenAI API Responses 流式返回错误：{detail}")
            if etype == "response.output_text.delta" and isinstance(obj.get("delta"), str):
                chunks.append(obj["delta"])
            elif etype == "response.output_text.done" and isinstance(obj.get("text"), str):
                done_texts.append(obj["text"])
            elif etype in {"response.completed", "response.incomplete"}:
                resp = obj.get("response")
                if isinstance(resp, dict):
                    completed_text = cls._extract_responses_text(resp) or completed_text
                saw_end = True
                return etype == "response.completed"
            return False

        for raw_line in lines:
            if deadline is not None and time.monotonic() > deadline:
                raise AdapterStopError(Code.GENERATION_TIMEOUT, "OpenAI API Responses 流式响应超过墙钟上限")
            line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
            line = line.rstrip("\r\n")
            stripped = line.strip()
            if not stripped:
                if _consume_event():
                    break
                continue
            if stripped.startswith(":"):
                continue
            if not stripped.startswith("data:"):
                continue
            saw_sse = True
            if event_data_lines:
                buffered = "\n".join(event_data_lines).strip()
                if buffered == "[DONE]":
                    if _consume_event():
                        break
                else:
                    try:
                        json.loads(buffered)
                    except json.JSONDecodeError:
                        pass
                    else:
                        if _consume_event():
                            break
            after_colon = stripped[5:]
            data_part = after_colon[1:] if after_colon.startswith(" ") else after_colon
            event_data_lines.append(data_part)
        if not saw_end:
            _consume_event()
        content = "".join(chunks) or "".join(done_texts) or completed_text
        if not saw_sse or not saw_end or not content:
            raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "OpenAI API Responses 流式响应提前中断或为空")
        return {"choices": [{"message": {"content": content}}]}

    @classmethod
    def _parse_response_bytes(
        cls,
        raw: bytes,
        content_type: str = "",
        *,
        responses_api: bool = False,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        text = raw.decode("utf-8", errors="replace")
        is_sse = "text/event-stream" in content_type.lower() or text.lstrip().startswith("data:") or text.lstrip().startswith("event:")
        if responses_api:
            if is_sse:
                return cls._parse_responses_sse_lines(text.splitlines(), deadline=deadline)
            obj = json.loads(text)
            if isinstance(obj, dict) and "choices" in obj:
                return obj
            content = cls._extract_responses_text(obj) if isinstance(obj, dict) else ""
            return {"choices": [{"message": {"content": content}}]}
        if is_sse:
            return cls._parse_sse_lines(text.splitlines())
        return json.loads(text)

    @classmethod
    def _clean_error(cls, exc: Exception) -> AdapterStopError:
        if isinstance(exc, AdapterStopError):
            return exc
        status = cls._extract_status(exc)
        if status:
            return _status_error(status)
        if isinstance(exc, (TimeoutError, OSError)):
            return AdapterStopError(Code.GENERATION_TIMEOUT, "OpenAI API 网络请求失败或超时")
        return AdapterStopError(Code.SUBMISSION_UNCERTAIN, f"OpenAI API 调用失败（{type(exc).__name__}）")

    def _send_once(
        self,
        method: str,
        endpoint: str,
        payload: dict | None,
        timeout: float,
        *,
        stream: bool,
        responses_api: bool = False,
    ):
        key = self._key()
        url = self.base_url + endpoint
        # 显式 UA：默认 "Python-urllib/x.y" 会被中转 CDN 以 403 拦截（.venv urllib 路径实测）
        headers = {
            "Authorization": "Bearer " + key,
            "Accept": "text/event-stream, application/json" if stream else "application/json",
            "User-Agent": "ext-collab-openai-adapter/1.0",
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            client = self._httpx_client(timeout)
        except Exception as exc:
            raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "无法初始化共享保护 HTTP 客户端") from exc
        deadline = time.monotonic() + float(timeout) if responses_api and timeout else None
        if client is not None:
            if stream and callable(getattr(client, "stream", None)):
                with client.stream(method, url, headers=headers, content=body, timeout=timeout) as response:
                    response.raise_for_status()
                    ctype = self._content_type(getattr(response, "headers", None))
                    if "text/event-stream" in ctype.lower():
                        if responses_api:
                            return self._parse_responses_sse_lines(response.iter_lines(), deadline=deadline)
                        return self._parse_sse_lines(response.iter_lines())
                    return self._parse_response_bytes(response.read(), ctype, responses_api=responses_api, deadline=deadline)
            response = client.request(method, url, headers=headers, content=body, timeout=timeout)
            response.raise_for_status()
            ctype = self._content_type(getattr(response, "headers", None))
            if stream and "text/event-stream" in ctype.lower():
                iter_lines = getattr(response, "iter_lines", None)
                lines = iter_lines() if callable(iter_lines) else str(getattr(response, "text", "")).splitlines()
                if responses_api:
                    return self._parse_responses_sse_lines(lines, deadline=deadline)
                return self._parse_sse_lines(lines)
            if responses_api:
                obj = response.json()
                if isinstance(obj, dict) and "choices" in obj:
                    return obj
                return {"choices": [{"message": {"content": self._extract_responses_text(obj) if isinstance(obj, dict) else ""}}]}
            return response.json()

        try:
            from tools.openai_api_guard import get_default_guard
            guard = self._guard or get_default_guard()
        except Exception as exc:
            raise AdapterStopError(Code.DEPENDENCY_MISSING, "OpenAI API 共享保护库不可用") from exc

        def request():
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as response:
                    ctype = self._content_type(getattr(response, "headers", None))
                    if stream and "text/event-stream" in ctype.lower():
                        if responses_api:
                            return response.status, self._parse_responses_sse_lines(response, deadline=deadline)
                        return response.status, self._parse_sse_lines(response)
                    return response.status, self._parse_response_bytes(response.read(), ctype, responses_api=responses_api, deadline=deadline)
            except urllib.error.HTTPError as exc:
                raise exc

        status, parsed = guard.call_with_retry(request, label="ext_collab_openai_api", timeout_sec=timeout)
        if status < 200 or status >= 300:
            raise _status_error(status)
        return parsed

    def _send(
        self,
        method: str,
        endpoint: str,
        payload: dict | None,
        timeout: float,
        *,
        stream: bool = False,
        responses_api: bool = False,
    ):
        max_retries = self.gateway_retries
        attempt = 0
        while True:
            try:
                return self._send_once(method, endpoint, payload, timeout, stream=stream, responses_api=responses_api)
            except Exception as exc:
                status = self._extract_status(exc)
                transient_net = (status is None) and isinstance(exc, (TimeoutError, OSError))
                exc_text = str(exc)
                transient_overload = responses_api and any(tok in exc_text.lower() for tok in _TRANSIENT_OVERLOAD_TOKENS)
                if transient_overload and max_retries < 5:
                    max_retries = 5
                transient_sse = (
                    stream
                    and isinstance(exc, AdapterStopError)
                    and exc.code == Code.SUBMISSION_UNCERTAIN
                    and "流式" in exc_text
                )
                if (status in _TRANSIENT_GATEWAY_STATUSES or transient_net or transient_sse or transient_overload) and attempt < max_retries:
                    delay = (5.0 * (attempt + 1)) if transient_overload else (2.0 * (attempt + 1))
                    self._sleep_fn(delay)
                    attempt += 1
                    continue
                raise self._clean_error(exc) from exc

    @staticmethod
    def _image_part(path: Path, index: int) -> dict[str, Any]:
        if not path.is_file() or path.stat().st_size <= 0:
            raise AdapterStopError(Code.UPLOAD_FAILED, f"附件不存在或为空：{path.name}")
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if not mime.startswith("image/"):
            raise AdapterStopError(Code.UPLOAD_FAILED, f"OpenAI 审图附件须为图片：{path.name}")
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}", "detail": "high"},
                "_history_size": path.stat().st_size, "_filename": path.name, "_attachment_index": index}

    def _trim_history(self, messages: list[dict[str, Any]], current_index: int) -> None:
        def image_parts(message):
            content = message.get("content")
            return [(index, part) for index, part in enumerate(content)
                    if isinstance(part, dict) and part.get("type") == "image_url"] if isinstance(content, list) else []
        historical = []
        turn_index = 0
        for message_index, message in enumerate(messages[:current_index]):
            if message.get("role") != "user":
                continue
            turn_index += 1
            historical.extend((message_index, part_index, part, turn_index)
                              for part_index, part in image_parts(message))
        total = sum(int(part.get("_history_size", 0)) for _, _, part, _ in historical)
        for mi, pi, part, turn in historical:
            if total <= self.max_history_image_bytes:
                break
            placeholder = {"type": "text", "text": f"[Previously inspected board in Turn {turn}: {part.get('_filename', 'image')}]"}
            messages[mi]["content"][pi] = placeholder
            total -= int(part.get("_history_size", 0))

    @staticmethod
    def _wire_messages(messages):
        wire = []
        for message in messages:
            content = message.get("content")
            if isinstance(content, list):
                content = [{k: v for k, v in part.items() if not k.startswith("_")} for part in content]
            wire.append({"role": message["role"], "content": content})
        return wire

    @staticmethod
    def _wire_responses_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for message in messages:
            role = str(message.get("role") or "user")
            content = message.get("content")
            text_type = "output_text" if role == "assistant" else "input_text"
            blocks: list[dict[str, Any]] = []
            if isinstance(content, str):
                blocks.append({"type": text_type, "text": content})
            elif isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type")
                    if ptype == "text":
                        blocks.append({"type": text_type, "text": str(part.get("text") or "")})
                    elif ptype == "image_url":
                        img = part.get("image_url") or {}
                        url = img.get("url") if isinstance(img, dict) else str(img)
                        detail = img.get("detail", "high") if isinstance(img, dict) else "high"
                        blocks.append({"type": "input_image", "image_url": url, "detail": detail})
            items.append({"role": role, "content": blocks})
        return items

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
    ) -> None:
        if not self.emit_board_events:
            return
        try:
            from ext_collab.agent_board import append_board_event

            stage_norm = str(getattr(req, "stage", "") or "").strip().lower() or None
            req_meta = getattr(req, "metadata", None) or {}
            req_episode = str(req_meta.get("episode") or "").strip() or None
            duration_ms = int(max(0.0, (time.monotonic() - started_at) * 1000)) if started_at else 0
            append_board_event(
                worker="gpt_api",
                episode=req_episode,
                model=model,
                title=f"GPT-API 审图 · {req.task_id}",
                task=task,
                stage=stage_norm,
                status=status,
                run_id=run_id,
                duration_ms=duration_ms,
                output_preview=output_preview,
            )
        except Exception:
            pass

    def _run(self, req: AdapterRequest, session: SessionHandle | None, prompt: str) -> AdapterResponse:
        started_at = time.monotonic()
        if session is not None and session.backend_id != self.backend_id:
            raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "会话后端与 OpenAI API 不匹配")
        model, effort = _split_model_and_effort(
            req.model_hint or self.model_hint,
            explicit_effort=None if (req.model_hint and _REASONING_SUFFIX_RE.match(str(req.model_hint).strip())) else self.reasoning_effort,
            default_effort=self.reasoning_effort,
        )
        run_id = new_run_id()
        stage_norm = str(getattr(req, "stage", "") or "").strip().lower()
        effort_tag = f" · effort={effort}" if effort else ""
        task_desc = f"附件 {len(req.attachments)} 张 · stage={stage_norm or 'qc'}{effort_tag}" + (" · 续轮" if session else "")
        self._emit_board_status(
            req=req,
            model=model,
            status="running",
            run_id=run_id,
            task=task_desc,
        )
        try:
            session_key = session.url.removeprefix("openai_session:") if session else uuid4().hex
            if session and session.url != "openai_session:" + session_key:
                raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "OpenAI API 会话标识无效")
            with self._lock:
                if session is not None and session_key not in self._sessions:
                    raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "OpenAI API 原会话历史不可用，不能安全续传")
                messages = [
                    {**m, "content": list(m["content"]) if isinstance(m.get("content"), list) else m.get("content")}
                    for m in self._sessions[session_key]
                ] if session else []
            user_content = [{"type": "text", "text": prompt}]
            user_content.extend(self._image_part(Path(path), idx) for idx, path in enumerate(req.attachments, start=1))
            user_message = {"role": "user", "content": user_content}
            messages.append(user_message)
            user_index = len(messages) - 1
            self._trim_history(messages, user_index)
            use_responses = (self.use_responses_api is True) or (
                self.use_responses_api is None and effort == "max"
            )
            if use_responses:
                payload = {
                    "model": model,
                    "input": self._wire_responses_input(messages),
                    "max_output_tokens": DEFAULT_RESPONSES_MAX_OUTPUT_TOKENS,
                    "stream": True,
                }
                if effort:
                    payload["reasoning"] = {"effort": effort}
                data = self._send("POST", "/responses", payload, req.timeout_sec, stream=True, responses_api=True)
            else:
                payload = {"model": model, "messages": self._wire_messages(messages), "temperature": 0}
                if effort:
                    payload["reasoning_effort"] = effort
                if self.stream:
                    payload["stream"] = True
                data = self._send("POST", "/chat/completions", payload, req.timeout_sec, stream=self.stream)
            try:
                choice = data["choices"][0]["message"]
                text = str(choice.get("content") or "")
            except (KeyError, IndexError, TypeError) as exc:
                raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "OpenAI API 回包缺少 assistant 内容") from exc
            messages.append({"role": "assistant", "content": text})
            final = SessionHandle(self.backend_id, "openai_session:" + session_key,
                                  user_count=sum(1 for m in messages if m["role"] == "user"),
                                  answer_count=sum(1 for m in messages if m["role"] == "assistant"),
                                  model=model, corrections=(session.corrections if session else 0))
            with self._lock:
                self._sessions[session_key] = messages
            try:
                blocks = extract_json_blocks(text, req.expected_json_blocks)
            except AdapterStopError as exc:
                exc.session = final
                exc.session_url = final.url
                raise
            self._emit_board_status(
                req=req,
                model=model,
                status="done",
                run_id=run_id,
                started_at=started_at,
                task=task_desc,
                output_preview=f"完成 · 回包 {len(text)} 字符 · {len(blocks)} 块 JSON",
            )
            return AdapterResponse(text, blocks, self.backend_id, run_id, {}, final, model)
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

    def run(self, req: AdapterRequest, session: SessionHandle | None = None) -> AdapterResponse:
        return self._run(req, session, req.prompt_text)

    def has_session(self, session: SessionHandle | None) -> bool:
        if session is None or session.backend_id != self.backend_id:
            return False
        key = session.url.removeprefix("openai_session:")
        with self._lock:
            return session.url == "openai_session:" + key and key in self._sessions

    def ensure_session(self, session: SessionHandle, prior_turns: list[tuple[str, list[str], str]]) -> None:
        """Re-hydrate text-only prior turns when resuming a mid-scene checkpoint in a new process."""
        if session.backend_id != self.backend_id:
            return
        key = session.url.removeprefix("openai_session:")
        with self._lock:
            if session.url != "openai_session:" + key or key in self._sessions:
                return
            messages: list[dict[str, Any]] = []
            for turn_idx, (prompt_text, attachment_names, assistant_text) in enumerate(prior_turns, start=1):
                content: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
                for name in attachment_names:
                    content.append({"type": "text", "text": f"[Previously inspected board in Turn {turn_idx}: {name}]"})
                messages.append({"role": "user", "content": content})
                messages.append({"role": "assistant", "content": assistant_text})
            self._sessions[key] = messages

    def follow_up(self, session: SessionHandle, correction_prompt: str, req: AdapterRequest) -> AdapterResponse:
        if session.backend_id != self.backend_id or session.corrections:
            raise AdapterStopError(Code.USER_CANCELLED, "同一会话的修正机会已经使用")
        response = self._run(req, session, correction_prompt + "\n\n" + req.prompt_text)
        return AdapterResponse(response.raw_text, response.json_blocks, response.agent_name, response.run_id,
                              response.artifacts, SessionHandle(response.session.backend_id, response.session.url,
                                  response.session.user_count, response.session.answer_count, response.session.model, 1),
                              response.model)

    def doctor(self) -> dict[str, Any]:
        models = self._send("GET", "/models", None, 30)
        available = [item.get("id") for item in models.get("data", []) if isinstance(item, dict)]
        if self.model_hint not in available:
            raise AdapterStopError(Code.MODEL_UNAVAILABLE, "配置的 OpenAI API 模型未出现在模型列表")
        return {"passed": True, "backend": self.backend_id, "model": self.model_hint,
                "model_available": True, "endpoint_configured": True}

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
        close = getattr(client, "close", None)
        if callable(close):
            close()
