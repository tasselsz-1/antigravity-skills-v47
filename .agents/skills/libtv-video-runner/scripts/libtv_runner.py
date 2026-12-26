"""Pure Python 3.11 stdlib CLI runner for LibTV video/image generation and episode batching.

Reuses ``tools.libtv_mcp`` (LibTVClient, episode_parser, errors) with zero third-party
dependencies, JSONL crash-resilient resume, and hard circuit breakers for credit
exhaustion (exit=2) and single-flight lock contention (exit=3).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

_WORKSPACE_ROOT = Path(__file__).resolve().parents[4]
_ENV_WS_ROOT = os.environ.get("AGY_WORKSPACE_ROOT", "").strip()
for _cand_root in (
    Path(_ENV_WS_ROOT).expanduser().resolve() if _ENV_WS_ROOT else None,
    _WORKSPACE_ROOT,
):
    if _cand_root is not None and (_cand_root / "tools" / "libtv_mcp").is_dir():
        if str(_cand_root) not in sys.path:
            sys.path.insert(0, str(_cand_root))
        _WORKSPACE_ROOT = _cand_root
        break
else:
    if str(_WORKSPACE_ROOT) not in sys.path:
        sys.path.insert(0, str(_WORKSPACE_ROOT))

from tools.libtv_mcp import (  # noqa: E402
    EpisodeParseError,
    InsufficientCreditsError,
    LibTVClient,
    LibTVError,
    SchemaValidationError,
    SingleFlightLockError,
    SubmissionLedger,
    VALID_V47_CHANNELS,
    get_segment_plan,
    get_v47_segment_plan,
    merge_image_request_settings,
    merge_video_request_settings,
    parse_episode,
    parse_v47_delivery_manifest,
    resolve_default_ledger_path,
    resolve_v47_paths,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_INSUFFICIENT_CREDITS = 2
EXIT_LOCK_BUSY = 3

DEFAULT_OFFLINE_SCHEMA_DIR = _WORKSPACE_ROOT / "tools" / "libtv_mcp" / "schemas"
LEGACY_OFFLINE_SCHEMA_DIR = _WORKSPACE_ROOT / ".agent-tasks" / "libtv-cli-mcp" / "schemas"
_GLOBAL_CONFIG_ROOT = Path(
    os.environ.get("AGY_GLOBAL_CONFIG_ROOT") or (Path.home() / ".gemini" / "config")
).expanduser().resolve()
WORKSPACE_MCP_CONFIG_PATH = _WORKSPACE_ROOT / ".agents" / "mcp_config.json"
DEFAULT_MCP_CONFIG_PATH = _GLOBAL_CONFIG_ROOT / "mcp_config.json"

_RATIO_KEYS = frozenset({"ratio", "aspect_ratio", "ratio_auto", "ratio_t2v", "aspect"})
_DURATION_KEYS = frozenset({"duration", "duration_auto"})
_SOUND_KEYS = frozenset({"enablesound", "audio", "enable_sound"})
_COUNT_KEYS = frozenset({"count", "n"})
_FORMAT_KEYS = frozenset({"output_format", "format"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _build_client() -> LibTVClient:
    env_offline = os.environ.get("LIBTV_OFFLINE_SCHEMA_DIR", "").strip()
    offline_dir: Path | None = None
    if env_offline:
        offline_dir = Path(env_offline).expanduser()
    elif DEFAULT_OFFLINE_SCHEMA_DIR.is_dir():
        offline_dir = DEFAULT_OFFLINE_SCHEMA_DIR
    elif LEGACY_OFFLINE_SCHEMA_DIR.is_dir():
        offline_dir = LEGACY_OFFLINE_SCHEMA_DIR
    return LibTVClient(offline_schema_dir=offline_dir)


def _classify_exit_code(exc: BaseException) -> int:
    if isinstance(exc, InsufficientCreditsError):
        return EXIT_INSUFFICIENT_CREDITS
    if isinstance(exc, SingleFlightLockError):
        return EXIT_LOCK_BUSY
    if isinstance(exc, LibTVError):
        if exc.code == "INSUFFICIENT_CREDITS" or str(exc.cli_code or "") == "1200000136":
            return EXIT_INSUFFICIENT_CREDITS
        if exc.code in {"SINGLE_FLIGHT_BUSY", "SINGLE_FLIGHT_LOCK"}:
            return EXIT_LOCK_BUSY
    return EXIT_ERROR


def _parse_bool_flag(raw: str | bool | None) -> bool | None:
    if raw is None or isinstance(raw, bool):
        return raw
    low = str(raw).strip().lower()
    if low in {"on", "true", "1", "yes"}:
        return True
    if low in {"off", "false", "0", "no"}:
        return False
    raise ValueError(f"Invalid boolean flag value {raw!r}; expected on/off/true/false")


def _parse_setting_value(raw: str) -> Any:
    text = raw.strip()
    low = text.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if re.fullmatch(r"-?\d+", text):
        try:
            return int(text)
        except ValueError:
            pass
    if re.fullmatch(r"-?\d+\.\d+", text):
        try:
            return float(text)
        except ValueError:
            pass
    if (text.startswith("{") and text.endswith("}")) or (text.startswith("[") and text.endswith("]")):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    return raw


def _parse_set_pairs(pairs: Sequence[str] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in pairs or ():
        if "=" not in item:
            raise ValueError(f"Invalid --set argument {item!r}; expected key=val")
        key, val = item.split("=", 1)
        clean_key = key.strip()
        if not clean_key:
            raise ValueError(f"Empty key in --set argument {item!r}")
        out[clean_key] = _parse_setting_value(val)
    return out


def _merge_if_absent(settings: dict[str, Any], key: str, value: Any, aliases: frozenset[str]) -> None:
    if value is None:
        return
    existing_lower = {str(k).lower() for k in settings}
    if existing_lower & aliases:
        return
    settings[key] = value


def _merge_video_settings(args: argparse.Namespace) -> tuple[dict[str, Any], str | None]:
    explicit_settings = _parse_set_pairs(getattr(args, "set_kv", None))
    sound_val = _parse_bool_flag(getattr(args, "enable_sound", None))
    merged, _explicit_ratio, shortcut_aspect = merge_video_request_settings(
        explicit_settings,
        aspect=getattr(args, "aspect", None),
        duration=getattr(args, "duration", None),
        resolution=getattr(args, "resolution", None),
        enable_sound=sound_val,
    )
    return merged, shortcut_aspect


def _merge_image_settings(args: argparse.Namespace) -> tuple[dict[str, Any], str | None]:
    explicit_settings = _parse_set_pairs(getattr(args, "set_kv", None))
    merged, _explicit_ratio, shortcut_aspect = merge_image_request_settings(
        explicit_settings,
        aspect=getattr(args, "aspect", None),
        resolution=getattr(args, "resolution", None),
        count=getattr(args, "count", None),
        output_format=getattr(args, "output_format", None),
        quality=getattr(args, "quality", None),
        background=getattr(args, "background", None),
    )
    return merged, shortcut_aspect


def _normalize_seg_token(token: str) -> int:
    m = re.fullmatch(r"(?:segment_|s)?0*(\d+)", token.strip(), re.IGNORECASE)
    if not m:
        raise ValueError(f"Invalid segment identifier: {token!r}")
    num = int(m.group(1))
    if num <= 0:
        raise ValueError(f"Segment number must be >= 1: {token!r}")
    return num


def _parse_segment_spec(spec: str | None) -> list[str] | None:
    if spec is None or not spec.strip():
        return None
    out: list[str] = []
    seen: set[str] = set()
    for raw_part in spec.split(","):
        part = raw_part.strip()
        if not part:
            continue
        range_m = re.fullmatch(
            r"((?:segment_|s)?0*\d+)\s*[-–~]\s*((?:segment_|s)?0*\d+)",
            part,
            re.IGNORECASE,
        )
        if range_m:
            start_n = _normalize_seg_token(range_m.group(1))
            end_n = _normalize_seg_token(range_m.group(2))
            if end_n < start_n:
                raise ValueError(f"Invalid descending segment range: {part!r}")
            nums = range(start_n, end_n + 1)
        else:
            nums = (_normalize_seg_token(part),)
        for n in nums:
            sid = f"segment_{n:02d}"
            if sid not in seen:
                seen.add(sid)
                out.append(sid)
    return out


def _infer_episode_tag(episode_dir: Path, explicit_tag: str | None = None) -> str:
    if explicit_tag and explicit_tag.strip():
        return explicit_tag.strip()
    for candidate in (episode_dir.name, episode_dir.parent.name):
        m = re.search(r"(?:ep|第)\s*0*(\d+)\s*集?", candidate, re.IGNORECASE)
        if m:
            return f"ep{int(m.group(1)):02d}"
    return "ep00"


def _resolve_layout_out_file(
    *,
    out_dir: Path,
    layout: str,
    segment_no: int,
    episode_tag: str,
) -> Path:
    if layout == "video-recreation":
        return out_dir / "原始生成视频" / f"segment_{segment_no:02d}.mp4"
    if layout == "anime":
        return out_dir / episode_tag / "clips" / f"S{segment_no:02d}.mp4"
    if layout == "flat":
        return out_dir / f"segment_{segment_no:02d}.mp4"
    raise ValueError(f"Unsupported layout: {layout!r}")


def _read_ledger_entries(ledger_path: Path) -> list[dict[str, Any]]:
    if not ledger_path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    with ledger_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            text = line.strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                entries.append(obj)
    return entries


def _append_ledger_entry(ledger_path: Path, entry: Mapping[str, Any]) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(entry), ensure_ascii=False, separators=(",", ":")) + "\n"
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def _is_completed_file_ok(out_file: str | Path | None, min_bytes: int = 1024) -> tuple[bool, int]:
    if not out_file:
        return False, 0
    path = Path(str(out_file))
    if not path.is_file():
        return False, 0
    size = path.stat().st_size
    return size > min_bytes, size


def _summarize_ledger(ledger_path: Path, min_bytes: int = 1024) -> dict[str, Any]:
    return SubmissionLedger(ledger_path).summarize(min_bytes=min_bytes)


def _check_mcp_registration(config_path: Path | None = None) -> tuple[bool, dict[str, Any]]:
    candidates = [config_path] if config_path is not None else [WORKSPACE_MCP_CONFIG_PATH, DEFAULT_MCP_CONFIG_PATH]
    for cand in candidates:
        if cand is None or not cand.is_file():
            continue
        try:
            data = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        entry = servers.get("libtv") if isinstance(servers, dict) else None
        if isinstance(entry, dict):
            return True, dict(entry)
    return False, {}


def cmd_doctor(client: LibTVClient, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    libtv_bin = client.transport.libtv_bin
    ver_res = client.transport.run_raw(["--version"], check=False)
    libtv_version = (ver_res.stdout or ver_res.stderr or "").strip().splitlines()[0] if (ver_res.stdout or ver_res.stderr) else ""
    info = client.account_info(refresh=bool(getattr(args, "refresh", False)))
    is_vip = client.is_vip(refresh=False)
    video_models = client.list_models(modality="video", refresh=bool(getattr(args, "refresh", False)))
    image_models = client.list_models(modality="image", refresh=bool(getattr(args, "refresh", False)))
    mcp_registered, mcp_entry = _check_mcp_registration()
    effective_mcp_path = WORKSPACE_MCP_CONFIG_PATH if _check_mcp_registration(WORKSPACE_MCP_CONFIG_PATH)[0] else DEFAULT_MCP_CONFIG_PATH
    lock_obj = client.transport.lock
    holder = lock_obj._read_holder_meta() if hasattr(lock_obj, "_read_holder_meta") else None
    payload = {
        "ok": True,
        "libtv_bin": libtv_bin,
        "libtv_version": libtv_version,
        "account_info": info,
        "is_vip": is_vip,
        "video_models": len(video_models),
        "image_models": len(image_models),
        "mcp_config_path": str(effective_mcp_path),
        "mcp_registered": mcp_registered,
        "mcp_entry": mcp_entry,
        "lock_path": str(lock_obj.lock_path),
        "lock_exists": lock_obj.lock_path.exists(),
        "lock_holder": holder,
    }
    return payload, EXIT_OK


def cmd_models(client: LibTVClient, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    mod_filter = None if args.modality == "all" else args.modality
    items = client.list_models(modality=mod_filter, refresh=bool(args.refresh))
    models_out = [
        {
            "display_name": m.get("display_name"),
            "model_key": m.get("model_key"),
            "modality": m.get("modality"),
            "alias_name": m.get("alias_name"),
            "vip_required": bool(m.get("vip_required")),
            "estimated_time": m.get("estimated_time"),
        }
        for m in items
    ]
    return {
        "ok": True,
        "modality": args.modality,
        "count": len(models_out),
        "models": models_out,
    }, EXIT_OK


def cmd_schema(client: LibTVClient, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    res = client.get_model_schema(
        args.model,
        modality=args.modality,
        refresh=bool(args.refresh),
        summarize=not bool(args.full),
    )
    payload: dict[str, Any] = {"ok": True, **res}
    summary = res.get("summary")
    if isinstance(summary, Mapping):
        for key in (
            "modes",
            "excluded_modes",
            "vip_required",
            "settings_by_mode",
            "media_constraints",
            "prompt_max_length",
        ):
            if key in summary:
                payload[key] = summary[key]
    return payload, EXIT_OK


def _resolve_runner_source(args: argparse.Namespace) -> dict[str, Any]:
    """Resolve mutually exclusive episode_dir vs V4.7 P3 delivery manifest source."""
    ep_dir_raw = getattr(args, "episode_dir", None)
    manifest_raw = getattr(args, "delivery_manifest", None)
    proj_raw = getattr(args, "project_root", None)
    ep_raw = getattr(args, "episode", None)
    channel = str(getattr(args, "channel", None) or "seedance").strip().lower()
    if channel not in VALID_V47_CHANNELS:
        raise ValueError(f"Unsupported --channel {channel!r}; expected one of {VALID_V47_CHANNELS}")

    has_ep_dir = bool(ep_dir_raw and str(ep_dir_raw).strip())
    has_v47 = bool(
        (manifest_raw and str(manifest_raw).strip())
        or (proj_raw and str(proj_raw).strip())
        or (ep_raw and str(ep_raw).strip())
    )
    if has_ep_dir and has_v47:
        raise ValueError(
            "Cannot combine --episode-dir with V4.7 flags (--delivery-manifest / --project-root / --episode)"
        )
    if not has_ep_dir and not has_v47:
        raise ValueError(
            "Specify either --episode-dir (or positional episode_dir) OR V4.7 (--project-root + --episode / --delivery-manifest)"
        )

    if has_v47:
        manifest_path, work_dir = resolve_v47_paths(
            delivery_manifest=manifest_raw,
            project_root=proj_raw,
            episode=ep_raw,
        )
        return {
            "source": "v47_delivery_manifest",
            "episode_dir": work_dir,
            "delivery_manifest": manifest_path,
            "channel": channel,
        }

    return {
        "source": "episode_dir",
        "episode_dir": Path(str(ep_dir_raw)),
        "delivery_manifest": None,
        "channel": None,
    }


def cmd_inspect_episode(_client: LibTVClient, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    src = _resolve_runner_source(args)
    ep_dir: Path = src["episode_dir"]
    manifest_path: Path | None = src["delivery_manifest"]
    channel: str | None = src["channel"]

    if args.segment:
        if manifest_path is not None:
            plan = get_v47_segment_plan(
                manifest_path,
                args.segment,
                channel=channel or "seedance",
                include_pending=bool(args.include_pending),
            )
        else:
            plan = get_segment_plan(ep_dir, args.segment, include_pending=bool(args.include_pending))
        payload: dict[str, Any] = {
            "ok": True,
            "source": src["source"],
            "episode_dir": str(ep_dir),
            "segment_id": plan.segment_id,
            "segment_no": plan.segment_no,
            "title": plan.title,
            "status": "pending" if plan.is_pending else "ready",
            "pending_reason": plan.pending_reason,
            "duration": plan.duration,
            "image_count": len(plan.image_paths),
            "audio_count": len(plan.audio_paths),
            "video_count": len(plan.video_paths),
            "slot_count": len(plan.mixed_slots),
            "mixed_slots": [s.to_dict() for s in plan.mixed_slots],
            "rendered_prompt": plan.rendered_prompt,
            "missing_assets": list(plan.missing_assets),
            "warnings": list(plan.warnings),
        }
        if manifest_path is not None:
            payload["delivery_manifest"] = str(manifest_path)
            payload["channel"] = channel
        return payload, EXIT_OK

    if manifest_path is not None:
        bundle = parse_v47_delivery_manifest(
            manifest_path,
            channel=channel or "seedance",
            include_pending=bool(args.include_pending),
        )
    else:
        bundle = parse_episode(ep_dir, include_pending=bool(args.include_pending))
    selected = bundle.get_runnable_segments(include_pending=bool(args.include_pending))
    rows = [
        {
            "segment_id": seg.segment_id,
            "segment_no": seg.segment_no,
            "title": seg.title,
            "status": "pending" if seg.is_pending else "ready",
            "pending_reason": seg.pending_reason,
            "duration": seg.duration,
            "slot_count": len(seg.mixed_slots),
            "image_count": len(seg.image_paths),
            "audio_count": len(seg.audio_paths),
            "video_count": len(seg.video_paths),
            "missing_assets": list(seg.missing_assets),
            "warnings": list(seg.warnings),
        }
        for seg in selected
    ]
    out_payload: dict[str, Any] = {
        "ok": True,
        "source": src["source"],
        "episode_dir": bundle.episode_dir,
        "episode_name": bundle.episode_name,
        "prompt_file": bundle.prompt_file,
        "total_count": len(bundle.segments),
        "ready_count": len(bundle.ready_segments),
        "pending_count": len(bundle.pending_segments),
        "shown_count": len(rows),
        "ready_segments": list(bundle.ready_segments),
        "pending_segments": list(bundle.pending_segments),
        "warnings": list(bundle.warnings),
        "segments": rows,
    }
    if manifest_path is not None:
        out_payload["delivery_manifest"] = str(manifest_path)
        out_payload["channel"] = channel
    return out_payload, EXIT_OK


def cmd_status(_client: LibTVClient, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    explicit_ledger = getattr(args, "ledger", None)
    out_dir = getattr(args, "out_dir", None) or getattr(args, "episode_dir", None)
    if not explicit_ledger and not out_dir:
        raise ValueError("Provide --ledger or --out-dir/--episode-dir for status")
    ledger_path = resolve_default_ledger_path(explicit_ledger=explicit_ledger, out_dir=out_dir)
    return _summarize_ledger(ledger_path), EXIT_OK


def cmd_download(client: LibTVClient, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    res = client.download_node(
        args.project_id,
        args.node_id,
        args.out_file,
        without_ai_watermark=not bool(args.keep_ai_watermark),
        min_bytes=int(args.min_bytes),
        timeout=args.timeout,
    )
    return {"ok": True, **res}, EXIT_OK


def _build_ledger_record(
    *,
    segment_id: str,
    exec_mode: str,
    status: str,
    model: str,
    mode_type: str | None,
    project_id: str | None,
    node_id: str | None,
    out_file: Path,
    size_bytes: int = 0,
    error_code: str | None = None,
    cli_code: int | str | None = None,
    retryable: bool = False,
    warnings: Sequence[str] = (),
    message: str | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "ts": _utc_now_iso(),
        "segment_id": segment_id,
        "exec_mode": exec_mode,
        "status": status,
        "model": model,
        "mode_type": mode_type,
        "project_id": project_id,
        "node_id": node_id,
        "out_file": str(out_file),
        "size_bytes": int(size_bytes),
        "error_code": error_code,
        "cli_code": cli_code,
        "retryable": bool(retryable),
        "warnings": list(warnings),
    }
    if message:
        rec["message"] = message
    return rec


def cmd_batch(client: LibTVClient, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.dry_run and args.stage_only:
        raise ValueError("Cannot specify both --dry-run and --stage-only")
    if args.max_count is not None and args.max_count <= 0:
        raise ValueError("--max-count must be >= 1")
    if not args.dry_run and not (args.project_id or args.project_name):
        raise ValueError("Either --project-id or --project-name is required unless --dry-run is set")

    src = _resolve_runner_source(args)
    ep_dir: Path = src["episode_dir"]
    manifest_path: Path | None = src["delivery_manifest"]
    channel: str | None = src["channel"]
    out_dir = Path(args.out_dir) if args.out_dir else ep_dir
    ledger_path = resolve_default_ledger_path(explicit_ledger=args.ledger, out_dir=out_dir)
    episode_tag = _infer_episode_tag(ep_dir, getattr(args, "episode_tag", None))
    exec_mode = "dry_run" if args.dry_run else ("stage_only" if args.stage_only else "live")
    settings, shortcut_aspect = _merge_video_settings(args)
    project_pref = getattr(args, "project_aspect", None)
    resume_legacy = bool(getattr(args, "resume_legacy", False))

    if manifest_path is not None:
        bundle = parse_v47_delivery_manifest(
            manifest_path,
            channel=channel or "seedance",
            include_pending=bool(args.include_pending),
        )
    else:
        bundle = parse_episode(ep_dir, include_pending=bool(args.include_pending))
    if args.segments:
        wanted = _parse_segment_spec(args.segments) or []
        plans = [bundle.get_segment(sid, include_pending=bool(args.include_pending)) for sid in wanted]
    else:
        plans = bundle.get_runnable_segments(include_pending=bool(args.include_pending))

    results: list[dict[str, Any]] = []
    skipped_count = 0
    failed_count = 0
    processed_count = 0
    final_exit = EXIT_OK
    resolved_project_id: str | None = args.project_id

    for idx, plan in enumerate(plans):
        if args.max_count is not None and processed_count >= args.max_count:
            break
        target_out = _resolve_layout_out_file(
            out_dir=out_dir,
            layout=args.layout,
            segment_no=plan.segment_no,
            episode_tag=episode_tag,
        )
        ledger_obj = SubmissionLedger(ledger_path)
        prior_entries_before = len(ledger_obj.read_all())
        prior_distinct_fps = {
            fp
            for (sid, fp) in ledger_obj.latest_by_composite().keys()
            if sid == plan.segment_id
        }
        node_x = int(args.base_x)
        node_y = int(args.base_y) + (idx * int(args.step_y)) + (len(prior_distinct_fps) * 260)
        try:
            res = client.generate_episode_segment(
                None if manifest_path is not None else ep_dir,
                plan.segment_id,
                delivery_manifest=manifest_path,
                channel=channel or "seedance",
                model=args.model,
                mode_type=args.mode,
                settings=settings or None,
                shortcut_aspect=shortcut_aspect,
                project_preference=project_pref,
                project_id=resolved_project_id,
                project_name=None if resolved_project_id else args.project_name,
                include_pending=bool(args.include_pending),
                x=node_x,
                y=node_y,
                out_file=target_out,
                without_ai_watermark=not bool(args.keep_ai_watermark),
                dry_run=bool(args.dry_run),
                stage_only=bool(args.stage_only),
                timeout=args.timeout,
                ledger_path=ledger_path,
                force=bool(args.force),
                resume_legacy=resume_legacy,
            )
            if res.get("status") == "skipped":
                skipped_count += 1
                results.append({
                    "segment_id": plan.segment_id,
                    "status": "skipped",
                    "reason": res.get("reason") or "already_completed",
                    "out_file": res.get("out_file") or str(target_out),
                    "size_bytes": int(res.get("size_bytes") or 0),
                    "node_id": res.get("node_id"),
                    "request_fingerprint": res.get("request_fingerprint"),
                    "effective_aspect": res.get("effective_aspect"),
                })
                continue

            processed_count += 1
            if not args.dry_run and res.get("project_id"):
                resolved_project_id = str(res["project_id"])
            actual_out = Path(str(res.get("out_file") or target_out))
            dl_info = res.get("download") if isinstance(res.get("download"), Mapping) else {}
            size_bytes = int(dl_info.get("size_bytes") or 0)
            if exec_mode == "live" and size_bytes <= 0 and actual_out.is_file():
                size_bytes = actual_out.stat().st_size
            rec = _build_ledger_record(
                segment_id=plan.segment_id,
                exec_mode=exec_mode,
                status=str(res.get("status") or exec_mode),
                model=str(res.get("model") or args.model),
                mode_type=res.get("mode_type") or args.mode,
                project_id=res.get("project_id") or resolved_project_id,
                node_id=res.get("node_id"),
                out_file=actual_out,
                size_bytes=size_bytes,
                warnings=res.get("warnings") or (),
            )
            rec["request_fingerprint"] = res.get("request_fingerprint")
            rec["effective_aspect"] = res.get("effective_aspect")
            rec["task_id"] = res.get("task_id")
            if exec_mode == "dry_run" and args.write_dry_run_ledger:
                _append_ledger_entry(ledger_path, rec)
            item_out = {**rec, "x": node_x, "y": node_y}
            if "argv_preview" in res:
                item_out["argv_preview"] = res["argv_preview"]
            results.append(item_out)
        except Exception as exc:
            processed_count += 1
            failed_count += 1
            err_code = exc.code if isinstance(exc, LibTVError) else type(exc).__name__
            cli_code = exc.cli_code if isinstance(exc, LibTVError) else None
            retryable = exc.retryable if isinstance(exc, LibTVError) else False

            # Inspect real ledger entries written during this attempt so we NEVER overwrite
            # submitted/submitted_unknown with a dirty fingerprintless 'failed' record or drop node_id (P0-04).
            entries_after = ledger_obj.read_all()
            new_entries_for_seg = [
                it for it in entries_after[prior_entries_before:]
                if str(it.get("segment_id") or "") == plan.segment_id
            ]
            latest_written = new_entries_for_seg[-1] if new_entries_for_seg else None

            if latest_written is not None:
                rec = dict(latest_written)
                rec.setdefault("error_code", err_code)
                rec.setdefault("cli_code", cli_code)
                rec.setdefault("retryable", retryable)
                rec.setdefault("message", str(exc))
            else:
                rec = _build_ledger_record(
                    segment_id=plan.segment_id,
                    exec_mode=exec_mode,
                    status="failed",
                    model=args.model,
                    mode_type=args.mode,
                    project_id=(
                        (exc.details.get("project_id") if isinstance(exc, LibTVError) else None)
                        or resolved_project_id
                        or args.project_id
                    ),
                    node_id=(exc.details.get("node_id") if isinstance(exc, LibTVError) else None),
                    out_file=target_out,
                    error_code=err_code,
                    cli_code=cli_code,
                    retryable=retryable,
                    message=str(exc),
                )
                if isinstance(exc, LibTVError) and exc.details.get("request_fingerprint"):
                    rec["request_fingerprint"] = exc.details.get("request_fingerprint")
                # Only record pre-pipeline validation/parse failures that happened strictly BEFORE node creation
                if exec_mode == "dry_run" and args.write_dry_run_ledger:
                    _append_ledger_entry(ledger_path, rec)
                elif exec_mode != "dry_run" and isinstance(exc, (SchemaValidationError, EpisodeParseError)):
                    _append_ledger_entry(ledger_path, rec)
            results.append(rec)
            exc_exit = _classify_exit_code(exc)
            final_exit = exc_exit
            if exc_exit in (EXIT_INSUFFICIENT_CREDITS, EXIT_LOCK_BUSY) or not args.continue_on_error:
                break

    batch_out: dict[str, Any] = {
        "ok": final_exit == EXIT_OK and failed_count == 0,
        "source": src["source"],
        "exec_mode": exec_mode,
        "episode_dir": str(ep_dir),
        "out_dir": str(out_dir),
        "layout": args.layout,
        "episode_tag": episode_tag,
        "ledger": str(ledger_path),
        "processed": processed_count,
        "skipped": skipped_count,
        "failed": failed_count,
        "exit_code": final_exit,
        "results": results,
    }
    if manifest_path is not None:
        batch_out["delivery_manifest"] = str(manifest_path)
        batch_out["channel"] = channel
    return batch_out, final_exit


def cmd_generate_video(client: LibTVClient, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.dry_run and args.stage_only:
        raise ValueError("Cannot specify both --dry-run and --stage-only")
    if not args.dry_run and not (args.project_id or args.project_name):
        raise ValueError("Either --project-id or --project-name is required unless --dry-run is set")
    if args.end_frame and not args.initial_frame:
        raise ValueError("--end-frame requires --initial-frame")

    frame_imgs = [p for p in (args.initial_frame, args.end_frame) if p]
    images = frame_imgs + list(args.image or [])
    audios = list(args.audio or [])
    videos = list(args.video or [])
    mode = args.mode
    if args.initial_frame and args.end_frame and not mode and not audios and not videos:
        mode = "frames2video"

    settings, shortcut_aspect = _merge_video_settings(args)
    res = client.generate_video(
        args.prompt,
        model=args.model,
        mode_type=mode,
        settings=settings or None,
        shortcut_aspect=shortcut_aspect,
        project_preference=getattr(args, "project_aspect", None),
        images=images or None,
        audios=audios or None,
        videos=videos or None,
        project_id=args.project_id,
        project_name=args.project_name,
        node_name=args.node_name,
        x=args.x,
        y=args.y,
        out_file=args.out_file,
        without_ai_watermark=not bool(args.keep_ai_watermark),
        dry_run=bool(args.dry_run),
        stage_only=bool(args.stage_only),
        timeout=args.timeout,
        segment_id=getattr(args, "segment_id", None),
        ledger_path=getattr(args, "ledger", None),
        force=bool(getattr(args, "force", False)),
        resume_legacy=bool(getattr(args, "resume_legacy", False)),
    )
    return {"ok": True, **res}, EXIT_OK


def cmd_generate_image(client: LibTVClient, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.dry_run and args.stage_only:
        raise ValueError("Cannot specify both --dry-run and --stage-only")
    if not args.dry_run and not (args.project_id or args.project_name):
        raise ValueError("Either --project-id or --project-name is required unless --dry-run is set")

    settings, shortcut_aspect = _merge_image_settings(args)
    res = client.generate_image(
        args.prompt,
        model=args.model,
        mode_type=args.mode,
        settings=settings or None,
        shortcut_aspect=shortcut_aspect,
        project_preference=getattr(args, "project_aspect", None),
        images=list(args.image or []) or None,
        project_id=args.project_id,
        project_name=args.project_name,
        node_name=args.node_name,
        x=args.x,
        y=args.y,
        out_file=args.out_file,
        without_ai_watermark=not bool(args.keep_ai_watermark),
        dry_run=bool(args.dry_run),
        stage_only=bool(args.stage_only),
        timeout=args.timeout,
        segment_id=getattr(args, "segment_id", None),
        ledger_path=getattr(args, "ledger", None),
        force=bool(getattr(args, "force", False)),
        resume_legacy=bool(getattr(args, "resume_legacy", False)),
    )
    return {"ok": True, **res}, EXIT_OK


def _add_common_exec_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--project-id", help="Target canvas project UUID")
    p.add_argument("--project-name", help="Target canvas project name (find or create)")
    p.add_argument("--dry-run", action="store_true", help="0 credits: validate and preview argv only")
    p.add_argument("--stage-only", action="store_true", help="0 credits: upload and create node without --run")
    p.add_argument("--without-ai-watermark", action="store_true", default=True, help="Request watermark-free download (default)")
    p.add_argument("--keep-ai-watermark", action="store_true", help="Keep AI watermark when downloading")
    p.add_argument("--timeout", type=float, help="Timeout in seconds")


def build_parser() -> argparse.ArgumentParser:
    common_json = argparse.ArgumentParser(add_help=False)
    common_json.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    parser = argparse.ArgumentParser(
        prog="libtv_runner.py",
        description="LibTV CLI batch & single-shot runner (pure Python 3.11 stdlib)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", parents=[common_json], help="0-credit environment & lock check")
    p_doc.add_argument("--refresh", action="store_true", help="Force refresh account and model caches")
    p_doc.set_defaults(handler=cmd_doctor)

    p_mod = sub.add_parser("models", parents=[common_json], help="List available LibTV models")
    p_mod.add_argument("--modality", choices=["video", "image", "all"], default="all")
    p_mod.add_argument("--refresh", action="store_true")
    p_mod.set_defaults(handler=cmd_models)

    p_sch = sub.add_parser("schema", parents=[common_json], help="Inspect dynamic model schema")
    p_sch.add_argument("model", help="Model display name, alias, or model_key")
    p_sch.add_argument("--modality", choices=["video", "image"])
    p_sch.add_argument("--full", action="store_true", help="Print full raw schema instead of summary")
    p_sch.add_argument("--refresh", action="store_true")
    p_sch.set_defaults(handler=cmd_schema)

    p_ins = sub.add_parser("inspect-episode", parents=[common_json], help="Inspect episode dir or V4.7 P3 manifest segments")
    p_ins.add_argument("episode_dir", nargs="?", help="Standard episode directory path (optional when using V4.7 flags)")
    p_ins.add_argument("--delivery-manifest", help="V4.7 P3 第三棒_视频推流投喂总表.json path or workspace dir")
    p_ins.add_argument("--project-root", help="V4.7 project root (use with --episode)")
    p_ins.add_argument("--episode", help="V4.7 episode name, e.g. 第01集 (use with --project-root)")
    p_ins.add_argument("--channel", choices=list(VALID_V47_CHANNELS), default="seedance", help="V4.7 channel filter (default: seedance)")
    p_ins.add_argument("--segment", help="Inspect one segment (e.g. segment_02)")
    p_ins.add_argument("--include-pending", action="store_true", help="Include segments marked 待核，暂缓提交 / pending")
    p_ins.set_defaults(handler=cmd_inspect_episode)

    p_bat = sub.add_parser("batch", parents=[common_json], help="Batch run episode dir or V4.7 P3 manifest with JSONL resume")
    p_bat.add_argument("--episode-dir", help="Standard episode directory path")
    p_bat.add_argument("--delivery-manifest", help="V4.7 P3 第三棒_视频推流投喂总表.json path or workspace dir")
    p_bat.add_argument("--project-root", help="V4.7 project root (use with --episode)")
    p_bat.add_argument("--episode", help="V4.7 episode name, e.g. 第01集 (use with --project-root)")
    p_bat.add_argument("--channel", choices=list(VALID_V47_CHANNELS), default="seedance", help="V4.7 channel filter (default: seedance)")
    p_bat.add_argument("--segments", help="Segment spec: e.g. segment_02, 1,2,3, 1-5, S02,S05")
    p_bat.add_argument("--include-pending", action="store_true")
    p_bat.add_argument("--max-count", type=int, help="Max segments to execute in this wave")
    p_bat.add_argument("--model", default="Wan 3.0 Prime")
    p_bat.add_argument("--mode", default="mixed2video")
    p_bat.add_argument("--aspect", help="Shortcut aspect ratio (e.g. 16:9)")
    p_bat.add_argument("--duration", type=int, help="Shortcut duration in seconds")
    p_bat.add_argument("--resolution", help="Shortcut resolution (e.g. 720P)")
    p_bat.add_argument("--enable-sound", help="Shortcut sound toggle (on/off/true/false)")
    p_bat.add_argument("--set", dest="set_kv", action="append", help="Explicit setting key=val (repeatable)")
    p_bat.add_argument("--layout", choices=["video-recreation", "anime", "flat"], default="video-recreation")
    p_bat.add_argument("--episode-tag", help="Explicit episode tag for anime layout (e.g. ep06)")
    p_bat.add_argument("--out-dir", help="Output base dir (defaults to --episode-dir or V4.7 <work_dir>)")
    p_bat.add_argument("--base-x", type=int, default=920)
    p_bat.add_argument("--base-y", type=int, default=0)
    p_bat.add_argument("--step-y", type=int, default=420)
    p_bat.add_argument("--ledger", help="JSONL ledger path (default <out_dir>/.libtv_submission_ledger.jsonl)")
    p_bat.add_argument("--write-dry-run-ledger", action="store_true", help="Record dry_run entries into ledger")
    p_bat.add_argument("--project-aspect", help="Optional explicit project preference aspect ratio fallback (e.g. 9:16)")
    p_bat.add_argument("--resume-legacy", action="store_true", help="Allow verified reuse of fingerprint-less legacy ledger outputs after checking actual video aspect")
    p_bat.add_argument("--force", action="store_true", help="Re-run even if ledger shows completed")
    p_bat.add_argument("--continue-on-error", action="store_true", help="Skip non-fatal per-segment errors")
    _add_common_exec_flags(p_bat)
    p_bat.set_defaults(handler=cmd_batch)


    p_sta = sub.add_parser("status", parents=[common_json], help="Summarize JSONL submission ledger")
    p_sta.add_argument("--ledger", help="Path to JSONL ledger file (optional when --out-dir/--episode-dir is given)")
    p_sta.add_argument("--out-dir", help="Output base directory using default .libtv_submission_ledger.jsonl")
    p_sta.add_argument("--episode-dir", help="Episode directory using default .libtv_submission_ledger.jsonl")
    p_sta.set_defaults(handler=cmd_status)

    p_gv = sub.add_parser("generate-video", parents=[common_json], help="Single-shot video generation")
    p_gv.add_argument("--prompt", required=True)
    p_gv.add_argument("--model", default="Wan 3.0 Prime")
    p_gv.add_argument("--mode")
    p_gv.add_argument("--aspect")
    p_gv.add_argument("--duration", type=int)
    p_gv.add_argument("--resolution")
    p_gv.add_argument("--enable-sound")
    p_gv.add_argument("--initial-frame")
    p_gv.add_argument("--end-frame")
    p_gv.add_argument("--image", action="append")
    p_gv.add_argument("--audio", action="append")
    p_gv.add_argument("--video", action="append")
    p_gv.add_argument("--set", dest="set_kv", action="append")
    p_gv.add_argument("--node-name")
    p_gv.add_argument("--x", type=int)
    p_gv.add_argument("--y", type=int)
    p_gv.add_argument("--out-file")
    p_gv.add_argument("--segment-id", help="Optional logical segment ID for composite-key ledger")
    p_gv.add_argument("--ledger", help="Optional JSONL ledger path for billing-safe pre-submit & resume")
    p_gv.add_argument("--project-aspect", help="Optional project preference aspect ratio fallback")
    p_gv.add_argument("--resume-legacy", action="store_true")
    p_gv.add_argument("--force", action="store_true")
    _add_common_exec_flags(p_gv)
    p_gv.set_defaults(handler=cmd_generate_video)

    p_gi = sub.add_parser("generate-image", parents=[common_json], help="Single-shot image generation")
    p_gi.add_argument("--prompt", required=True)
    p_gi.add_argument("--model", default="Lib Image 2.6 Pro")
    p_gi.add_argument("--mode")
    p_gi.add_argument("--aspect")
    p_gi.add_argument("--resolution")
    p_gi.add_argument("--count", type=int)
    p_gi.add_argument("--output-format")
    p_gi.add_argument("--quality")
    p_gi.add_argument("--background")
    p_gi.add_argument("--image", action="append")
    p_gi.add_argument("--set", dest="set_kv", action="append")
    p_gi.add_argument("--node-name")
    p_gi.add_argument("--x", type=int)
    p_gi.add_argument("--y", type=int)
    p_gi.add_argument("--out-file")
    p_gi.add_argument("--segment-id", help="Optional logical segment ID for composite-key ledger")
    p_gi.add_argument("--ledger", help="Optional JSONL ledger path for billing-safe pre-submit & resume")
    p_gi.add_argument("--project-aspect", help="Optional project preference aspect ratio fallback")
    p_gi.add_argument("--resume-legacy", action="store_true")
    p_gi.add_argument("--force", action="store_true")
    _add_common_exec_flags(p_gi)
    p_gi.set_defaults(handler=cmd_generate_image)

    p_dl = sub.add_parser("download", parents=[common_json], help="Download completed node media")
    p_dl.add_argument("--project-id", required=True)
    p_dl.add_argument("--node-id", required=True)
    p_dl.add_argument("--out-file", required=True)
    p_dl.add_argument("--keep-ai-watermark", action="store_true")
    p_dl.add_argument("--min-bytes", type=int, default=1024)
    p_dl.add_argument("--timeout", type=float)
    p_dl.set_defaults(handler=cmd_download)

    return parser


def _print_output(payload: Mapping[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if "models" in payload and isinstance(payload["models"], list):
        print(f"Models ({payload.get('modality')}): {payload.get('count')}")
        for m in payload["models"]:
            vip_tag = " [VIP]" if m.get("vip_required") else ""
            print(f"  - {m.get('display_name')} ({m.get('model_key')}){vip_tag}")
        return
    if "segments" in payload and "ready_count" in payload:
        print(
            f"Episode {payload.get('episode_name')}: "
            f"ready={payload.get('ready_count')}, pending={payload.get('pending_count')}, "
            f"total={payload.get('total_count')}"
        )
        for seg in payload["segments"]:
            print(
                f"  {seg['segment_id']} [{seg['status']}] {seg['duration']}s "
                f"img={seg['image_count']} aud={seg['audio_count']} missing={len(seg['missing_assets'])}"
            )
        return
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv: Sequence[str] | None = None, client: LibTVClient | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    active_client = client if client is not None else _build_client()
    try:
        payload, code = args.handler(active_client, args)
        _print_output(payload, bool(getattr(args, "json", False)))
        return code
    except Exception as exc:
        code = _classify_exit_code(exc)
        err_payload = exc.to_dict() if isinstance(exc, LibTVError) else {
            "ok": False,
            "error_code": type(exc).__name__,
            "message": str(exc),
            "retryable": False,
        }
        err_payload["exit_code"] = code
        if getattr(args, "json", False):
            print(json.dumps(err_payload, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(err_payload, ensure_ascii=False, indent=2), file=sys.stderr)
        return code


if __name__ == "__main__":
    raise SystemExit(main())
