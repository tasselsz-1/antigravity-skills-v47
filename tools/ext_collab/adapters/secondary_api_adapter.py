from __future__ import annotations

import base64
import io
import json
import mimetypes
import os
import sys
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
    SessionHandle, extract_json_blocks, new_run_id,
)
from ext_collab.adapters.openai_api_adapter import (
    OpenAIApiAdapter, _REASONING_SUFFIX_RE, _TRANSIENT_GATEWAY_STATUSES,
    _model as _validate_model, _split_model_and_effort,
)

DEFAULT_SECONDARY_API_MODEL = "gpt-6.1-sol"
_SECONDARY_API_MAX_IMAGE_BYTES = 1_000_000  # gpt-6.1-sol 上游单图硬上限 1,048,576 bytes，预留 ~48KB 安全余量
_LARGE_PNG_TRANSCODE_MIN_BYTES = 256 * 1024
_LARGE_PNG_TRANSCODE_MAX_RATIO = 0.70


def _secondary_api_model(value: str | None) -> str:
    model, _ = _split_model_and_effort(value, default_model=DEFAULT_SECONDARY_API_MODEL, model_env="EXT_COLLAB_SECONDARY_MODEL")
    return model


def _secondary_api_status_error(status: int) -> AdapterStopError:
    mapping = {
        400: (Code.SUBMISSION_UNCERTAIN, "SecondaryAPI API 请求参数无效（400）"),
        401: (Code.AUTH_REQUIRED, "SecondaryAPI API 鉴权失败（401）"),
        403: (Code.PERMISSION_DENIED, "SecondaryAPI API 权限不足（403）"),
        404: (Code.MODEL_UNAVAILABLE, "SecondaryAPI API 模型或端点不可用（404）"),
        429: (Code.RATE_LIMITED, "SecondaryAPI API 请求受限（429）"),
        502: (Code.SUBMISSION_UNCERTAIN, "SecondaryAPI API 上游网关异常（502）"),
        503: (Code.RATE_LIMITED, "SecondaryAPI API 暂时不可用（503）"),
        504: (Code.GENERATION_TIMEOUT, "SecondaryAPI API 网关响应超时（504）"),
        522: (Code.GENERATION_TIMEOUT, "SecondaryAPI API 连接上游超时（522）"),
        524: (Code.GENERATION_TIMEOUT, "SecondaryAPI API 网关响应超时（524）"),
    }
    code, message = mapping.get(status, (Code.SUBMISSION_UNCERTAIN, f"SecondaryAPI API 请求失败（HTTP {status}）"))
    return AdapterStopError(code, message)


def _extract_response_output_text(obj: dict[str, Any]) -> str:
    direct = obj.get("output_text")
    if isinstance(direct, str) and direct:
        return direct
    parts: list[str] = []
    output = obj.get("output")
    if isinstance(output, list):
        for item in output:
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


