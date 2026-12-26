"""Pure Python 3.11 stdlib MCP server (JSON-RPC 2.0 over stdio) for LibTV CLI.

Supports both standard MCP NDJSON (line-delimited JSON, default) and
Content-Length framed stdio messages on Windows/POSIX with explicit UTF-8 I/O.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any, Mapping

_PACKAGE_ROOT = str(Path(__file__).resolve().parents[2])
if _PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, _PACKAGE_ROOT)

from tools.libtv_mcp import (  # noqa: E402
    LibTVClient,
    LibTVError,
    VALID_V47_CHANNELS,
    __version__,
    get_segment_plan,
    get_v47_segment_plan,
    merge_image_request_settings,
    merge_video_request_settings,
    resolve_v47_paths,
)

SERVER_NAME = "libtv"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
DEFAULT_OFFLINE_SCHEMA_DIR = (
    Path(_PACKAGE_ROOT) / "tools" / "libtv_mcp" / "schemas"
)
LEGACY_OFFLINE_SCHEMA_DIR = (
    Path(_PACKAGE_ROOT) / ".agent-tasks" / "libtv-cli-mcp" / "schemas"
)

_RATIO_KEYS = frozenset({"ratio", "aspect_ratio", "ratio_auto", "ratio_t2v", "aspect"})
_DURATION_KEYS = frozenset({"duration", "duration_auto"})
_SOUND_KEYS = frozenset({"enablesound", "audio", "enable_sound"})
_COUNT_KEYS = frozenset({"count", "n"})
_FORMAT_KEYS = frozenset({"output_format", "format"})


def _json_safe(value: Any) -> Any:
    """Recursively convert Paths and dataclasses/objects to JSON-safe values."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _json_safe(value.to_dict())
    return str(value)


def _build_client() -> LibTVClient:
    """Instantiate LibTVClient with optional LIBTV_OFFLINE_SCHEMA_DIR fallback."""
    env_offline = os.environ.get("LIBTV_OFFLINE_SCHEMA_DIR", "").strip()
    offline_dir: Path | None = None
    if env_offline:
        offline_dir = Path(env_offline).expanduser()
    elif DEFAULT_OFFLINE_SCHEMA_DIR.is_dir():
        offline_dir = DEFAULT_OFFLINE_SCHEMA_DIR
    elif LEGACY_OFFLINE_SCHEMA_DIR.is_dir():
        offline_dir = LEGACY_OFFLINE_SCHEMA_DIR
    return LibTVClient(offline_schema_dir=offline_dir)


def _merge_setting_if_absent(
    merged: dict[str, Any],
    target_key: str,
    value: Any,
    alias_keys: frozenset[str],
) -> None:
    """Set target_key=value only when value is given and no alias exists in merged."""
    if value is None:
        return
    existing_lower = {str(k).lower() for k in merged}
    if existing_lower & alias_keys:
        return
    merged[target_key] = value


def _extract_string_list(args: Mapping[str, Any], *keys: str) -> list[str]:
    """Collect string file/URL lists across one or more parameter aliases."""
    out: list[str] = []
    for key in keys:
        raw = args.get(key)
        if raw is None:
            continue
        if isinstance(raw, (str, Path)) or not isinstance(raw, list):
            raise ValueError(f"Parameter '{key}' must be a list of strings")
        for idx, item in enumerate(raw):
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"Parameter '{key}[{idx}]' must be a non-empty string")
            out.append(item)
    return out


def _require_str(args: Mapping[str, Any], key: str) -> str:
    """Validate and return a required non-empty string argument."""
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"Missing or invalid required string parameter '{key}'")
    return val.strip()


def _optional_str(args: Mapping[str, Any], key: str) -> str | None:
    """Return stripped optional string or None; reject non-string values."""
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"Parameter '{key}' must be a string")
    stripped = val.strip()
    return stripped if stripped else None


def _optional_int(args: Mapping[str, Any], key: str, default: int | None = None) -> int | None:
    """Return optional integer (rejecting bool), or default when omitted."""
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"Parameter '{key}' must be an integer")
    return val


