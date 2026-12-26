"""Shared LibTV request resolution, deterministic fingerprinting, and billing-safe ledger.

Unifies CLI (`libtv_runner.py`), MCP (`server.py`), and `LibTVClient` around:
1. Single aspect/settings priority chain via `tools.core.aspect_contract`;
2. Fail-Fast schema validation when a model does not support the requested ratio;
3. Composite-key `(segment_id, request_fingerprint)` JSONL ledger isolation;
4. Pre-submit write-ahead persistence (`status="pre_submit"` + `project_id`/`node_id`/`request_fingerprint`)
   before any paid `--run` invocation, followed by post-submit `task_id` persistence;
5. Remote reconciliation guard (`get_node`) refusing duplicate billing whenever remote state
   is in-flight, unknown, or unreachable;
6. Strict `--resume-legacy` verification checking actual video dimensions & request metadata.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Mapping, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.core.aspect_contract import (  # noqa: E402
    EffectiveRequest,
    ProjectPreference,
    match_video_aspect,
    normalize_aspect_ratio,
    resolve_libtv_aspect,
)
from .errors import LibTVError, SchemaValidationError  # noqa: E402
from .schema_engine import _probe_with_ffprobe  # noqa: E402

RATIO_KEYS: frozenset[str] = frozenset({"ratio", "aspect_ratio", "ratio_auto", "ratio_t2v", "aspect"})
DURATION_KEYS: frozenset[str] = frozenset({"duration", "duration_auto"})
SOUND_KEYS: frozenset[str] = frozenset({"enablesound", "audio", "enable_sound"})
COUNT_KEYS: frozenset[str] = frozenset({"count", "n"})
FORMAT_KEYS: frozenset[str] = frozenset({"output_format", "format"})

_RATIO_PROP_CANDIDATES: tuple[str, ...] = ("ratio", "aspect_ratio", "ratio_auto", "ratio_t2v")
_PENDING_STATUSES: frozenset[str] = frozenset({"pre_submit", "submitted", "submitted_unknown"})
_REMOTE_COMPLETED_STRINGS: frozenset[str] = frozenset({"completed", "succeeded", "success", "done", "finish", "finished"})
_REMOTE_IN_FLIGHT_STRINGS: frozenset[str] = frozenset({
    "pending", "queued", "running", "processing", "submitted", "generating", "in_progress", "init", "waiting"
})
_REMOTE_UNSUBMITTED_STRINGS: frozenset[str] = frozenset({
    "created", "draft", "not_started", "unsubmitted", "idle"
})
_REMOTE_SAFE_RESUBMIT_STRINGS: frozenset[str] = _REMOTE_UNSUBMITTED_STRINGS | frozenset({
    "failed", "error", "canceled", "cancelled", "rejected"
})

DEFAULT_LEDGER_FILENAME = ".libtv_submission_ledger.jsonl"
LEGACY_RUNNER_LEDGER_FILENAME = ".libtv_runner_ledger.jsonl"

VideoDimProber = Callable[[Path], tuple[int | None, int | None]]


def infer_ledger_root_from_out_file(out_file: str | Path) -> Path:
    """Map layout-nested clip paths back to their shared episode/output root directory."""
    p = Path(out_file)
    parent = p.parent
    if parent.name == "原始生成视频":
        return parent.parent
    if parent.name == "clips" and re.fullmatch(r"ep\d+", parent.parent.name, re.IGNORECASE):
        return parent.parent.parent
    return parent


def resolve_default_ledger_path(
    *,
    explicit_ledger: str | Path | None = None,
    out_dir: str | Path | None = None,
    out_file: str | Path | None = None,
    episode_dir: str | Path | None = None,
    fallback_dir: str | Path | None = None,
) -> Path:
    """Resolve canonical WAL ledger path shared across CLI (`libtv_runner.py`) and MCP (`LibTVClient`)."""
    if explicit_ledger is not None and str(explicit_ledger).strip() != "":
        return Path(explicit_ledger)
    if out_dir is not None and str(out_dir).strip() != "":
        base = Path(out_dir)
    elif out_file is not None and str(out_file).strip() != "":
        base = infer_ledger_root_from_out_file(out_file)
    elif episode_dir is not None and str(episode_dir).strip() != "":
        base = Path(episode_dir)
    elif fallback_dir is not None and str(fallback_dir).strip() != "":
        return Path(fallback_dir) / "default_submission_ledger.jsonl"
    else:
        base = Path(".")
    return base / DEFAULT_LEDGER_FILENAME


def resolve_ledger_lock_path(ledger_path: str | Path) -> Path:
    """Resolve canonical SingleFlightLock file path for a ledger (unifying legacy runner alias)."""
    p = Path(ledger_path).resolve()
    if p.name == LEGACY_RUNNER_LEDGER_FILENAME:
        p = p.with_name(DEFAULT_LEDGER_FILENAME)
    return p.with_name(f"{p.name}.submit.lock")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_video_dim_prober(path: Path) -> tuple[int | None, int | None]:
    w, h, _ = _probe_with_ffprobe(path)
    return w, h


def _parse_bool_or_toggle(raw: Any) -> bool | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    low = str(raw).strip().lower()
    if low in {"on", "true", "1", "yes"}:
        return True
    if low in {"off", "false", "0", "no"}:
        return False
    raise ValueError(f"Expected boolean or 'on'/'off', got {raw!r}")


def _extract_explicit_ratio_from_settings(settings: Mapping[str, Any]) -> tuple[str | None, list[str]]:
    """Extract normalized ratio from explicit settings, failing fast on contradictory ratio keys."""
    found: list[tuple[str, str]] = []
    for k, v in settings.items():
        if str(k).lower() in RATIO_KEYS and v not in (None, ""):
            norm = normalize_aspect_ratio(v, allow_auto=True)
            if norm is None:
                raise SchemaValidationError(
                    f"Invalid aspect ratio value {v!r} for setting {k!r}",
                    errors=[f"Invalid aspect ratio value {v!r} for setting {k!r}"],
                )
            found.append((str(k), norm))
    if not found:
        return None, []
    distinct = sorted({val for _, val in found})
    if len(distinct) > 1:
        detail = ", ".join(f"{k}={v}" for k, v in found)
        raise SchemaValidationError(
            f"Conflicting ratio keys inside settings: {detail}",
            errors=[f"Conflicting ratio keys inside settings: {detail}"],
            details={"conflicting_ratio_keys": found},
        )
    return found[0][1], [k for k, _ in found]


def merge_video_request_settings(
    explicit_settings: Mapping[str, Any] | None = None,
    *,
    aspect: str | None = None,
    duration: int | None = None,
    resolution: str | None = None,
    enable_sound: Any = None,
) -> tuple[dict[str, Any], str | None, str | None]:
    """Unified CLI/MCP shortcut merge preserving explicit settings > shortcuts priority.

    Returns ``(merged_settings_without_default_ratio, explicit_settings_ratio, shortcut_ratio)``.
    """
    merged: dict[str, Any] = dict(explicit_settings or {})
    explicit_ratio, _ = _extract_explicit_ratio_from_settings(merged)

    shortcut_ratio: str | None = None
    if aspect is not None and str(aspect).strip():
        shortcut_ratio = normalize_aspect_ratio(aspect, allow_auto=True)
        if shortcut_ratio is None:
            raise SchemaValidationError(
                f"Invalid shortcut aspect ratio: {aspect!r}",
                errors=[f"Invalid shortcut aspect ratio: {aspect!r}"],
            )

    existing_lower = {str(k).lower() for k in merged}
    if duration is not None and not (existing_lower & DURATION_KEYS):
        merged["duration"] = int(duration)
        existing_lower.add("duration")
    if resolution is not None and str(resolution).strip() and "resolution" not in existing_lower:
        merged["resolution"] = str(resolution).strip()
        existing_lower.add("resolution")
    if enable_sound is not None and not (existing_lower & SOUND_KEYS):
        parsed_sound = _parse_bool_or_toggle(enable_sound)
        if parsed_sound is not None:
            merged["enableSound"] = parsed_sound
            existing_lower.add("enablesound")

    return merged, explicit_ratio, shortcut_ratio


def merge_image_request_settings(
    explicit_settings: Mapping[str, Any] | None = None,
    *,
    aspect: str | None = None,
    resolution: str | None = None,
    count: int | None = None,
    output_format: str | None = None,
    quality: str | None = None,
    background: str | None = None,
) -> tuple[dict[str, Any], str | None, str | None]:
    """Unified CLI/MCP image shortcut merge preserving explicit settings > shortcuts priority.

    Returns ``(merged_settings_without_default_ratio, explicit_settings_ratio, shortcut_ratio)``.
    """
    merged: dict[str, Any] = dict(explicit_settings or {})
    explicit_ratio, _ = _extract_explicit_ratio_from_settings(merged)

    shortcut_ratio: str | None = None
    if aspect is not None and str(aspect).strip():
        shortcut_ratio = normalize_aspect_ratio(aspect, allow_auto=True)
        if shortcut_ratio is None:
            raise SchemaValidationError(
                f"Invalid shortcut aspect ratio: {aspect!r}",
                errors=[f"Invalid shortcut aspect ratio: {aspect!r}"],
            )

    existing_lower = {str(k).lower() for k in merged}
    if resolution is not None and str(resolution).strip() and "resolution" not in existing_lower:
        merged["resolution"] = str(resolution).strip()
        existing_lower.add("resolution")
    if count is not None and not (existing_lower & COUNT_KEYS):
        merged["count"] = int(count)
        existing_lower.add("count")
    if output_format is not None and str(output_format).strip() and not (existing_lower & FORMAT_KEYS):
        merged["output_format"] = str(output_format).strip()
        existing_lower.add("output_format")
    if quality is not None and str(quality).strip() and "quality" not in existing_lower:
        merged["quality"] = str(quality).strip()
        existing_lower.add("quality")
    if background is not None and str(background).strip() and "background" not in existing_lower:
        merged["background"] = str(background).strip()
        existing_lower.add("background")

    return merged, explicit_ratio, shortcut_ratio


def _scalar_eq_ci(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return str(a).lower() == str(b).lower()
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    return str(a).strip().lower() == str(b).strip().lower()


def _is_ratio_prop_active(
    ratio_meta: Mapping[str, Any],
    merged_settings: Mapping[str, Any],
    mode_props_map: Mapping[str, Mapping[str, Any]],
) -> bool:
    """Evaluate `activeWhen` on ratio_meta using merged_settings + schema defaults."""
    cond = ratio_meta.get("activeWhen")
    if not isinstance(cond, Mapping) or not cond:
        return True
    eff_vals: dict[str, Any] = {}
    for pname, meta in mode_props_map.items():
        if meta.get("default") is not None:
            eff_vals[pname] = meta["default"]
            cli_f = meta.get("cli_field")
            if cli_f:
                eff_vals[str(cli_f)] = meta["default"]
    for k, v in merged_settings.items():
        if v is not None:
            eff_vals[str(k)] = v
            kl = str(k).lower()
            if kl in FORMAT_KEYS:
                eff_vals["output_format"] = v
    for cond_k, expected in cond.items():
        actual = eff_vals.get(cond_k)
        if actual is None:
            for k, v in eff_vals.items():
                if str(k).lower() == str(cond_k).lower():
                    actual = v
                    break
        if isinstance(expected, (list, tuple, set)):
            if not any(_scalar_eq_ci(actual, item) for item in expected):
                return False
        else:
            if not _scalar_eq_ci(actual, expected):
                return False
    return True


def _extract_allowed_ratio_values(ratio_meta: Mapping[str, Any]) -> list[str]:
    raw_opts = ratio_meta.get("enum") or ratio_meta.get("options") or []
    allowed: list[str] = []
    for opt in raw_opts:
        raw_val = opt.get("value") if isinstance(opt, Mapping) else opt
        if raw_val in (None, ""):
            continue
        norm = normalize_aspect_ratio(raw_val, allow_auto=True) or str(raw_val).strip()
        if norm not in allowed:
            allowed.append(norm)
    return allowed


def _inject_plan_duration_if_absent(
    *,
    merged_settings: dict[str, Any],
    plan_duration: int,
    mode_props_map: Mapping[str, Mapping[str, Any]],
    model_display_name: str,
    warnings_out: list[str],
) -> None:
    if (
        "duration" in merged_settings
        or "duration_auto" in merged_settings
        or plan_duration <= 0
    ):
        return
    dur_meta = mode_props_map.get("duration") or mode_props_map.get("duration_auto")
    if dur_meta is None:
        return
    prop_name = str(dur_meta.get("prop") or "duration")
    target_dur = int(plan_duration)
    raw_opts = dur_meta.get("enum") or dur_meta.get("options") or []
    num_opts: list[int] = []
    for opt in raw_opts:
        raw_val = opt.get("value") if isinstance(opt, Mapping) else opt
        try:
            val_int = int(str(raw_val).rstrip("sS"))
        except (TypeError, ValueError):
            continue
        if val_int > 0:
            num_opts.append(val_int)
    if num_opts:
        unique_opts = sorted(set(num_opts))
        if target_dur in unique_opts:
            merged_settings[prop_name] = target_dur
        else:
            ge_opts = [v for v in unique_opts if v >= target_dur]
            chosen = ge_opts[0] if ge_opts else unique_opts[-1]
            merged_settings[prop_name] = chosen
            warnings_out.append(
                f"Episode duration {target_dur}s not in {model_display_name} "
                f"options {unique_opts}; auto-adjusted {prop_name}={chosen}"
            )
    elif raw_opts:
        pass
    else:
        min_v = dur_meta.get("min")
        max_v = dur_meta.get("max")
        chosen = target_dur
        if isinstance(min_v, (int, float)) and min_v > 0 and chosen < int(min_v):
            chosen = int(min_v)
        if isinstance(max_v, (int, float)) and max_v > 0 and chosen > int(max_v):
            chosen = int(max_v)
        if chosen != target_dur:
            warnings_out.append(
                f"Episode duration {target_dur}s clamped to {model_display_name} "
                f"range [{min_v}, {max_v}] -> {prop_name}={chosen}"
            )
        merged_settings[prop_name] = chosen


def _canonicalize_for_fingerprint(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        return {str(k): _canonicalize_for_fingerprint(v) for k, v in sorted(obj.items(), key=lambda x: str(x[0]))}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize_for_fingerprint(x) for x in obj]
    if isinstance(obj, Path):
        return str(obj)
    return obj


def compute_asset_digests(ordered_slots: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Compute deterministic content digests for ordered input media slots."""
    digests: list[dict[str, Any]] = []
    for idx, slot in enumerate(ordered_slots, start=1):
        raw_p = str(slot.get("file_path") or "")
        p = Path(raw_p) if raw_p else None
        media_kind = str(slot.get("media_kind") or "")
        filename = str(slot.get("filename") or (p.name if p else ""))
        size_bytes = 0
        sha16 = ""
        if p is not None and p.is_file():
            size_bytes = p.stat().st_size
            h = hashlib.sha256()
            with p.open("rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    h.update(chunk)
            sha16 = h.hexdigest()[:16]
        else:
            sha16 = hashlib.sha256(raw_p.encode("utf-8")).hexdigest()[:16]
        digests.append({
            "index": int(slot.get("index") or idx),
            "media_kind": media_kind,
            "filename": filename,
            "size_bytes": size_bytes,
            "sha16": sha16,
        })
    return digests


def compute_request_fingerprint(
    *,
    model_key: str,
    modality: str,
    mode_type: str,
    effective_settings: Mapping[str, Any],
    prompt: str,
    input_asset_digests: Sequence[Mapping[str, Any]],
) -> tuple[str, str]:
    """Compute deterministic ``(request_fingerprint, prompt_sha256)`` for billing-safe resume."""
    prompt_sha256 = hashlib.sha256((prompt or "").strip().encode("utf-8")).hexdigest()
    canonical_settings: dict[str, Any] = {}
    # Collapse any ratio alias key into a single canonical 'ratio' key in fingerprint payload
    for rk, rv in (effective_settings or {}).items():
        if str(rk).lower() in RATIO_KEYS:
            val = normalize_aspect_ratio(rv, allow_auto=True) or str(rv)
            canonical_settings["ratio"] = val
        else:
            canonical_settings[str(rk)] = rv
    payload = {
        "schema": 1,
        "model_key": str(model_key),
        "modality": str(modality),
        "mode_type": str(mode_type),
        "effective_settings": _canonicalize_for_fingerprint(canonical_settings),
        "prompt_sha256": prompt_sha256,
        "input_asset_digests": _canonicalize_for_fingerprint(list(input_asset_digests)),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32], prompt_sha256


def finalize_resolved_fingerprint(
    resolved: ResolvedGenerationRequest,
    normalized_settings: Mapping[str, Any],
) -> ResolvedGenerationRequest:
    """Recompute deterministic request_fingerprint AFTER schema normalization (P1-02)."""
    eff_norm = dict(normalized_settings or {})
    canonical_settings: dict[str, Any] = {}
    for rk, rv in eff_norm.items():
        if str(rk).lower() in RATIO_KEYS:
            val = normalize_aspect_ratio(rv, allow_auto=True) or str(rv)
            canonical_settings["ratio"] = val
        else:
            canonical_settings[str(rk)] = rv
    payload = {
        "schema": 1,
        "model_key": str(resolved.model_key),
        "modality": str(resolved.modality),
        "mode_type": str(resolved.mode_type),
        "effective_settings": _canonicalize_for_fingerprint(canonical_settings),
        "prompt_sha256": resolved.prompt_sha256,
        "input_asset_digests": _canonicalize_for_fingerprint(list(resolved.input_asset_digests)),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    final_fp = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]
    return ResolvedGenerationRequest(
        model_key=resolved.model_key,
        model_display_name=resolved.model_display_name,
        modality=resolved.modality,
        mode_type=resolved.mode_type,
        effective_settings=eff_norm,
        aspect_resolution=resolved.aspect_resolution,
        request_fingerprint=final_fp,
        prompt_sha256=resolved.prompt_sha256,
        input_asset_digests=list(resolved.input_asset_digests),
        warnings=list(resolved.warnings),
    )


@dataclass(frozen=True)
class ResolvedGenerationRequest:
    """Resolved, schema-checked generation request with deterministic fingerprint."""

    model_key: str
    model_display_name: str
    modality: str
    mode_type: str
    effective_settings: dict[str, Any]
    aspect_resolution: EffectiveRequest
    request_fingerprint: str
    prompt_sha256: str
    input_asset_digests: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_key": self.model_key,
            "model_display_name": self.model_display_name,
            "modality": self.modality,
            "mode_type": self.mode_type,
            "effective_settings": dict(self.effective_settings),
            "aspect_resolution": self.aspect_resolution.to_dict(),
            "request_fingerprint": self.request_fingerprint,
            "prompt_sha256": self.prompt_sha256,
            "input_asset_digests": list(self.input_asset_digests),
            "warnings": list(self.warnings),
        }