class SecondaryApiAdapter(OpenAIApiAdapter):
    """SecondaryAPI Responses API adapter enforcing peak-hour block, speed gate, and independent 20-slot pool."""

    backend_id = "secondary_api"

    def __init__(self, model_hint: str | None = None, *, reasoning_effort: str | None = None,
                 api_key: str | None = None,
                 base_url: str | None = None, max_history_image_bytes: int = 8 * 1024 * 1024,
                 stream: bool = True, gateway_retries: int = 2,
                 sleep_fn: Callable[[float], None] = time.sleep,
                 client_factory: Any = None, guard: Any = None,
                 emit_board_events: bool | None = None):
        resolved_base = (base_url or os.environ.get("SECONDARY_API_BASE_URL") or "https://api.secondary-gateway.example/v1").rstrip("/")
        resolved_model, resolved_effort = _split_model_and_effort(
            model_hint,
            reasoning_effort,
            default_model=DEFAULT_SECONDARY_API_MODEL,
            model_env="EXT_COLLAB_SECONDARY_MODEL",
        )
        super().__init__(
            model_hint=resolved_model,
            reasoning_effort=resolved_effort,
            api_key=api_key,
            base_url=resolved_base,
            max_history_image_bytes=max_history_image_bytes,
            stream=stream,
            gateway_retries=gateway_retries,
            sleep_fn=sleep_fn,
            client_factory=client_factory,
            guard=guard,
            emit_board_events=emit_board_events,
        )
        self.profile = (
            f"{self.backend_id}:{self.model_hint}:{self.reasoning_effort}"
            if self.reasoning_effort
            else f"{self.backend_id}:{self.model_hint}"
        )

    def _key(self) -> str:
        # 严禁回退 OPENAI_API_KEY（遵守 secondary-api-limits.md 密钥隔离红线）
        value = self._explicit_api_key or os.environ.get("SECONDARY_API_KEY", "")
        if not str(value).strip():
            raise AdapterStopError(Code.AUTH_REQUIRED, "环境变量中未找到 SECONDARY_API_KEY（严禁回退 OPENAI_API_KEY）")
        return str(value).strip()

    def _get_secondary_guard(self):
        if self._guard is not None:
            return self._guard
        try:
            from tools.secondary_api_guard import get_secondary_guard
        except Exception as exc:
            raise AdapterStopError(Code.DEPENDENCY_MISSING, "SecondaryAPI API 独立保护库不可用") from exc
        return get_secondary_guard()

    def _httpx_client(self, timeout: float):
        with self._lock:
            if self._client is not None:
                return self._client
            if self._client_factory is not None:
                self._client = self._client_factory(timeout=timeout)
                return self._client
            try:
                import httpx  # noqa: F401
                from tools.secondary_api_guard import make_secondary_api_httpx_client
            except ImportError:
                return None
            self._client = make_secondary_api_httpx_client(timeout=timeout)
            return self._client

    @classmethod
    def _parse_responses_sse_lines(cls, lines: Iterable[str | bytes]) -> dict[str, Any]:
        chunks: list[str] = []
        done_texts: list[str] = []
        completed_text = ""
        saw_sse = False
        saw_done = False
        saw_completed = False
        event_data_lines: list[str] = []

        def _consume_event() -> bool:
            nonlocal completed_text, saw_done, saw_completed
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
            etype = str(obj.get("type") or "")
            if etype in ("response.failed", "error") or obj.get("error"):
                err = obj.get("error") or (obj.get("response") or {}).get("error")
                if isinstance(err, dict):
                    raw_code = err.get("status") or err.get("code")
                    if isinstance(raw_code, int) and 400 <= raw_code <= 599:
                        raise _secondary_api_status_error(raw_code)
                    msg = str(err.get("message") or "").strip()
                    if msg:
                        raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, f"SecondaryAPI API 流式返回错误：{msg[:160]}")
                raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "SecondaryAPI API 流式返回错误")
            if etype == "response.output_text.delta":
                delta = obj.get("delta")
                if isinstance(delta, str):
                    chunks.append(delta)
            elif etype == "response.output_text.done":
                text_val = obj.get("text")
                if isinstance(text_val, str) and text_val:
                    done_texts.append(text_val)
                saw_completed = True
            elif etype == "response.completed":
                saw_completed = True
                resp_obj = obj.get("response")
                if isinstance(resp_obj, dict):
                    extracted = _extract_response_output_text(resp_obj)
                    if extracted:
                        completed_text = extracted
            return False

        for raw_line in lines:
            line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
            line = line.rstrip("\r\n")
            stripped = line.strip()
            if not stripped:
                if _consume_event():
                    break
                continue
            if stripped.startswith(":") or stripped.startswith("event:"):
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
        if not saw_done:
            _consume_event()
        content = "".join(chunks) or "".join(done_texts) or completed_text
        if not saw_sse or (not saw_done and not saw_completed) or not content:
            raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "SecondaryAPI API 流式响应提前中断或为空")
        return {"output_text": content}

    @classmethod
    def _parse_response_bytes(cls, raw: bytes, content_type: str = "") -> dict[str, Any]:
        text = raw.decode("utf-8", errors="replace")
        if "text/event-stream" in content_type.lower() or text.lstrip().startswith(("event:", "data:")):
            return cls._parse_responses_sse_lines(text.splitlines())
        parsed = json.loads(text)
        if isinstance(parsed, dict) and "output_text" not in parsed and "output" in parsed:
            parsed["output_text"] = _extract_response_output_text(parsed)
        return parsed

    @classmethod
    def _clean_error(cls, exc: Exception) -> AdapterStopError:
        if isinstance(exc, AdapterStopError):
            return exc
        name = type(exc).__name__
        if name == "SecondaryAPIPeakHourBlockedError":
            return AdapterStopError(Code.RATE_LIMITED, f"SecondaryAPI 高峰期禁发：{exc}")
        if name == "SecondaryAPISpeedDegradedError":
            return AdapterStopError(Code.RATE_LIMITED, f"SecondaryAPI 低速熔断：{exc}")
        status = cls._extract_status(exc)
        if status:
            return _secondary_api_status_error(status)
        if isinstance(exc, (TimeoutError, OSError)):
            return AdapterStopError(Code.GENERATION_TIMEOUT, "SecondaryAPI API 网络请求失败或超时")
        return AdapterStopError(Code.SUBMISSION_UNCERTAIN, f"SecondaryAPI API 调用失败（{name}）")

    def _send_once(self, method: str, endpoint: str, payload: dict | None, timeout: float, *, stream: bool, is_vision: bool = False):
        key = self._key()
        url = self.base_url + endpoint
        headers = {
            "Authorization": "Bearer " + key,
            "Accept": "text/event-stream, application/json" if stream else "application/json",
            "User-Agent": "ext-collab-secondary_api-adapter/1.0",
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            client = self._httpx_client(timeout)
        except Exception as exc:
            raise self._clean_error(exc) from exc
        if client is not None:
            if stream and callable(getattr(client, "stream", None)):
                with client.stream(method, url, headers=headers, content=body, timeout=timeout) as response:
                    response.raise_for_status()
                    ctype = self._content_type(getattr(response, "headers", None))
                    if "text/event-stream" in ctype.lower():
                        return self._parse_responses_sse_lines(response.iter_lines())
                    return self._parse_response_bytes(response.read(), ctype)
            response = client.request(method, url, headers=headers, content=body, timeout=timeout)
            response.raise_for_status()
            ctype = self._content_type(getattr(response, "headers", None))
            if stream and "text/event-stream" in ctype.lower():
                iter_lines = getattr(response, "iter_lines", None)
                lines = iter_lines() if callable(iter_lines) else str(getattr(response, "text", "")).splitlines()
                return self._parse_responses_sse_lines(lines)
            return self._parse_response_bytes(response.content if hasattr(response, "content") else json.dumps(response.json()).encode("utf-8"), ctype)

        guard = self._get_secondary_guard()
        retries = int(getattr(getattr(guard, "config", None), "retry_max", 3))
        attempt = 0
        while True:
            attempt += 1
            lease = guard.acquire_lease(label="ext_collab_secondary_api", timeout_sec=timeout)
            released = False
            start_mono = time.perf_counter()
            try:
                req = urllib.request.Request(url, data=body, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=timeout) as response:
                        ttfb_ms = (time.perf_counter() - start_mono) * 1000.0
                        status = int(response.status)
                        ctype = self._content_type(response.headers)
                        if stream and "text/event-stream" in ctype.lower():
                            parsed = self._parse_responses_sse_lines(response)
                        else:
                            parsed = self._parse_response_bytes(response.read(), ctype)
                except urllib.error.HTTPError as exc:
                    ttfb_ms = (time.perf_counter() - start_mono) * 1000.0
                    status = int(exc.code)
                    if guard.is_retryable_status(status) and attempt <= retries:
                        delay = guard.compute_backoff_seconds(attempt, exc.headers)
                        lease.mark_rate_limited(delay, status_code=status)
                        guard.record_live_latency(ttfb_ms, status)
                        lease.release()
                        released = True
                        self._sleep_fn(delay)
                        continue
                    if guard.is_retryable_status(status):
                        delay = guard.compute_backoff_seconds(attempt, exc.headers)
                        lease.mark_rate_limited(delay, status_code=status)
                    else:
                        lease.mark_success(status)
                    guard.record_live_latency(ttfb_ms, status)
                    raise exc
                except BaseException as exc:
                    elapsed_ms = (time.perf_counter() - start_mono) * 1000.0
                    if isinstance(exc, (TimeoutError, OSError)):
                        guard.record_live_latency(elapsed_ms, None, error_reason=type(exc).__name__)
                    raise
                lease.mark_success(status)
                if not is_vision:
                    guard.record_live_latency(ttfb_ms, status)
                if status < 200 or status >= 300:
                    raise _secondary_api_status_error(status)
                return parsed
            finally:
                if not released:
                    lease.release()

    def _send(self, method: str, endpoint: str, payload: dict | None, timeout: float, *, stream: bool = False, is_vision: bool = False):
        for attempt in range(self.gateway_retries + 1):
            try:
                return self._send_once(method, endpoint, payload, timeout, stream=stream, is_vision=is_vision)
            except Exception as exc:
                if type(exc).__name__ in ("SecondaryAPIPeakHourBlockedError", "SecondaryAPISpeedDegradedError"):
                    raise self._clean_error(exc) from exc
                status = self._extract_status(exc)
                transient_net = (status is None) and isinstance(exc, (TimeoutError, OSError))
                if (status in _TRANSIENT_GATEWAY_STATUSES or transient_net) and attempt < self.gateway_retries:
                    self._sleep_fn(2.0 * (attempt + 1))
                    continue
                raise self._clean_error(exc) from exc

    @staticmethod
    def _encode_image_bytes(path: Path, mime: str) -> tuple[str, bytes]:
        raw = path.read_bytes()
        must_shrink = len(raw) > _SECONDARY_API_MAX_IMAGE_BYTES
        should_transcode = must_shrink or (mime == "image/png" and len(raw) > _LARGE_PNG_TRANSCODE_MIN_BYTES)
        if not should_transcode:
            return mime, raw
        try:
            from PIL import Image

            with Image.open(io.BytesIO(raw)) as img:
                has_alpha = "A" in img.getbands() or (img.mode == "P" and "transparency" in img.info)
                if has_alpha and not must_shrink:
                    return mime, raw
                if has_alpha:
                    rgba = img.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[-1])
                    rgb = bg
                else:
                    rgb = img.convert("RGB")

                best_bytes = b""
                for quality in (88, 82, 75, 68):
                    buf = io.BytesIO()
                    rgb.save(buf, format="JPEG", quality=quality, optimize=True)
                    cand = buf.getvalue()
                    best_bytes = cand
                    if len(cand) <= _SECONDARY_API_MAX_IMAGE_BYTES:
                        if must_shrink or len(cand) <= int(len(raw) * _LARGE_PNG_TRANSCODE_MAX_RATIO):
                            return "image/jpeg", cand
                        return mime, raw

                # 极端超大分辨率图：按 0.85 阶梯等比缩小，确保严格低于上游 1 MiB 限制
                cur = rgb
                for _ in range(6):
                    nw = max(64, int(cur.width * 0.85))
                    nh = max(64, int(cur.height * 0.85))
                    cur = cur.resize((nw, nh), Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    cur.save(buf, format="JPEG", quality=82, optimize=True)
                    cand = buf.getvalue()
                    best_bytes = cand
                    if len(cand) <= _SECONDARY_API_MAX_IMAGE_BYTES:
                        return "image/jpeg", cand
                if best_bytes and len(best_bytes) < len(raw):
                    return "image/jpeg", best_bytes
        except Exception:
            if not must_shrink:
                return mime, raw
        if len(raw) > _SECONDARY_API_MAX_IMAGE_BYTES:
            raise AdapterStopError(
                Code.UPLOAD_FAILED,
                f"图片体积超过 SecondaryAPI 单图 1MB 限制且内存压缩失败：{path.name}（{len(raw)} bytes）",
            )
        return mime, raw

    @classmethod
    def _image_part(cls, path: Path, index: int) -> dict[str, Any]:
        if not path.is_file() or path.stat().st_size <= 0:
            raise AdapterStopError(Code.UPLOAD_FAILED, f"附件不存在或为空：{path.name}")
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if not mime.startswith("image/"):
            raise AdapterStopError(Code.UPLOAD_FAILED, f"SecondaryAPI 审图附件须为图片：{path.name}")
        wire_mime, wire_bytes = cls._encode_image_bytes(path, mime)
        encoded = base64.b64encode(wire_bytes).decode("ascii")
        return {
            "type": "image_url",
            "image_url": {"url": f"data:{wire_mime};base64,{encoded}", "detail": "high"},
            "_history_size": len(wire_bytes),
            "_filename": path.name,
            "_attachment_index": index,
        }

    @staticmethod
    def _to_responses_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        wire: list[dict[str, Any]] = []
        for message in messages:
            role = str(message.get("role") or "user")
            content = message.get("content")
            if role == "assistant":
                text = content if isinstance(content, str) else "".join(
                    str(p.get("text") or "") for p in (content or []) if isinstance(p, dict)
                )
                wire.append({"role": "assistant", "content": [{"type": "output_text", "text": text}]})
                continue
            blocks: list[dict[str, Any]] = []
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type")
                    if ptype == "text":
                        blocks.append({"type": "input_text", "text": str(part.get("text") or "")})
                    elif ptype == "image_url":
                        img = part.get("image_url") if isinstance(part.get("image_url"), dict) else {}
                        url = str(img.get("url") or "")
                        if url:
                            blocks.append({
                                "type": "input_image",
                                "image_url": url,
                                "detail": str(img.get("detail") or "high"),
                            })
            elif isinstance(content, str):
                blocks.append({"type": "input_text", "text": content})
            wire.append({"role": role, "content": blocks})
        return wire

    def _run(self, req: AdapterRequest, session: SessionHandle | None, prompt: str) -> AdapterResponse:
        started_at = time.monotonic()
        if session is not None and session.backend_id != self.backend_id:
            raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "会话后端与 SecondaryAPI API 不匹配")
        model, effort = _split_model_and_effort(
            req.model_hint or self.model_hint,
            explicit_effort=None if (req.model_hint and _REASONING_SUFFIX_RE.match(str(req.model_hint).strip())) else self.reasoning_effort,
            default_model=DEFAULT_SECONDARY_API_MODEL,
            model_env="EXT_COLLAB_SECONDARY_MODEL",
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
            session_key = session.url.removeprefix("secondary_api_session:") if session else uuid4().hex
            if session and session.url != "secondary_api_session:" + session_key:
                raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "SecondaryAPI API 会话标识无效")
            with self._lock:
                if session is not None and session_key not in self._sessions:
                    raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "SecondaryAPI API 原会话历史不可用，不能安全续传")
                messages = [
                    {**m, "content": list(m["content"]) if isinstance(m.get("content"), list) else m.get("content")}
                    for m in self._sessions[session_key]
                ] if session else []
            user_content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
            user_content.extend(self._image_part(Path(path), idx) for idx, path in enumerate(req.attachments, start=1))
            user_message = {"role": "user", "content": user_content}
            messages.append(user_message)
            user_index = len(messages) - 1
            self._trim_history(messages, user_index)
            payload: dict[str, Any] = {
                "model": model,
                "input": self._to_responses_input(messages),
                "stream": self.stream,
            }
            if effort:
                payload["reasoning"] = {"effort": effort}
            data = self._send("POST", "/responses", payload, req.timeout_sec, stream=self.stream, is_vision=bool(req.attachments))
            text = _extract_response_output_text(data) if isinstance(data, dict) else ""
            if not text:
                raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "SecondaryAPI API 回包缺少 assistant 内容")
            messages.append({"role": "assistant", "content": text})
            final = SessionHandle(
                self.backend_id,
                "secondary_api_session:" + session_key,
                user_count=sum(1 for m in messages if m["role"] == "user"),
                answer_count=sum(1 for m in messages if m["role"] == "assistant"),
                model=model,
                corrections=(session.corrections if session else 0),
            )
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

    def has_session(self, session: SessionHandle | None) -> bool:
        if session is None or session.backend_id != self.backend_id:
            return False
        key = session.url.removeprefix("secondary_api_session:")
        with self._lock:
            return session.url == "secondary_api_session:" + key and key in self._sessions

    def ensure_session(self, session: SessionHandle, prior_turns: list[tuple[str, list[str], str]]) -> None:
        if session.backend_id != self.backend_id:
            return
        key = session.url.removeprefix("secondary_api_session:")
        with self._lock:
            if session.url != "secondary_api_session:" + key or key in self._sessions:
                return
            messages: list[dict[str, Any]] = []
            for turn_idx, (prompt_text, attachment_names, assistant_text) in enumerate(prior_turns, start=1):
                content: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
                for name in attachment_names:
                    content.append({"type": "text", "text": f"[Previously inspected board in Turn {turn_idx}: {name}]"})
                messages.append({"role": "user", "content": content})
                messages.append({"role": "assistant", "content": assistant_text})
            self._sessions[key] = messages

    def doctor(self) -> dict[str, Any]:
        models = self._send("GET", "/models", None, 30)
        available = [item.get("id") for item in models.get("data", []) if isinstance(item, dict)]
        if self.model_hint not in available:
            raise AdapterStopError(Code.MODEL_UNAVAILABLE, "配置的 SecondaryAPI API 模型未出现在模型列表")
        return {
            "passed": True,
            "backend": self.backend_id,
            "model": self.model_hint,
            "model_available": True,
            "endpoint_configured": True,
        }