def _optional_float(args: Mapping[str, Any], key: str) -> float | None:
    """Return optional float/int as float (rejecting bool)."""
    val = args.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"Parameter '{key}' must be a number")
    return float(val)


def _optional_bool(args: Mapping[str, Any], key: str, default: bool) -> bool:
    """Return boolean argument or default; reject non-boolean values."""
    val = args.get(key)
    if val is None:
        return default
    if not isinstance(val, bool):
        raise ValueError(f"Parameter '{key}' must be a boolean")
    return val


def _optional_dict(args: Mapping[str, Any], key: str) -> dict[str, Any]:
    """Return shallow copy of optional dict parameter or empty dict."""
    val = args.get(key)
    if val is None:
        return {}
    if not isinstance(val, Mapping):
        raise ValueError(f"Parameter '{key}' must be an object")
    return dict(val)


def _tool_result(payload: Any) -> dict[str, Any]:
    """Build an MCP 2025-06-18 successful tool call response."""
    safe_payload = _json_safe(payload)
    res: dict[str, Any] = {
        "content": [
            {
                "type": "text",
                "text": json.dumps(safe_payload, ensure_ascii=False, indent=2),
            }
        ],
        "isError": False,
    }
    if isinstance(safe_payload, dict):
        res["structuredContent"] = safe_payload
    return res


def _tool_error(exc: Exception) -> dict[str, Any]:
    """Build a structured MCP 2025-06-18 error response without crashing server."""
    if isinstance(exc, LibTVError):
        payload: dict[str, Any] = {
            "ok": False,
            "error_type": type(exc).__name__,
            "code": exc.code,
            "retryable": exc.retryable,
            "cli_code": exc.cli_code,
            "message": exc.message,
            "details": _json_safe(exc.details),
        }
        if exc.exit_code is not None:
            payload["exit_code"] = exc.exit_code
    else:
        code = (
            "FILE_NOT_FOUND"
            if isinstance(exc, FileNotFoundError)
            else ("INVALID_ARGUMENTS" if isinstance(exc, ValueError) else "INTERNAL_ERROR")
        )
        payload = {
            "ok": False,
            "error_type": type(exc).__name__,
            "code": code,
            "retryable": False,
            "cli_code": None,
            "message": str(exc) or type(exc).__name__,
            "details": {},
        }
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, indent=2),
            }
        ],
        "structuredContent": payload,
        "isError": True,
    }


def _rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    """Construct a JSON-RPC 2.0 error object."""
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = _json_safe(data)
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