def resolve_generation_request(
    *,
    model_key: str,
    model_display_name: str,
    modality: str,
    mode_type: str,
    mode_props_map: Mapping[str, Mapping[str, Any]],
    prompt: str,
    ordered_slots: Sequence[Mapping[str, Any]],
    explicit_settings: Mapping[str, Any] | None = None,
    shortcut_aspect: str | None = None,
    manifest_explicit_aspect: str | None = None,
    project_preference: ProjectPreference | str | None = None,
    plan_duration: int = 0,
    default_aspect: str = "16:9",
) -> ResolvedGenerationRequest:
    """Resolve effective settings & enforce Fail-Fast model schema aspect validation."""
    merged, explicit_settings_ratio, norm_shortcut = merge_video_request_settings(
        explicit_settings,
        aspect=shortcut_aspect,
    )
    aspect_res = resolve_libtv_aspect(
        explicit_settings_aspect=explicit_settings_ratio,
        shortcut_aspect=norm_shortcut,
        manifest_explicit_aspect=manifest_explicit_aspect,
        project_preference=project_preference,
        default_aspect=default_aspect,
    )
    warnings_out: list[str] = list(aspect_res.warnings)

    ratio_meta: Mapping[str, Any] | None = None
    for cand in _RATIO_PROP_CANDIDATES:
        if cand in mode_props_map:
            ratio_meta = mode_props_map[cand]
            break

    # Strip raw alias keys before writing canonical schema prop
    for k in list(merged.keys()):
        if str(k).lower() in RATIO_KEYS:
            del merged[k]

    req_from_non_default = aspect_res.source != "default"
    effective_aspect_for_record = aspect_res.aspect_ratio
    effective_source_override: str | None = None

    if ratio_meta is not None:
        ratio_prop = str(ratio_meta.get("prop") or "ratio")
        ratio_active = _is_ratio_prop_active(ratio_meta, merged, mode_props_map)
        allowed_vals = _extract_allowed_ratio_values(ratio_meta)
        raw_schema_default = ratio_meta.get("default")
        schema_default = (
            normalize_aspect_ratio(raw_schema_default, allow_auto=True)
            if raw_schema_default not in (None, "")
            else None
        )

        if not ratio_active:
            if req_from_non_default:
                raise SchemaValidationError(
                    f"Model {model_display_name} (mode={mode_type}) disables aspect ratio setting "
                    f"under current options (activeWhen={ratio_meta.get('activeWhen')}), "
                    f"cannot apply requested ratio {aspect_res.aspect_ratio!r} (source={aspect_res.source})",
                    errors=[
                        f"Aspect ratio setting {ratio_prop!r} is inactive under current options "
                        f"for {model_display_name}/{mode_type}"
                    ],
                    warnings=warnings_out,
                    details={
                        "model": model_display_name,
                        "mode_type": mode_type,
                        "requested_aspect": aspect_res.aspect_ratio,
                        "aspect_source": aspect_res.source,
                        "activeWhen": ratio_meta.get("activeWhen"),
                    },
                )
            effective_aspect_for_record = "auto"
            effective_source_override = "inactive_omitted"
        elif not req_from_non_default:
            chosen_default: str | None = None
            if modality == "image" and schema_default and (not allowed_vals or schema_default in allowed_vals):
                chosen_default = schema_default
                effective_source_override = "schema_default"
            elif not allowed_vals or aspect_res.aspect_ratio in allowed_vals:
                chosen_default = aspect_res.aspect_ratio
            else:
                for cand_fb in (schema_default, "adaptive", "auto"):
                    if cand_fb and cand_fb in allowed_vals:
                        chosen_default = cand_fb
                        effective_source_override = "schema_default_fallback"
                        warnings_out.append(
                            f"Model {model_display_name} ({mode_type}) supports {allowed_vals}; "
                            f"no explicit ratio requested, using {ratio_prop}={cand_fb!r}."
                        )
                        break
                if chosen_default is None and modality == "image" and allowed_vals:
                    chosen_default = allowed_vals[0]
                    effective_source_override = "schema_default_fallback"
            if chosen_default is None:
                raise SchemaValidationError(
                    f"Model {model_display_name} (mode={mode_type}) does not support default aspect ratio "
                    f"{aspect_res.aspect_ratio!r}; allowed={allowed_vals}",
                    errors=[
                        f"Unsupported aspect ratio {aspect_res.aspect_ratio!r} for "
                        f"{model_display_name}/{mode_type}; allowed={allowed_vals}"
                    ],
                    warnings=warnings_out,
                    details={
                        "model": model_display_name,
                        "mode_type": mode_type,
                        "requested_aspect": aspect_res.aspect_ratio,
                        "aspect_source": aspect_res.source,
                        "source_chain": aspect_res.source_chain,
                        "allowed_aspects": allowed_vals,
                    },
                )
            effective_aspect_for_record = chosen_default
            merged[ratio_prop] = chosen_default
        else:
            req_val = aspect_res.aspect_ratio
            if allowed_vals and req_val not in allowed_vals:
                if req_val == "auto" and "adaptive" in allowed_vals:
                    effective_aspect_for_record = "adaptive"
                    merged[ratio_prop] = "adaptive"
                    effective_source_override = f"{aspect_res.source}->adaptive_alias"
                    warnings_out.append(
                        f"Model {model_display_name} ({mode_type}) uses 'adaptive' instead of 'auto'; "
                        f"normalized {ratio_prop}='adaptive'."
                    )
                elif req_val == "adaptive" and "auto" in allowed_vals:
                    effective_aspect_for_record = "auto"
                    merged[ratio_prop] = "auto"
                    effective_source_override = f"{aspect_res.source}->auto_alias"
                    warnings_out.append(
                        f"Model {model_display_name} ({mode_type}) uses 'auto' instead of 'adaptive'; "
                        f"normalized {ratio_prop}='auto'."
                    )
                else:
                    raise SchemaValidationError(
                        f"Model {model_display_name} (mode={mode_type}) does not support aspect ratio "
                        f"{aspect_res.aspect_ratio!r} (source={aspect_res.source}); allowed={allowed_vals}",
                        errors=[
                            f"Unsupported aspect ratio {aspect_res.aspect_ratio!r} for "
                            f"{model_display_name}/{mode_type}; allowed={allowed_vals}"
                        ],
                        warnings=warnings_out,
                        details={
                            "model": model_display_name,
                            "mode_type": mode_type,
                            "requested_aspect": aspect_res.aspect_ratio,
                            "aspect_source": aspect_res.source,
                            "source_chain": aspect_res.source_chain,
                            "allowed_aspects": allowed_vals,
                        },
                    )
            else:
                merged[ratio_prop] = req_val
    elif req_from_non_default:
        raise SchemaValidationError(
            f"Model {model_display_name} (mode={mode_type}) does not expose an aspect ratio setting, "
            f"cannot satisfy requested ratio {aspect_res.aspect_ratio!r} (source={aspect_res.source})",
            errors=[
                f"Model {model_display_name}/{mode_type} has no aspect ratio parameter "
                f"for requested ratio {aspect_res.aspect_ratio!r}"
            ],
            warnings=warnings_out,
            details={
                "model": model_display_name,
                "mode_type": mode_type,
                "requested_aspect": aspect_res.aspect_ratio,
                "aspect_source": aspect_res.source,
                "source_chain": aspect_res.source_chain,
            },
        )

    if plan_duration > 0:
        _inject_plan_duration_if_absent(
            merged_settings=merged,
            plan_duration=plan_duration,
            mode_props_map=mode_props_map,
            model_display_name=model_display_name,
            warnings_out=warnings_out,
        )

    if effective_aspect_for_record != aspect_res.aspect_ratio or effective_source_override:
        aspect_res = EffectiveRequest(
            aspect_ratio=effective_aspect_for_record,
            source=effective_source_override or f"{aspect_res.source}->auto_fallback",
            explicit_override=aspect_res.explicit_override,
            source_chain=aspect_res.source_chain,
            warnings=warnings_out,
        )

    asset_digests = compute_asset_digests(ordered_slots)
    fp, prompt_sha256 = compute_request_fingerprint(
        model_key=model_key,
        modality=modality,
        mode_type=mode_type,
        effective_settings=merged,
        prompt=prompt,
        input_asset_digests=asset_digests,
    )
    return ResolvedGenerationRequest(
        model_key=model_key,
        model_display_name=model_display_name,
        modality=modality,
        mode_type=mode_type,
        effective_settings=merged,
        aspect_resolution=aspect_res,
        request_fingerprint=fp,
        prompt_sha256=prompt_sha256,
        input_asset_digests=asset_digests,
        warnings=warnings_out,
    )


