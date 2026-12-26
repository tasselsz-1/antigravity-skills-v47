#!/usr/bin/env python3
"""Zero-dependency pure-stdlib STDIO JSON-RPC 2.0 MCP server for Official Gemini 4 Video Eye.

Mirrors `tools/libtv_mcp/server.py` (supports both NDJSON and Content-Length framing,
UTF-8 binary stdio, stderr-only logging) without requiring `fastmcp` or `mcp`.

Exposes 5 native video tools backed by `tools/ext_collab/video_eye.py`:
- upload_episode
- analyze_segment
- analyze_temp_video
- delete_episode
- cleanup_temp_files
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Mapping

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TOOLS_DIR = _REPO_ROOT / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from ext_collab.video_eye import (  # noqa: E402
    DEFAULT_L1_L2_MODEL,
    DEFAULT_L3_L4_MODEL,
    VideoEyeClient,
    VideoEyeError,
)

SERVER_NAME = "gemini_video"
__version__ = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "upload_episode",
        "description": (
            "单次上传整集视频至官方 Gemini Files API（自动校验 44h 台账复用 file_uri，超 2GB 自动提示 -crf 16 压制，"
            "失败自动转 0-based PTS 副本重传）。专用于官方纯 Gemini 4 原生动态视频管线。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_path": {"type": "string", "description": "本地 CFR 视频文件绝对路径"},
                "ledger_path": {"type": "string", "description": "可选：file_uri 持久化台账 JSON 路径"},
                "force_reupload": {"type": "boolean", "default": False, "description": "是否强制忽略台账重新上传"},
            },
            "required": ["video_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "analyze_segment",
        "description": (
            "复用已上传整集 file_uri，按时间区间(start_offset/end_offset)、动态帧率(fps)与音频层(content_layers)调用"
            "官方纯 Gemini 4（gemini-4-hydrogen / gemini-4-neon）执行 L1/L2/L3 原生动态视频分析。"
            "严格执行三护栏：L1 禁剥音频、L4-2 强制 resolution='high'、禁止已弃用 2.5/3.8 模型。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_uri": {"type": "string", "description": "upload_episode 返回的 file_uri"},
                "mime_type": {"type": "string", "default": "video/mp4"},
                "prompt": {"type": "string", "description": "分析指令文本"},
                "stage": {"type": "string", "enum": ["L1", "L2", "L3", "L4-2"], "default": "L3"},
                "fps": {"type": "number", "description": "采样帧率 0.2-12.0（L1默认1.0 / L2默认2.0 / L3默认2.5，高动可5-6）"},
                "start_offset": {"type": ["string", "number"], "description": "起始时间偏移（支持秒数、'12.4s' 或 'MM:SS.ms'）"},
                "end_offset": {"type": ["string", "number"], "description": "结束时间偏移（支持秒数、'20.0s' 或 'MM:SS.ms'）"},
                "resolution": {"type": "string", "enum": ["low", "medium", "high", "ultra_high"]},
                "content_layers": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["frames", "audio", "transcript"]},
                    "description": "按需音频层：L1 与有对白 L3 保留 ['frames','audio']，L2 纯光场用 ['frames']",
                },
                "has_dialogue": {"type": "boolean", "default": True},
                "model": {
                    "type": "string",
                    "description": f"官方纯 Gemini 4 模型（L1/L2/L3 最终定型默认 {DEFAULT_L1_L2_MODEL}；L4-2 默认 {DEFAULT_L3_L4_MODEL}）",
                },
                "thinking_level": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "xhigh"],
                    "description": "思考深度（最终定型默认全阶段 medium）",
                },
                "json_mode": {"type": "boolean", "default": False},
                "system_instruction": {"type": "string"},
                "video_path_for_renew": {"type": "string", "description": "可选：若 48h 过期自动续传的本地原片路径"},
                "ledger_path": {"type": "string"},
            },
            "required": ["file_uri", "prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "analyze_temp_video",
        "description": (
            "专用于 L4-2 左右 AB 分屏动态对比短片精检：临时上传 → 强制 resolution='high'(280 tok/帧) + "
            "thinking_level='medium' 调用 gemini-4-hydrogen 分析 → finally 块强制删除云端临时文件（绝不占 20GB 配额）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_path": {"type": "string", "description": "本地左右 AB 分屏对比短片绝对路径"},
                "prompt": {"type": "string", "description": "L4-2 质检提示词"},
                "fps": {"type": "number", "default": 3.0},
                "keep_audio": {"type": "boolean", "default": False, "description": "是否保留音频核对口型/节奏"},
                "model": {"type": "string", "default": DEFAULT_L3_L4_MODEL},
                "thinking_level": {"type": "string", "enum": ["low", "medium", "high", "xhigh"], "default": "medium"},
                "json_mode": {"type": "boolean", "default": True},
                "system_instruction": {"type": "string"},
            },
            "required": ["video_path", "prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "delete_episode",
        "description": "单集全部生产与质检完成后，主动删除云端保留的整集视频文件并清理本地台账。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_name": {"type": "string", "description": "upload_episode 返回的 file_name（如 files/xxx）"},
                "ledger_path": {"type": "string", "description": "可选：同步清理的台账路径"},
            },
            "required": ["file_name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cleanup_temp_files",
        "description": "巡检并清扫官方 Gemini Files API 中残留的过期临时质检视频（默认匹配 qc_tmp_ 且超过 2 小时）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prefix": {"type": "string", "default": "qc_tmp_"},
                "max_age_hours": {"type": "number", "default": 2.0},
                "dry_run": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
]


def _rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_result(payload: Any) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _tool_error(exc: Exception) -> dict[str, Any]:
    code = getattr(exc, "code", type(exc).__name__)
    payload = {"error": True, "code": str(code), "message": str(exc)}
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        "isError": True,
    }


def _call_tool(client: VideoEyeClient, name: str, args: Mapping[str, Any]) -> Any:
    if name == "upload_episode":
        return client.upload_episode(
            video_path=args["video_path"],
            ledger_path=args.get("ledger_path"),
            force_reupload=bool(args.get("force_reupload", False)),
        )
    if name == "analyze_segment":
        return client.analyze_segment(
            file_uri=args["file_uri"],
            mime_type=str(args.get("mime_type") or "video/mp4"),
            prompt=args["prompt"],
            stage=str(args.get("stage") or "L3"),
            fps=args.get("fps"),
            start_offset=args.get("start_offset"),
            end_offset=args.get("end_offset"),
            resolution=args.get("resolution"),
            content_layers=args.get("content_layers"),
            has_dialogue=bool(args.get("has_dialogue", True)),
            model=args.get("model"),
            thinking_level=args.get("thinking_level"),
            json_mode=bool(args.get("json_mode", False)),
            system_instruction=args.get("system_instruction"),
            video_path_for_renew=args.get("video_path_for_renew"),
            ledger_path=args.get("ledger_path"),
        )
    if name == "analyze_temp_video":
        return client.analyze_temp_video(
            video_path=args["video_path"],
            prompt=args["prompt"],
            fps=float(args.get("fps", 3.0)),
            keep_audio=bool(args.get("keep_audio", False)),
            model=args.get("model"),
            thinking_level=args.get("thinking_level", "medium"),
            json_mode=bool(args.get("json_mode", True)),
            system_instruction=args.get("system_instruction"),
        )
    if name == "delete_episode":
        return client.delete_episode(
            file_name=args["file_name"],
            ledger_path=args.get("ledger_path"),
        )
    if name == "cleanup_temp_files":
        return client.cleanup_temp_files(
            prefix=str(args.get("prefix") or "qc_tmp_"),
            max_age_hours=float(args.get("max_age_hours", 2.0)),
            dry_run=bool(args.get("dry_run", False)),
        )
    raise ValueError(f"Unknown tool: {name}")


def handle_json_rpc(client: VideoEyeClient, message: Any) -> dict[str, Any] | None:
    if not isinstance(message, Mapping):
        return _rpc_error(None, -32600, "Invalid Request: expected JSON object")
    req_id = message.get("id")
    method = message.get("method")
    params = message.get("params") or {}

    if not isinstance(method, str):
        return _rpc_error(req_id, -32600, "Invalid Request: missing 'method'")

    # Notifications (no id) require no response
    if req_id is None and method.startswith("notifications/"):
        return None

    try:
        if method == "initialize":
            client_proto = params.get("protocolVersion") if isinstance(params, Mapping) else None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto or PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": __version__},
                    "instructions": (
                        "官方纯 Gemini 4 原生动态视频 MCP（gemini_video）：专责 L1/L2/L3 原片拆解与 "
                        "L4-2 左右分屏动态精检（强制 high 分辨率）。严禁用于静态单图/多图审图（静态审图走 GPT API）。"
                    ),
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            if not isinstance(params, Mapping):
                return _rpc_error(req_id, -32602, "Invalid params: expected object")
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name.strip():
                return _rpc_error(req_id, -32602, "Invalid params: 'name' must be a non-empty string")
            tool_args = params.get("arguments")
            if tool_args is None:
                tool_args = {}
            elif not isinstance(tool_args, Mapping):
                return _rpc_error(req_id, -32602, "Invalid params: 'arguments' must be an object")

            try:
                result = _call_tool(client, tool_name.strip(), tool_args)
                return {"jsonrpc": "2.0", "id": req_id, "result": _tool_result(result)}
            except (VideoEyeError, ValueError, KeyError, FileNotFoundError) as exc:
                return {"jsonrpc": "2.0", "id": req_id, "result": _tool_error(exc)}
            except Exception as exc:
                sys.stderr.write(f"[{SERVER_NAME}] tool '{tool_name}' unexpected error: {exc!r}\n")
                sys.stderr.flush()
                return {"jsonrpc": "2.0", "id": req_id, "result": _tool_error(exc)}

        return _rpc_error(req_id, -32601, f"Method not found: {method}")
    except Exception as exc:
        sys.stderr.write(f"[{SERVER_NAME}] protocol error: {exc!r}\n")
        sys.stderr.flush()
        return _rpc_error(req_id, -32603, "Internal error", str(exc))


def _read_exact(stream: Any, length: int) -> bytes:
    chunks: list[bytes] = []
    remaining = length
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_stdio_message(in_stream: Any) -> tuple[str | None, str]:
    while True:
        first_line = in_stream.readline()
        if not first_line:
            return None, "ndjson"
        stripped = first_line.strip()
        if not stripped:
            continue

        lower = stripped.lower()
        if lower.startswith(b"content-length:") or lower.startswith(b"content-type:"):
            headers: dict[str, str] = {}
            line_bytes = stripped
            while True:
                if b":" in line_bytes:
                    k, v = line_bytes.split(b":", 1)
                    headers[k.decode("ascii", errors="replace").strip().lower()] = (
                        v.decode("ascii", errors="replace").strip()
                    )
                next_line = in_stream.readline()
                if not next_line or not next_line.strip():
                    break
                line_bytes = next_line.strip()
            try:
                length = int(headers.get("content-length", ""))
            except ValueError:
                return "{invalid-content-length", "content-length"
            body = _read_exact(in_stream, max(0, length))
            if len(body) < length:
                return None, "content-length"
            return body.decode("utf-8", errors="replace"), "content-length"

        return stripped.decode("utf-8", errors="replace"), "ndjson"


def _write_stdio_message(out_stream: Any, payload: Mapping[str, Any], frame_mode: str) -> None:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if frame_mode == "content-length":
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        out_stream.write(header + raw)
    else:
        out_stream.write(raw + b"\n")
    out_stream.flush()


def serve_stdio(client: VideoEyeClient | None = None) -> int:
    active_client = client if client is not None else VideoEyeClient()
    in_stream = sys.stdin.buffer
    out_stream = sys.stdout.buffer
    try:
        while True:
            raw_text, frame_mode = _read_stdio_message(in_stream)
            if raw_text is None:
                return 0
            try:
                message = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                _write_stdio_message(
                    out_stream,
                    _rpc_error(None, -32700, f"Parse error: {exc.msg}"),
                    frame_mode,
                )
                continue
            response = handle_json_rpc(active_client, message)
            if response is not None:
                _write_stdio_message(out_stream, response, frame_mode)
    finally:
        if client is None:
            active_client.close()


def main() -> int:
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