_GENERATION_COMMON_PROPS: dict[str, Any] = {
    "project_id": {"type": "string", "description": "目标画布项目 UUID；与 project_name 二选一。"},
    "project_name": {"type": "string", "description": "目标画布项目名称（未提供 project_id 时按名复用或创建）。"},
    "node_name": {"type": "string", "description": "新建节点名称（可选）。"},
    "x": {"type": "integer", "description": "画布节点 X 坐标（可选）。"},
    "y": {"type": "integer", "description": "画布节点 Y 坐标（可选）。"},
    "out_file": {"type": "string", "description": "执行完成后自动下载落盘的本地文件路径（可选）。"},
    "without_ai_watermark": {"type": "boolean", "default": True, "description": "下载时是否请求去水印，默认 true。"},
    "dry_run": {"type": "boolean", "default": False, "description": "0 积分：仅做本地 Schema 校验并预览 argv，不上传不建节点。"},
    "stage_only": {"type": "boolean", "default": False, "description": "0 积分：上传素材并在画布创建节点，但不执行 --run 计费推理。"},
    "timeout": {"type": "number", "description": "运行或下载超时时间（秒，可选）。"},
    "project_preference": {"type": "string", "description": "可选项目级画幅偏好（如 9:16 / 16:9，优先级低于总表显式比例与命令行/显式参数）。"},
    "ledger_path": {"type": "string", "description": "可选 JSONL 防双扣续跑账本路径（非 dry_run 未传时自动落默认 WAL 账本）。"},
    "force": {"type": "boolean", "default": False, "description": "是否强制跳过已完成复用并重新计费生成（默认 false）。"},
    "resume_legacy": {"type": "boolean", "default": False, "description": "是否允许在核验真实视频宽高与模型后复用无指纹旧账本成片（默认 false）。"},
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "libtv_account_info",
        "description": "只读查询当前 LibTV 登录账号身份与 VIP 状态（0 积分；CLI v1.0.2 不返回具体积分余额）。Query LibTV account identity and VIP status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh": {"type": "boolean", "default": False, "description": "是否强制刷新缓存。"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "libtv_list_projects",
        "description": "只读分页列出 LibTV 画布项目列表（0 积分）。List LibTV canvas projects.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page": {"type": "integer", "minimum": 1, "default": 1, "description": "页码，默认 1。"},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50, "description": "每页数量，默认 50。"},
                "name": {"type": "string", "description": "按项目名称子串过滤（可选）。"},
                "team_id": {"type": "integer", "description": "团队 ID（可选）。"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "libtv_list_models",
        "description": "只读列出 LibTV 可用视频/图像模型目录（0 积分）。List available LibTV models.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "modality": {
                    "type": "string",
                    "enum": ["video", "image", "all"],
                    "default": "all",
                    "description": "模型模态过滤：video / image / all（默认 all）。",
                },
                "refresh": {"type": "boolean", "default": False, "description": "是否强制刷新模型目录缓存。"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "libtv_get_model_schema",
        "description": "只读查询指定模型各模式的动态参数 Schema（默认返回精简摘要，0 积分）。Inspect dynamic parameter schema for a model.",
        "inputSchema": {
            "type": "object",
            "required": ["model"],
            "properties": {
                "model": {"type": "string", "description": "模型名称、别名或 model_key（如 Wan 3.0 Prime / Vidu Q4 Preview）。"},
                "modality": {"type": "string", "enum": ["video", "image"], "description": "可选：限定模态（video 或 image）。"},
                "summarize": {"type": "boolean", "default": True, "description": "是否返回精简摘要（默认 true；false 返回完整原始 Schema）。"},
                "refresh": {"type": "boolean", "default": False, "description": "是否强制刷新缓存。"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "libtv_parse_episode",
        "description": "只读解析剧集目录或视频复刻 V4.7 第三棒投喂总表（第三棒_视频推流投喂总表.json）（0 积分）。传 segment_id 返回单段完整计划（含 rendered_prompt 与 mixed_slots）；不传返回剧集总览。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "episode_dir": {"type": "string", "description": "独立剧集目录绝对路径（与 delivery_manifest / project_root+episode 二选一）。"},
                "delivery_manifest": {"type": "string", "description": "V4.7 第三棒《第三棒_视频推流投喂总表.json》路径或所在工作区目录。"},
                "project_root": {"type": "string", "description": "V4.7 项目根目录（与 episode 配合自动定位第三棒投喂总表）。"},
                "episode": {"type": "string", "description": "V4.7 分集名（如 第01集，与 project_root 配合使用）。"},
                "channel": {
                    "type": "string",
                    "enum": ["seedance", "all", "flow"],
                    "default": "seedance",
                    "description": "V4.7 通道过滤：默认 seedance（仅筛即梦/Seedance 段，防误跑 Flow 段）；可选 all / flow。",
                },
                "segment_id": {"type": "string", "description": "可选：分段 ID（如 segment_02）。"},
                "include_pending": {"type": "boolean", "default": False, "description": "是否包含待定/未定稿分段（默认 false）。"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "libtv_generate_video",
        "description": "动态 Schema 校验并生成/预检视频节点（支持 gflow 风格快捷参数、首尾帧及 mixed2video 多模态混排；dry_run/stage_only 为 0 积分）。",
        "inputSchema": {
            "type": "object",
            "required": ["prompt"],
            "properties": {
                "prompt": {"type": "string", "description": "视频提示词正文（mixed2video 模式使用 {{Mixed 1}} / {{Mixed 2}} ... 按 mixedListOrder 顺序引用图/视/音槽位）。"},
                "model": {"type": "string", "default": "Wan 3.0 Prime", "description": "视频模型名或 key，默认 Wan 3.0 Prime。"},
                "mode": {"type": "string", "description": "生成模式（如 mixed2video / frames2video / singleImage2video / text2video），可自动推断。"},
                "aspect": {"type": "string", "description": "快捷宽高比（映射为 ratio/aspect_ratio，如 16:9 / 9:16），settings 显式指定优先。"},
                "duration": {"type": "integer", "description": "快捷时长（秒），settings 显式指定优先。"},
                "resolution": {"type": "string", "description": "快捷分辨率（如 720p / 1080p），settings 显式指定优先。"},
                "enable_sound": {"type": "boolean", "description": "快捷声音开关（映射为 enableSound/audio），settings 显式指定优先。"},
                "settings": {"type": "object", "description": "显式模型参数字典（优先级高于顶层快捷参数）。"},
                "initial_frame": {"type": "string", "description": "首帧本地图片路径（可选；并入 images 首部）。"},
                "end_frame": {"type": "string", "description": "尾帧本地图片路径（可选；需同时提供 initial_frame）。"},
                "reference_images": {"type": "array", "items": {"type": "string"}, "description": "参考图路径列表（gflow 别名）。"},
                "images": {"type": "array", "items": {"type": "string"}, "description": "参考图路径列表。"},
                "reference_audios": {"type": "array", "items": {"type": "string"}, "description": "参考音频路径列表（gflow 别名）。"},
                "audios": {"type": "array", "items": {"type": "string"}, "description": "参考音频路径列表。"},
                "reference_videos": {"type": "array", "items": {"type": "string"}, "description": "参考视频路径列表（gflow 别名）。"},
                "videos": {"type": "array", "items": {"type": "string"}, "description": "参考视频路径列表。"},
                "mixed_slots": {
                    "type": "array",
                    "description": "严格顺序的多模态混排槽位（支持路径字符串或 {file_path, media_kind, label} 对象）。",
                    "items": {"oneOf": [{"type": "string"}, {"type": "object"}]},
                },
                "segment_id": {"type": "string", "description": "可选逻辑分段/任务 ID（用于复合键防双扣账本索引）。"},
                **_GENERATION_COMMON_PROPS,
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    {
        "name": "libtv_generate_image",
        "description": "动态 Schema 校验并生成/预检图像节点（支持 gflow 风格快捷参数；dry_run/stage_only 为 0 积分）。",
        "inputSchema": {
            "type": "object",
            "required": ["prompt"],
            "properties": {
                "prompt": {"type": "string", "description": "图像生成提示词正文。"},
                "model": {"type": "string", "default": "Lib Image 2.6 Pro", "description": "图像模型名或 key，默认 Lib Image 2.6 Pro。"},
                "mode": {"type": "string", "description": "图像生成模式（如 image2image），可自动推断。"},
                "aspect": {"type": "string", "description": "快捷宽高比（映射为 ratio/aspect_ratio），settings 显式指定优先。"},
                "resolution": {"type": "string", "description": "快捷分辨率（如 1k / 2k / 4k），settings 显式指定优先。"},
                "count": {"type": "integer", "description": "生成张数（映射为 count/n），settings 显式指定优先。"},
                "output_format": {"type": "string", "description": "输出图片格式（如 png / jpg / webp），settings 显式指定优先。"},
                "quality": {"type": "string", "description": "图像质量等级（可选），settings 显式指定优先。"},
                "background": {"type": "string", "description": "背景模式（可选），settings 显式指定优先。"},
                "settings": {"type": "object", "description": "显式模型参数字典（优先级高于顶层快捷参数）。"},
                "reference_images": {"type": "array", "items": {"type": "string"}, "description": "参考图路径列表（gflow 别名）。"},
                "images": {"type": "array", "items": {"type": "string"}, "description": "参考图路径列表。"},
                "segment_id": {"type": "string", "description": "可选逻辑分段/任务 ID（用于复合键防双扣账本索引）。"},
                **_GENERATION_COMMON_PROPS,
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    {
        "name": "libtv_generate_episode_segment",
        "description": "解析独立剧集目录或 V4.7 第三棒投喂总表的指定分段，按 Mixed 1..N 精确槽位序校验、暂存或生成视频（dry_run/stage_only 为 0 积分）。",
        "inputSchema": {
            "type": "object",
            "required": ["segment_id"],
            "properties": {
                "episode_dir": {"type": "string", "description": "独立剧集目录绝对路径（与 delivery_manifest / project_root+episode 二选一）。"},
                "delivery_manifest": {"type": "string", "description": "V4.7 第三棒《第三棒_视频推流投喂总表.json》路径或所在工作区目录。"},
                "project_root": {"type": "string", "description": "V4.7 项目根目录（与 episode 配合使用）。"},
                "episode": {"type": "string", "description": "V4.7 分集名（如 第01集，与 project_root 配合使用）。"},
                "channel": {
                    "type": "string",
                    "enum": ["seedance", "all", "flow"],
                    "default": "seedance",
                    "description": "V4.7 通道过滤：默认 seedance（仅筛即梦/Seedance 段）；可选 all / flow。",
                },
                "segment_id": {"type": "string", "description": "分段 ID（如 segment_02）。"},
                "model": {"type": "string", "default": "Wan 3.0 Prime", "description": "视频模型名或 key，默认 Wan 3.0 Prime。"},
                "mode": {"type": "string", "default": "mixed2video", "description": "生成模式，默认 mixed2video。"},
                "aspect": {"type": "string", "description": "快捷宽高比，settings 显式指定优先。"},
                "duration": {"type": "integer", "description": "快捷时长（秒），settings 显式指定优先。"},
                "resolution": {"type": "string", "description": "快捷分辨率，settings 显式指定优先。"},
                "enable_sound": {"type": "boolean", "description": "快捷声音开关，settings 显式指定优先。"},
                "settings": {"type": "object", "description": "显式模型参数字典（优先级高于顶层快捷参数与剧集自动推断）。"},
                "include_pending": {"type": "boolean", "default": False, "description": "是否允许运行待定/未定稿分段（默认 false）。"},
                **_GENERATION_COMMON_PROPS,
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    {
        "name": "libtv_list_nodes",
        "description": "只读列出指定画布项目内的全部节点（0 积分）。List nodes in a canvas project.",
        "inputSchema": {
            "type": "object",
            "required": ["project_id"],
            "properties": {
                "project_id": {"type": "string", "description": "画布项目 UUID。"},
                "group": {"type": "string", "description": "可选：按节点分组过滤。"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "libtv_node_status",
        "description": "只读查询单个画布节点的最新状态、data.params 与输出 URL（0 积分）。Inspect a canvas node status.",
        "inputSchema": {
            "type": "object",
            "required": ["project_id", "node_id"],
            "properties": {
                "project_id": {"type": "string", "description": "画布项目 UUID。"},
                "node_id": {"type": "string", "description": "节点 UUID/key。"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "libtv_download",
        "description": "下载已完成画布节点的输出成片到本地文件并校验最小字节数（0 积分）。Download a completed node output.",
        "inputSchema": {
            "type": "object",
            "required": ["project_id", "node_id", "out_file"],
            "properties": {
                "project_id": {"type": "string", "description": "画布项目 UUID。"},
                "node_id": {"type": "string", "description": "节点 UUID/key。"},
                "out_file": {"type": "string", "description": "本地保存路径。"},
                "without_ai_watermark": {"type": "boolean", "default": True, "description": "是否请求去水印，默认 true。"},
                "min_bytes": {"type": "integer", "minimum": 1, "default": 1024, "description": "最小有效文件字节数校验阈值，默认 1024。"},
                "timeout": {"type": "number", "description": "下载超时时间（秒，可选）。"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    {
        "name": "libtv_delete_node",
        "description": "删除指定画布项目中的单个节点及其连线（0 积分）。Delete a node from a canvas project.",
        "inputSchema": {
            "type": "object",
            "required": ["project_id", "node_id"],
            "properties": {
                "project_id": {"type": "string", "description": "画布项目 UUID。"},
                "node_id": {"type": "string", "description": "待删除节点 UUID/key。"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    },
]


def _merge_video_shortcuts(args: Mapping[str, Any], settings: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Merge top-level gflow-style video shortcuts via shared request_resolver (preserving priority)."""
    merged, _explicit_ratio, shortcut_aspect = merge_video_request_settings(
        settings,
        aspect=_optional_str(args, "aspect"),
        duration=_optional_int(args, "duration"),
        resolution=_optional_str(args, "resolution"),
        enable_sound=args.get("enable_sound"),
    )
    return merged, shortcut_aspect


def _common_gen_kwargs(args: Mapping[str, Any]) -> dict[str, Any]:
    """Extract shared canvas/execution arguments for generation tools."""
    return {
        "project_id": _optional_str(args, "project_id"),
        "project_name": _optional_str(args, "project_name"),
        "node_name": _optional_str(args, "node_name"),
        "x": _optional_int(args, "x"),
        "y": _optional_int(args, "y"),
        "out_file": _optional_str(args, "out_file"),
        "without_ai_watermark": _optional_bool(args, "without_ai_watermark", True),
        "dry_run": _optional_bool(args, "dry_run", False),
        "stage_only": _optional_bool(args, "stage_only", False),
        "timeout": _optional_float(args, "timeout"),
    }


def _video_ledger_kwargs(args: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "project_preference": _optional_str(args, "project_preference"),
        "ledger_path": _optional_str(args, "ledger_path"),
        "force": _optional_bool(args, "force", False),
        "resume_legacy": _optional_bool(args, "resume_legacy", False),
    }


def _call_tool(client: LibTVClient, name: str, raw_args: Mapping[str, Any]) -> Any:
    """Dispatch an MCP tools/call invocation to the corresponding LibTVClient method."""
    args = dict(raw_args)
    if name == "libtv_account_info":
        refresh = _optional_bool(args, "refresh", False)
        info = client.account_info(refresh=refresh)
        return {**info, "is_vip": client.is_vip(refresh=False)}

    if name == "libtv_list_projects":
        page = _optional_int(args, "page", 1) or 1
        page_size = _optional_int(args, "page_size", 50) or 50
        proj_name = _optional_str(args, "name")
        team_id = _optional_int(args, "team_id")
        items = client.list_projects(page=page, page_size=page_size, name=proj_name, team_id=team_id)
        return {"projects": items, "count": len(items), "page": page, "page_size": page_size}

    if name == "libtv_list_models":
        mod_raw = _optional_str(args, "modality")
        if mod_raw is not None and mod_raw not in {"video", "image", "all"}:
            raise ValueError(f"Unsupported modality {mod_raw!r}; expected 'video', 'image', or 'all'")
        mod_filter = None if mod_raw in {None, "all"} else mod_raw
        refresh = _optional_bool(args, "refresh", False)
        items = client.list_models(modality=mod_filter, refresh=refresh)
        return {"models": items, "count": len(items), "modality": mod_raw or "all"}

    if name == "libtv_get_model_schema":
        model = _require_str(args, "model")
        mod = _optional_str(args, "modality")
        if mod is not None and mod not in {"video", "image"}:
            raise ValueError(f"Unsupported modality {mod!r}; expected 'video' or 'image'")
        summarize = _optional_bool(args, "summarize", True)
        refresh = _optional_bool(args, "refresh", False)
        return client.get_model_schema(model, modality=mod, refresh=refresh, summarize=summarize)

    if name == "libtv_parse_episode":
        ep_dir = _optional_str(args, "episode_dir")
        delivery_manifest = _optional_str(args, "delivery_manifest")
        project_root = _optional_str(args, "project_root")
        episode = _optional_str(args, "episode")
        channel = (_optional_str(args, "channel") or "seedance").lower()
        if channel not in VALID_V47_CHANNELS:
            raise ValueError(f"Unsupported channel {channel!r}; expected one of {VALID_V47_CHANNELS}")
        has_v47 = bool(delivery_manifest or project_root or episode)
        if ep_dir and has_v47:
            raise ValueError("Cannot combine 'episode_dir' with 'delivery_manifest'/'project_root'/'episode'")
        if not ep_dir and not has_v47:
            raise ValueError("Provide either 'episode_dir' or V4.7 ('delivery_manifest' / 'project_root'+'episode')")
        include_pending = _optional_bool(args, "include_pending", False)
        seg_raw = args.get("segment_id")
        if has_v47:
            manifest_path, _ = resolve_v47_paths(
                delivery_manifest=delivery_manifest,
                project_root=project_root,
                episode=episode,
            )
            if seg_raw is not None and str(seg_raw).strip():
                plan = get_v47_segment_plan(
                    manifest_path, seg_raw, channel=channel, include_pending=include_pending
                )
                return _json_safe(plan.to_dict())
            return client.parse_v47_episode(
                delivery_manifest=manifest_path,
                channel=channel,
                include_pending=include_pending,
            )
        assert ep_dir is not None
        if seg_raw is not None and str(seg_raw).strip():
            plan = get_segment_plan(ep_dir, seg_raw, include_pending=include_pending)
            return _json_safe(plan.to_dict())
        return client.parse_episode(ep_dir, include_pending=include_pending)

    if name == "libtv_generate_video":
        prompt = _require_str(args, "prompt")
        model = _optional_str(args, "model") or "Wan 3.0 Prime"
        mode = _optional_str(args, "mode")
        settings, shortcut_aspect = _merge_video_shortcuts(args, _optional_dict(args, "settings"))
        initial_frame = _optional_str(args, "initial_frame")
        end_frame = _optional_str(args, "end_frame")
        if end_frame and not initial_frame:
            raise ValueError("Parameter 'end_frame' requires 'initial_frame' to be provided")
        frame_imgs = [f for f in (initial_frame, end_frame) if f]
        images = frame_imgs + _extract_string_list(args, "images", "reference_images")
        audios = _extract_string_list(args, "audios", "reference_audios")
        videos = _extract_string_list(args, "videos", "reference_videos")
        mixed_slots = args.get("mixed_slots")
        if mixed_slots is not None and not isinstance(mixed_slots, list):
            raise ValueError("Parameter 'mixed_slots' must be an array")
        if initial_frame and end_frame and mode is None and not audios and not videos and not mixed_slots:
            mode = "frames2video"
        return client.generate_video(
            prompt,
            model=model,
            mode_type=mode,
            settings=settings or None,
            shortcut_aspect=shortcut_aspect,
            images=images or None,
            audios=audios or None,
            videos=videos or None,
            mixed_slots=mixed_slots,
            segment_id=_optional_str(args, "segment_id"),
            **_common_gen_kwargs(args),
            **_video_ledger_kwargs(args),
        )

    if name == "libtv_generate_image":
        prompt = _require_str(args, "prompt")
        model = _optional_str(args, "model") or "Lib Image 2.6 Pro"
        mode = _optional_str(args, "mode")
        settings, _explicit_ratio, shortcut_aspect = merge_image_request_settings(
            _optional_dict(args, "settings"),
            aspect=_optional_str(args, "aspect"),
            resolution=_optional_str(args, "resolution"),
            count=_optional_int(args, "count"),
            output_format=_optional_str(args, "output_format"),
            quality=_optional_str(args, "quality"),
            background=_optional_str(args, "background"),
        )
        images = _extract_string_list(args, "images", "reference_images")
        return client.generate_image(
            prompt,
            model=model,
            mode_type=mode,
            settings=settings or None,
            shortcut_aspect=shortcut_aspect,
            images=images or None,
            segment_id=_optional_str(args, "segment_id"),
            **_common_gen_kwargs(args),
            **_video_ledger_kwargs(args),
        )

    if name == "libtv_generate_episode_segment":
        ep_dir = _optional_str(args, "episode_dir")
        delivery_manifest = _optional_str(args, "delivery_manifest")
        project_root = _optional_str(args, "project_root")
        episode = _optional_str(args, "episode")
        channel = (_optional_str(args, "channel") or "seedance").lower()
        if channel not in VALID_V47_CHANNELS:
            raise ValueError(f"Unsupported channel {channel!r}; expected one of {VALID_V47_CHANNELS}")
        seg_raw = args.get("segment_id")
        if seg_raw is None or (isinstance(seg_raw, str) and not seg_raw.strip()):
            raise ValueError("Missing or invalid required parameter 'segment_id'")
        model = _optional_str(args, "model") or "Wan 3.0 Prime"
        mode = _optional_str(args, "mode") or "mixed2video"
        settings, shortcut_aspect = _merge_video_shortcuts(args, _optional_dict(args, "settings"))
        include_pending = _optional_bool(args, "include_pending", False)
        return client.generate_episode_segment(
            ep_dir,
            seg_raw,
            delivery_manifest=delivery_manifest,
            project_root=project_root,
            episode=episode,
            channel=channel,
            model=model,
            mode_type=mode,
            settings=settings or None,
            shortcut_aspect=shortcut_aspect,
            include_pending=include_pending,
            **_common_gen_kwargs(args),
            **_video_ledger_kwargs(args),
        )

    if name == "libtv_list_nodes":
        project_id = _require_str(args, "project_id")
        group = _optional_str(args, "group")
        nodes = client.list_nodes(project_id, group=group)
        return {"project_id": project_id, "nodes": nodes, "count": len(nodes)}

    if name == "libtv_node_status":
        return client.get_node(_require_str(args, "project_id"), _require_str(args, "node_id"))

    if name == "libtv_download":
        min_b = _optional_int(args, "min_bytes", 1024)
        return client.download_node(
            _require_str(args, "project_id"),
            _require_str(args, "node_id"),
            _require_str(args, "out_file"),
            without_ai_watermark=_optional_bool(args, "without_ai_watermark", True),
            min_bytes=1024 if min_b is None else min_b,
            timeout=_optional_float(args, "timeout"),
        )

    if name == "libtv_delete_node":
        return client.delete_node(_require_str(args, "project_id"), _require_str(args, "node_id"))

    raise ValueError(f"Unknown tool: {name}")


def handle_json_rpc(client: LibTVClient, message: Any) -> dict[str, Any] | None:
    """Handle one parsed JSON-RPC 2.0 request or notification."""
    if isinstance(message, list):
        return _rpc_error(None, -32600, "Invalid Request: batch requests are not supported")
    if not isinstance(message, Mapping):
        return _rpc_error(None, -32600, "Invalid Request: expected JSON object")

    if "id" not in message:
        # JSON-RPC / MCP notifications (e.g., notifications/initialized) receive no reply.
        return None

    req_id = message["id"]
    if message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return _rpc_error(req_id, -32600, "Invalid Request")

    method = message["method"]
    params = message.get("params")

    try:
        if method == "initialize":
            if params is not None and not isinstance(params, Mapping):
                return _rpc_error(req_id, -32602, "Invalid params: expected object")
            req_proto = (params or {}).get("protocolVersion") if isinstance(params, Mapping) else None
            proto = (
                req_proto.strip()
                if isinstance(req_proto, str) and req_proto.strip()
                else DEFAULT_PROTOCOL_VERSION
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": __version__},
                    "instructions": (
                        "LibTV CLI MCP 服务（12 个 gflow 风格工具）。支持 0 积分只读查询、"
                        "dry_run 本地 Schema 预检、stage_only 画布暂存（0 积分），以及单飞防并发的"
                        "视频/图像生成与剧集分镜 Mixed 槽位执行。"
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
            except (LibTVError, ValueError, FileNotFoundError) as exc:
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
    """Read exact byte count from a binary stream until EOF."""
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
    """Read one NDJSON line or Content-Length framed payload from binary stdin."""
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
            cl_raw = headers.get("content-length", "")
            try:
                length = int(cl_raw)
            except ValueError:
                return "{invalid-content-length", "content-length"
            body = _read_exact(in_stream, max(0, length))
            if len(body) < length:
                return None, "content-length"
            return body.decode("utf-8", errors="replace"), "content-length"

        return stripped.decode("utf-8", errors="replace"), "ndjson"


def _write_stdio_message(out_stream: Any, payload: Mapping[str, Any], frame_mode: str) -> None:
    """Serialize JSON-RPC response in UTF-8 using the matching stdio framing."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if frame_mode == "content-length":
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        out_stream.write(header + raw)
    else:
        out_stream.write(raw + b"\n")
    out_stream.flush()


def serve_stdio(client: LibTVClient | None = None) -> int:
    """Run blocking stdio JSON-RPC 2.0 event loop until stdin EOF."""
    active_client = client if client is not None else _build_client()
    in_stream = sys.stdin.buffer
    out_stream = sys.stdout.buffer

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


def main() -> int:
    """CLI entrypoint for LibTV MCP server."""
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