# ==============================================================================
# Composite-Key Submission Ledger & Remote Reconciliation Guard
# ==============================================================================

def classify_remote_node_status(node_payload: Any) -> tuple[str, str]:
    """Classify remote `libtv node <id>` payload into: completed | in_flight | safe_to_resubmit | unknown."""
    if not isinstance(node_payload, Mapping):
        return "unknown", "non_mapping_payload"
    inner = node_payload.get("data") if isinstance(node_payload.get("data"), Mapping) else {}
    task_info = inner.get("taskInfo") if isinstance(inner.get("taskInfo"), Mapping) else {}

    # Explicit boolean hint if present
    if node_payload.get("not_submitted") is True or inner.get("not_submitted") is True:
        return "safe_to_resubmit", "explicit_not_submitted"

    candidates = [
        task_info.get("status"),
        inner.get("status"),
        node_payload.get("status"),
        task_info.get("state"),
        inner.get("state"),
        node_payload.get("state"),
    ]
    raw_status = next((v for v in candidates if v is not None and str(v).strip() != ""), None)
    if raw_status is None:
        return "unknown", "missing_status_field"

    if isinstance(raw_status, bool):
        return "unknown", f"boolean_status:{raw_status}"
    if isinstance(raw_status, int):
        if raw_status == 2:
            return "completed", "int_status:2"
        if raw_status in (0, 1):
            return "in_flight", f"int_status:{raw_status}"
        if raw_status in (-1, 3, 4):
            return "safe_to_resubmit", f"int_status:{raw_status}"
        return "unknown", f"int_status:{raw_status}"

    low = str(raw_status).strip().lower()
    if low in _REMOTE_COMPLETED_STRINGS:
        return "completed", f"str_status:{low}"
    if low in _REMOTE_IN_FLIGHT_STRINGS:
        return "in_flight", f"str_status:{low}"
    if low in _REMOTE_SAFE_RESUBMIT_STRINGS:
        return "safe_to_resubmit", f"str_status:{low}"
    return "unknown", f"unrecognized_status:{raw_status}"


class SubmissionLedger:
    """Append-only fsync JSONL ledger indexed by composite key `(segment_id, request_fingerprint)`."""

    def __init__(self, path: str | Path) -> None:
        self.path: Path = Path(path)

    @staticmethod
    def _read_file_records(file_path: Path) -> list[dict[str, Any]]:
        if not file_path.is_file():
            return []
        out: list[dict[str, Any]] = []
        with file_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
        return out

    def _candidate_read_paths(self) -> list[Path]:
        """Support smooth backward-compatible read across `.libtv_runner_ledger.jsonl` and canonical ledger."""
        if self.path.name == DEFAULT_LEDGER_FILENAME:
            legacy_sibling = self.path.with_name(LEGACY_RUNNER_LEDGER_FILENAME)
            if legacy_sibling.is_file():
                return [legacy_sibling, self.path]
        elif self.path.name == LEGACY_RUNNER_LEDGER_FILENAME:
            canonical_sibling = self.path.with_name(DEFAULT_LEDGER_FILENAME)
            if canonical_sibling.is_file():
                return [self.path, canonical_sibling]
        return [self.path]

    def read_all(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in self._candidate_read_paths():
            out.extend(self._read_file_records(p))
        return out

    def append(self, entry: Mapping[str, Any]) -> dict[str, Any]:
        rec = dict(entry)
        rec.setdefault("ts", utc_now_iso())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        return rec

    def _scan_composite_state(
        self,
    ) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
        """Scan formal records while preventing non-paid `staged` from masking unresolved paid records."""
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        unresolved_paid: dict[tuple[str, str], dict[str, Any]] = {}
        for item in self.read_all():
            if item.get("exec_mode") == "dry_run" or item.get("status") == "dry_run":
                continue
            sid = str(item.get("segment_id") or "").strip()
            fp = str(item.get("request_fingerprint") or "").strip()
            if not (sid and fp):
                continue
            key = (sid, fp)
            st = str(item.get("status") or "").strip()
            mode = str(item.get("exec_mode") or "").strip()

            if st in _PENDING_STATUSES:
                unresolved_paid[key] = item
                latest[key] = item
            elif st in ("completed", "reconciled_safe_to_resubmit"):
                unresolved_paid.pop(key, None)
                latest[key] = item
            elif st == "failed":
                pend = unresolved_paid.get(key)
                if pend is not None:
                    pend_nid = str(pend.get("node_id") or "").strip()
                    fail_nid = str(item.get("node_id") or "").strip()
                    if pend_nid and fail_nid and pend_nid == fail_nid:
                        unresolved_paid.pop(key, None)
                        latest[key] = item
                else:
                    latest[key] = item
            elif st == "staged" or mode == "stage_only":
                if key in unresolved_paid:
                    latest[key] = unresolved_paid[key]
                elif latest.get(key, {}).get("status") == "completed" and not bool(item.get("forced")):
                    pass
                else:
                    latest[key] = item
            else:
                if key not in unresolved_paid:
                    latest[key] = item
        return latest, unresolved_paid

    def latest_by_composite(self) -> dict[tuple[str, str], dict[str, Any]]:
        """Return latest formal (non-dry-run) record per `(segment_id, request_fingerprint)`."""
        latest, _ = self._scan_composite_state()
        return latest

    def unresolved_paid_for_key(self, segment_id: str, request_fingerprint: str) -> dict[str, Any] | None:
        _, unresolved_paid = self._scan_composite_state()
        return unresolved_paid.get((str(segment_id).strip(), str(request_fingerprint).strip()))

    def latest_for_key(self, segment_id: str, request_fingerprint: str) -> dict[str, Any] | None:
        return self.latest_by_composite().get((str(segment_id).strip(), str(request_fingerprint).strip()))

    def legacy_completed_for_segment(self, segment_id: str) -> dict[str, Any] | None:
        """Find latest legacy record (missing request_fingerprint) for a segment."""
        hit: dict[str, Any] | None = None
        target_sid = str(segment_id).strip()
        for item in self.read_all():
            if item.get("exec_mode") == "dry_run" or item.get("status") == "dry_run":
                continue
            if str(item.get("segment_id") or "").strip() != target_sid:
                continue
            if str(item.get("request_fingerprint") or "").strip():
                continue
            if item.get("status") == "completed":
                hit = item
        return hit

    def find_other_fingerprint_using_out_file(
        self,
        out_file: Path,
        *,
        segment_id: str,
        request_fingerprint: str,
    ) -> dict[str, Any] | None:
        norm_out = str(out_file.resolve()).lower()
        for (sid, fp), rec in self.latest_by_composite().items():
            if sid == segment_id and fp == request_fingerprint:
                continue
            rec_out = rec.get("out_file")
            if not rec_out:
                continue
            try:
                rec_norm = str(Path(str(rec_out)).resolve()).lower()
            except Exception:
                rec_norm = str(rec_out).lower()
            if rec_norm == norm_out and rec.get("status") in ("completed", "staged", "pre_submit", "submitted", "submitted_unknown"):
                return rec
        # Also check legacy records occupying the exact same path
        leg = self.legacy_completed_for_segment(segment_id)
        if leg and leg.get("out_file"):
            try:
                leg_norm = str(Path(str(leg["out_file"])).resolve()).lower()
            except Exception:
                leg_norm = str(leg["out_file"]).lower()
            if leg_norm == norm_out:
                return leg
        return None

    def summarize(self, *, min_bytes: int = 1024) -> dict[str, Any]:
        entries = self.read_all()
        latest_comp = self.latest_by_composite()
        # Preserve backward compatibility for legacy entries without fingerprint
        latest_all: dict[str, dict[str, Any]] = {}
        for (sid, fp), rec in latest_comp.items():
            latest_all[f"{sid}@{fp[:8]}"] = rec
        for item in entries:
            sid = str(item.get("segment_id") or "").strip()
            fp = str(item.get("request_fingerprint") or "").strip()
            if sid and not fp:
                latest_all[sid] = item

        counts = {
            "completed": 0,
            "staged": 0,
            "pre_submit": 0,
            "submitted": 0,
            "submitted_unknown": 0,
            "failed": 0,
            "dry_run": 0,
            "other": 0,
        }
        file_ok_count = 0
        segments_out: list[dict[str, Any]] = []
        for key in sorted(latest_all):
            rec = dict(latest_all[key])
            st = str(rec.get("status") or "other")
            counts[st if st in counts else "other"] += 1
            out_p = Path(str(rec.get("out_file") or "")) if rec.get("out_file") else None
            actual_bytes = out_p.stat().st_size if (out_p and out_p.is_file()) else 0
            file_ok = actual_bytes > min_bytes
            if file_ok:
                file_ok_count += 1
            rec["file_ok"] = file_ok
            rec["actual_size_bytes"] = actual_bytes
            segments_out.append(rec)

        return {
            "ok": True,
            "ledger": str(self.path),
            "exists": any(p.is_file() for p in self._candidate_read_paths()),
            "total_records": len(entries),
            "total_segments": len(segments_out),
            "completed": counts["completed"],
            "staged": counts["staged"],
            "pre_submit": counts["pre_submit"],
            "submitted": counts["submitted"],
            "submitted_unknown": counts["submitted_unknown"],
            "failed": counts["failed"],
            "dry_run": counts["dry_run"],
            "file_ok": file_ok_count,
            "segments": segments_out,
        }


def resolve_isolated_out_file(
    base_out: Path,
    *,
    segment_id: str,
    effective_aspect: str,
    request_fingerprint: str,
    ledger: SubmissionLedger,
    video_dim_prober: VideoDimProber | None = None,
) -> Path:
    """Prevent overwriting an existing clip generated under a different ratio/fingerprint or untracked disk file."""
    existing_same = ledger.latest_for_key(segment_id, request_fingerprint)
    if existing_same and existing_same.get("out_file"):
        return Path(str(existing_same["out_file"]))

    conflict = ledger.find_other_fingerprint_using_out_file(
        base_out,
        segment_id=segment_id,
        request_fingerprint=request_fingerprint,
    )
    has_conflict = conflict is not None
    if not has_conflict and base_out.is_file() and base_out.stat().st_size > 0:
        if video_dim_prober is not None and effective_aspect not in ("", "auto", "adaptive"):
            try:
                w, h = video_dim_prober(base_out)
                if w and h:
                    matched, _ = match_video_aspect(w, h, effective_aspect)
                    if not matched:
                        has_conflict = True
            except Exception:
                pass
    if not has_conflict:
        return base_out

    aspect_tag = re.sub(r"[^A-Za-z0-9]+", "x", effective_aspect or "ratio").strip("x") or "ratio"
    cand = base_out.with_name(f"{base_out.stem}__{aspect_tag}_{request_fingerprint[:8]}{base_out.suffix}")
    seq = 2
    while ledger.find_other_fingerprint_using_out_file(
        cand,
        segment_id=segment_id,
        request_fingerprint=request_fingerprint,
    ) is not None:
        cand = base_out.with_name(f"{base_out.stem}__{aspect_tag}_{request_fingerprint[:8]}_{seq}{base_out.suffix}")
        seq += 1
    return cand


def verify_legacy_resume(
    legacy_record: Mapping[str, Any],
    *,
    expected_aspect: str,
    expected_model: str,
    expected_model_key: str | None = None,
    expected_mode_type: str | None,
    min_bytes: int = 1024,
    video_dim_prober: VideoDimProber = default_video_dim_prober,
) -> tuple[bool, str, dict[str, Any]]:
    """Strictly verify whether a legacy (fingerprint-less) record is safe to reuse under --resume-legacy."""
    out_raw = legacy_record.get("out_file")
    if not out_raw:
        return False, "legacy_missing_out_file", {}
    out_path = Path(str(out_raw))
    if not out_path.is_file():
        return False, "legacy_file_not_found", {"out_file": str(out_path)}
    size_bytes = out_path.stat().st_size
    if size_bytes <= min_bytes:
        return False, "legacy_file_too_small", {"out_file": str(out_path), "size_bytes": size_bytes}

    # Verify checkable request metadata if present (allow matching display_name OR model_key)
    rec_model = str(legacy_record.get("model") or "").strip().lower()
    exp_models = {
        m for m in (str(expected_model or "").strip().lower(), str(expected_model_key or "").strip().lower()) if m
    }
    if rec_model and exp_models and rec_model not in exp_models:
        return False, f"legacy_model_mismatch:{rec_model}!={expected_model}", {
            "legacy_model": rec_model,
            "expected_model": expected_model,
            "expected_model_key": expected_model_key,
        }

    rec_mode = str(legacy_record.get("mode_type") or "").strip().lower()
    exp_mode = str(expected_mode_type or "").strip().lower()
    if rec_mode and exp_mode and rec_mode != exp_mode:
        return False, f"legacy_mode_mismatch:{rec_mode}!={exp_mode}", {
            "legacy_mode": rec_mode,
            "expected_mode": exp_mode,
        }

    width, height = video_dim_prober(out_path)
    if not width or not height:
        return False, "legacy_aspect_unverifiable", {"out_file": str(out_path)}

    matched, inferred_aspect = match_video_aspect(width, height, expected_aspect)
    if not matched:
        return False, f"legacy_aspect_mismatch:{inferred_aspect}!={expected_aspect}", {
            "out_file": str(out_path),
            "width": width,
            "height": height,
            "inferred_aspect": inferred_aspect,
            "expected_aspect": expected_aspect,
        }

    return True, "legacy_verified", {
        "out_file": str(out_path),
        "size_bytes": size_bytes,
        "width": width,
        "height": height,
        "inferred_aspect": inferred_aspect,
    }


def reconcile_before_submit(
    *,
    ledger: SubmissionLedger,
    segment_id: str,
    resolved: ResolvedGenerationRequest,
    out_file: Path,
    get_node_fn: Callable[[str, str], Mapping[str, Any]],
    download_node_fn: Callable[[str, str, Path], Mapping[str, Any]] | None = None,
    force: bool = False,
    resume_legacy: bool = False,
    stage_only: bool = False,
    min_bytes: int = 1024,
    video_dim_prober: VideoDimProber = default_video_dim_prober,
) -> dict[str, Any]:
    """Check composite-key ledger & reconcile completed/staged/in-flight/unknown submissions before paid run.

    Returns a dict with ``action`` in:
      - ``"skip_completed"``: safe reuse (0 credits)
      - ``"reconciled_downloaded"``: remote already completed, downloaded locally (0 new credits)
      - ``"resume_staged"``: previously staged node verified ready on remote; reuse node_id directly
      - ``"proceed"``: safe to create/run a new submission
    Raises ``LibTVError`` (``REMOTE_TASK_IN_FLIGHT`` / ``REMOTE_STATE_UNKNOWN`` /
    ``COMPLETED_LOCAL_MISSING_UNRECOVERABLE``) if duplicate billing cannot be ruled out.
    """
    prev = (
        ledger.unresolved_paid_for_key(segment_id, resolved.request_fingerprint)
        or ledger.latest_for_key(segment_id, resolved.request_fingerprint)
    )

    # 1. Exact composite-key completed reuse (NEVER fall through to blind re-billing when local file is missing!)
    if prev and prev.get("status") == "completed" and not force:
        prev_out = Path(str(prev.get("out_file") or out_file))
        if prev_out.is_file() and prev_out.stat().st_size > min_bytes:
            return {
                "action": "skip_completed",
                "reason": "already_completed_fingerprint_match",
                "record": prev,
                "out_file": str(prev_out),
                "size_bytes": prev_out.stat().st_size,
            }
        pid = str(prev.get("project_id") or "").strip()
        nid = str(prev.get("node_id") or "").strip()
        tid = str(prev.get("task_id") or "").strip()
        if pid and nid:
            try:
                remote_payload = get_node_fn(pid, nid)
            except Exception as exc:
                raise LibTVError(
                    f"Completed record for {segment_id} ({resolved.request_fingerprint[:8]}) is missing local file "
                    f"{prev_out} and remote node={nid} could not be queried; refusing blind re-billing: {exc}",
                    code="REMOTE_STATE_UNKNOWN",
                    retryable=False,
                    details={
                        "segment_id": segment_id,
                        "request_fingerprint": resolved.request_fingerprint,
                        "project_id": pid,
                        "node_id": nid,
                        "task_id": tid or None,
                        "missing_out_file": str(prev_out),
                    },
                ) from exc
            cls, detail_reason = classify_remote_node_status(remote_payload)
            if cls == "completed" and download_node_fn is not None:
                dl_res = dict(download_node_fn(pid, nid, out_file))
                size_bytes = out_file.stat().st_size if out_file.is_file() else int(dl_res.get("size_bytes") or 0)
                rec = ledger.append({
                    "segment_id": segment_id,
                    "request_fingerprint": resolved.request_fingerprint,
                    "effective_aspect": resolved.aspect_resolution.aspect_ratio,
                    "exec_mode": "live",
                    "status": "completed",
                    "model": resolved.model_display_name,
                    "mode_type": resolved.mode_type,
                    "project_id": pid,
                    "node_id": nid,
                    "task_id": tid or None,
                    "out_file": str(out_file),
                    "size_bytes": size_bytes,
                    "reconciled_from": "completed_missing_local",
                })
                return {
                    "action": "reconciled_downloaded",
                    "reason": f"redownloaded_missing_local ({detail_reason})",
                    "record": rec,
                    "download": dl_res,
                    "out_file": str(out_file),
                    "size_bytes": size_bytes,
                }
            if cls == "completed" and stage_only:
                return {
                    "action": "skip_completed",
                    "reason": f"already_completed_remote ({detail_reason})",
                    "record": prev,
                    "out_file": str(prev.get("out_file") or ""),
                    "size_bytes": int(prev.get("size_bytes") or 0),
                }
        raise LibTVError(
            f"Completed record for {segment_id} ({resolved.request_fingerprint[:8]}) is missing local file "
            f"{prev_out} and could not be restored free from remote node={nid or 'none'}; "
            f"refusing automatic re-billing (pass --force explicitly to re-pay).",
            code="COMPLETED_LOCAL_MISSING_UNRECOVERABLE",
            retryable=False,
            details={
                "segment_id": segment_id,
                "request_fingerprint": resolved.request_fingerprint,
                "project_id": pid or None,
                "node_id": nid or None,
                "task_id": tid or None,
                "missing_out_file": str(prev_out),
            },
        )

    # 1.5. Staged -> live (or repeat stage_only) direct node reuse (0 duplicate upload/create)
    if prev and prev.get("status") == "staged" and not force:
        pid = str(prev.get("project_id") or "").strip()
        nid = str(prev.get("node_id") or "").strip()
        if pid and nid:
            try:
                remote_payload = get_node_fn(pid, nid)
            except Exception as exc:
                raise LibTVError(
                    f"Cannot verify previously staged node={nid} (project={pid}) for {segment_id}; "
                    f"refusing duplicate upload/billing: {exc}",
                    code="REMOTE_STATE_UNKNOWN",
                    retryable=False,
                    details={
                        "segment_id": segment_id,
                        "request_fingerprint": resolved.request_fingerprint,
                        "project_id": pid,
                        "node_id": nid,
                        "previous_status": "staged",
                    },
                ) from exc
            cls, detail_reason = classify_remote_node_status(remote_payload)
            if cls == "completed":
                dl_res = None
                if download_node_fn is not None:
                    dl_res = dict(download_node_fn(pid, nid, out_file))
                size_bytes = out_file.stat().st_size if out_file.is_file() else int((dl_res or {}).get("size_bytes") or 0)
                rec = ledger.append({
                    "segment_id": segment_id,
                    "request_fingerprint": resolved.request_fingerprint,
                    "effective_aspect": resolved.aspect_resolution.aspect_ratio,
                    "exec_mode": "live",
                    "status": "completed",
                    "model": resolved.model_display_name,
                    "mode_type": resolved.mode_type,
                    "project_id": pid,
                    "node_id": nid,
                    "task_id": None,
                    "out_file": str(out_file) if download_node_fn is not None else "",
                    "size_bytes": size_bytes,
                    "reconciled_from": "staged",
                })
                return {
                    "action": "reconciled_downloaded",
                    "reason": f"staged_node_already_completed ({detail_reason})",
                    "record": rec,
                    "download": dl_res,
                    "out_file": str(out_file) if download_node_fn is not None else None,
                    "size_bytes": size_bytes,
                }
            if cls == "in_flight":
                raise LibTVError(
                    f"Previously staged node={nid} for {segment_id} is already in-flight ({detail_reason}); "
                    f"refusing duplicate billing.",
                    code="REMOTE_TASK_IN_FLIGHT",
                    retryable=False,
                    details={
                        "segment_id": segment_id,
                        "request_fingerprint": resolved.request_fingerprint,
                        "project_id": pid,
                        "node_id": nid,
                        "remote_status": detail_reason,
                    },
                )
            if cls == "safe_to_resubmit":
                if stage_only:
                    is_unsubmitted_draft = (
                        detail_reason in ("explicit_not_submitted", "int_status:-1")
                        or any(detail_reason == f"str_status:{s}" for s in _REMOTE_UNSUBMITTED_STRINGS)
                    )
                    if is_unsubmitted_draft:
                        return {
                            "action": "resume_staged",
                            "reason": f"reusing_staged_node ({detail_reason})",
                            "project_id": pid,
                            "node_id": nid,
                            "record": prev,
                        }
                    return {"action": "proceed", "reason": f"restaging_after_failed_staged_node ({detail_reason})"}
                return {
                    "action": "resume_staged",
                    "reason": f"reusing_staged_node ({detail_reason})",
                    "project_id": pid,
                    "node_id": nid,
                    "record": prev,
                }
            raise LibTVError(
                f"Previously staged node={nid} for {segment_id} has unknown remote status ({detail_reason}); "
                f"refusing duplicate billing.",
                code="REMOTE_STATE_UNKNOWN",
                retryable=False,
                details={
                    "segment_id": segment_id,
                    "request_fingerprint": resolved.request_fingerprint,
                    "project_id": pid,
                    "node_id": nid,
                    "remote_status": detail_reason,
                },
            )

    # 2. Unresolved pending / crashed / timed-out record -> MUST reconcile with remote first!
    if prev and prev.get("status") in _PENDING_STATUSES:
        pid = str(prev.get("project_id") or "").strip()
        nid = str(prev.get("node_id") or "").strip()
        tid = str(prev.get("task_id") or "").strip()
        if not pid or not nid:
            raise LibTVError(
                f"Previous submission for {segment_id} ({resolved.request_fingerprint[:8]}) is in "
                f"{prev.get('status')!r} state without project_id/node_id; refusing duplicate billing.",
                code="REMOTE_STATE_UNKNOWN",
                retryable=False,
                details={
                    "segment_id": segment_id,
                    "request_fingerprint": resolved.request_fingerprint,
                    "previous_status": prev.get("status"),
                    "project_id": pid or None,
                    "node_id": nid or None,
                    "task_id": tid or None,
                },
            )
        try:
            remote_payload = get_node_fn(pid, nid)
        except Exception as exc:
            raise LibTVError(
                f"Cannot verify remote status for {segment_id} node={nid} (project={pid}); "
                f"refusing duplicate billing to prevent double-charge: {exc}",
                code="REMOTE_STATE_UNKNOWN",
                retryable=False,
                details={
                    "segment_id": segment_id,
                    "request_fingerprint": resolved.request_fingerprint,
                    "project_id": pid,
                    "node_id": nid,
                    "task_id": tid or None,
                    "error": str(exc),
                },
            ) from exc

        cls, detail_reason = classify_remote_node_status(remote_payload)
        if cls == "completed":
            dl_res = None
            if download_node_fn is not None:
                dl_res = dict(download_node_fn(pid, nid, out_file))
            recorded_out = str(out_file) if download_node_fn is not None else str(prev.get("out_file") or "")
            size_bytes = (
                out_file.stat().st_size
                if (download_node_fn is not None and out_file.is_file())
                else int((dl_res or {}).get("size_bytes") or 0)
            )
            rec = ledger.append({
                "segment_id": segment_id,
                "request_fingerprint": resolved.request_fingerprint,
                "effective_aspect": resolved.aspect_resolution.aspect_ratio,
                "exec_mode": "live",
                "status": "completed",
                "model": resolved.model_display_name,
                "mode_type": resolved.mode_type,
                "project_id": pid,
                "node_id": nid,
                "task_id": tid or None,
                "out_file": recorded_out,
                "size_bytes": size_bytes,
                "reconciled_from": prev.get("status"),
            })
            return {
                "action": "reconciled_downloaded",
                "reason": f"remote_already_completed ({detail_reason})",
                "record": rec,
                "download": dl_res,
                "out_file": recorded_out or None,
                "size_bytes": size_bytes,
            }

        if cls == "in_flight":
            raise LibTVError(
                f"Remote task for {segment_id} is still in-flight (node_id={nid}, task_id={tid or 'pending'}, "
                f"status={detail_reason}); refusing duplicate billing.",
                code="REMOTE_TASK_IN_FLIGHT",
                retryable=False,
                details={
                    "segment_id": segment_id,
                    "request_fingerprint": resolved.request_fingerprint,
                    "project_id": pid,
                    "node_id": nid,
                    "task_id": tid or None,
                    "remote_status": detail_reason,
                },
            )

        if cls == "safe_to_resubmit":
            ledger.append({
                "segment_id": segment_id,
                "request_fingerprint": resolved.request_fingerprint,
                "effective_aspect": resolved.aspect_resolution.aspect_ratio,
                "exec_mode": "live",
                "status": "reconciled_safe_to_resubmit",
                "model": resolved.model_display_name,
                "mode_type": resolved.mode_type,
                "project_id": pid,
                "node_id": nid,
                "task_id": tid or None,
                "out_file": str(out_file),
                "message": f"Remote proved safe to resubmit ({detail_reason})",
            })
            return {"action": "proceed", "reason": f"reconciled_safe_to_resubmit ({detail_reason})"}

        # cls == "unknown" -> HARD STOP, NEVER blindly re-bill!
        raise LibTVError(
            f"Remote status for {segment_id} node_id={nid} is unknown ({detail_reason}); "
            f"refusing duplicate billing.",
            code="REMOTE_STATE_UNKNOWN",
            retryable=False,
            details={
                "segment_id": segment_id,
                "request_fingerprint": resolved.request_fingerprint,
                "project_id": pid,
                "node_id": nid,
                "task_id": tid or None,
                "remote_status": detail_reason,
            },
        )

    # 3. Legacy (fingerprint-less) ledger check: ONLY when --resume-legacy is explicitly passed AND verified
    if not force and resume_legacy:
        legacy_rec = ledger.legacy_completed_for_segment(segment_id)
        if legacy_rec is not None:
            ok, reason, details = verify_legacy_resume(
                legacy_rec,
                expected_aspect=resolved.aspect_resolution.aspect_ratio,
                expected_model=resolved.model_display_name,
                expected_model_key=resolved.model_key,
                expected_mode_type=resolved.mode_type,
                min_bytes=min_bytes,
                video_dim_prober=video_dim_prober,
            )
            if ok:
                return {
                    "action": "skip_completed",
                    "reason": "legacy_verified_reuse",
                    "record": legacy_rec,
                    "verification": details,
                    "out_file": details["out_file"],
                    "size_bytes": details["size_bytes"],
                }
            return {
                "action": "proceed",
                "reason": f"legacy_rejected:{reason}",
                "legacy_rejection": details,
            }

    return {"action": "proceed", "reason": "new_request"}


__all__ = [
    "RATIO_KEYS",
    "DURATION_KEYS",
    "SOUND_KEYS",
    "COUNT_KEYS",
    "FORMAT_KEYS",
    "DEFAULT_LEDGER_FILENAME",
    "LEGACY_RUNNER_LEDGER_FILENAME",
    "ResolvedGenerationRequest",
    "SubmissionLedger",
    "classify_remote_node_status",
    "compute_asset_digests",
    "compute_request_fingerprint",
    "default_video_dim_prober",
    "finalize_resolved_fingerprint",
    "infer_ledger_root_from_out_file",
    "merge_image_request_settings",
    "merge_video_request_settings",
    "reconcile_before_submit",
    "resolve_default_ledger_path",
    "resolve_generation_request",
    "resolve_isolated_out_file",
    "resolve_ledger_lock_path",
    "utc_now_iso",
    "verify_legacy_resume",
]
