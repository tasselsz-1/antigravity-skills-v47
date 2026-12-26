"""High-level LibTV CLI client combining transport, schema validation, and episode parsing.

Pure Python 3.11 standard-library implementation. Zero credit-consuming side
effects on dry-run/staging; single-flight locking and zero automatic retries on
credit-consuming ``--run`` calls.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.core.aspect_contract import (  # noqa: E402
    ProjectPreference,
    detect_project_preference,
    normalize_aspect_ratio,
)
from .cli_transport import CLIResult, LibTVTransport, SingleFlightLock, default_libtv_dir
from .episode_parser import (
    EpisodeSegmentPlan,
    MixedSlot,
    get_segment_plan,
    list_episode_segments,
    parse_episode,
)
from .errors import (
    CLICallError,
    DownloadError,
    InsufficientCreditsError,
    LibTVError,
    SingleFlightLockError,
)
from .request_resolver import (
    ResolvedGenerationRequest,
    SubmissionLedger,
    VideoDimProber,
    default_video_dim_prober,
    finalize_resolved_fingerprint,
    reconcile_before_submit,
    resolve_default_ledger_path,
    resolve_generation_request,
    resolve_isolated_out_file,
    resolve_ledger_lock_path,
)
from .schema_engine import (
    ModelCatalogEntry,
    SchemaRegistry,
    ValidationResult,
    normalize_mode_type,
    summarize_model_schema,
)
from .v47_adapter import (
    get_v47_segment_plan,
    parse_v47_delivery_manifest,
    resolve_v47_paths,
)

_IMAGE_EXTS = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".avif"}
)
_AUDIO_EXTS = frozenset({".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac", ".opus"})
_VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"})

_MEDIA_KIND_ALIASES = {
    "image": "image",
    "img": "image",
    "picture": "image",
    "photo": "image",
    "audio": "audio",
    "aud": "audio",
    "sound": "audio",
    "voice": "audio",
    "video": "video",
    "vid": "video",
}

_DEFAULT_VIDEO_MODEL = "Wan 3.0 Prime"
_DEFAULT_IMAGE_MODEL = "Lib Image 2.6 Pro"
_RATIO_RE = re.compile(r"\b(16:9|9:16|4:3|3:4|1:1|21:9)\b")


def _infer_media_kind(file_path: Path, media_kind: str = "auto") -> str:
    """Resolve media kind ('image', 'audio', or 'video') from explicit hint or suffix."""
    hint = (media_kind or "auto").strip().lower()
    if hint and hint != "auto":
        mapped = _MEDIA_KIND_ALIASES.get(hint)
        if not mapped:
            raise ValueError(
                f"Unsupported media_kind {media_kind!r}; expected auto/image/audio/video"
            )
        return mapped

    suffix = file_path.suffix.lower()
    if suffix in _IMAGE_EXTS:
        return "image"
    if suffix in _AUDIO_EXTS:
        return "audio"
    if suffix in _VIDEO_EXTS:
        return "video"

    guessed, _ = mimetypes.guess_type(str(file_path))
    if guessed:
        major = guessed.split("/", 1)[0].lower()
        if major in {"image", "audio", "video"}:
            return major

    raise ValueError(f"Cannot infer media_kind from file extension: {file_path}")


def _format_setting_value(value: Any) -> str:
    """Format a normalized CLI setting value for `-s key=value`."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def _extract_node_id(payload: Mapping[str, Any]) -> str:
    """Extract node UUID/key from upload or node-create JSON payloads."""
    for key in ("nodeKey", "newNodeKey", "nodeId", "id"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    react_node = payload.get("reactFlowNode")
    if isinstance(react_node, Mapping):
        val = react_node.get("id")
        if isinstance(val, str) and val.strip():
            return val.strip()
    raise CLICallError(
        "Missing node identifier in libtv CLI JSON response",
        code="MISSING_NODE_ID",
        retryable=False,
        details={"keys": sorted(payload.keys())},
    )


def _is_vip_from_account_info(info: Mapping[str, Any] | None) -> bool:
    """Strictly determine VIP membership from `account info` payload."""
    if not isinstance(info, Mapping):
        return False
    active = info.get("activeAccount")
    member: Any = None
    if isinstance(active, Mapping):
        member = active.get("memberAccount")
    elif isinstance(info.get("memberAccount"), Mapping):
        member = info.get("memberAccount")
    if not isinstance(member, Mapping):
        return False
    return member.get("effective") is True


def _normalize_project_meta(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize project metadata dict from `project list` or `project create`."""
    meta = raw.get("projectMeta") if isinstance(raw.get("projectMeta"), Mapping) else raw
    uuid_val = str(meta.get("uuid") or meta.get("projectUuid") or "").strip()
    return {
        "project_id": uuid_val,
        "uuid": uuid_val,
        "id": meta.get("id"),
        "name": str(meta.get("name") or ""),
        "description": str(meta.get("description") or ""),
        "raw": dict(raw),
    }


def _extract_last_nonempty_line(text: str) -> str:
    """Return the last stripped non-empty line from CLI stdout."""
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _coerce_json_safe(value: Any) -> Any:
    """Recursively convert Paths and dataclasses/objects into JSON-serializable data."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _coerce_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_coerce_json_safe(v) for v in value]
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _coerce_json_safe(value.to_dict())
    return str(value)


class LibTVClient:
    """Thin composition facade over LibTVTransport, SchemaRegistry, and episode_parser."""

    def __init__(
        self,
        transport: LibTVTransport | None = None,
        registry: SchemaRegistry | None = None,
        *,
        libtv_bin: str | Path | None = None,
        libtv_dir: str | Path | None = None,
        schema_cache_dir: str | Path | None = None,
        offline_schema_dir: str | Path | None = None,
        default_timeout: float = 120.0,
        run_timeout: float = 900.0,
    ) -> None:
        base_dir = Path(libtv_dir).expanduser() if libtv_dir is not None else None
        if transport is None:
            lock_path = base_dir / "mcp_run.lock" if base_dir is not None else None
            transport = LibTVTransport(
                libtv_bin=libtv_bin,
                default_timeout_sec=default_timeout,
                run_timeout_sec=run_timeout,
                lock_path=lock_path,
            )
        self.transport: LibTVTransport = transport

        if registry is None:
            effective_cache = (
                Path(schema_cache_dir).expanduser()
                if schema_cache_dir is not None
                else (base_dir / "mcp_cache" if base_dir is not None else None)
            )
            registry = SchemaRegistry(
                transport=self.transport,
                cache_dir=effective_cache,
                offline_schema_dir=offline_schema_dir,
            )
        self.registry: SchemaRegistry = registry
        self._default_ledger_dir: Path = (
            base_dir
            if base_dir is not None
            else (
                Path(schema_cache_dir).expanduser()
                if schema_cache_dir is not None
                else default_libtv_dir()
            )
        )
        self._account_cache: dict[str, Any] | None = None
        self._upload_cache: dict[tuple[str, str, int, int], dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Account & VIP
    # ------------------------------------------------------------------
    def account_info(self, refresh: bool = False) -> dict[str, Any]:
        """Fetch and cache `libtv account info` JSON (0 credits, read-only)."""
        if refresh or self._account_cache is None:
            data, _ = self.transport.run_json(["account", "info"])
            if not isinstance(data, Mapping):
                raise CLICallError(
                    "Unexpected non-object JSON from `libtv account info`",
                    code="INVALID_RESPONSE",
                    retryable=False,
                    details={"data": data},
                )
            self._account_cache = dict(data)
        return dict(self._account_cache)

    def is_vip(self, refresh: bool = False) -> bool:
        """Strictly determine VIP status from `activeAccount.memberAccount.effective is True`."""
        info = self.account_info(refresh=refresh)
        return _is_vip_from_account_info(info)

    def _resolve_vip(
        self, is_vip: bool | None, *, allow_fallback: bool = False
    ) -> tuple[bool, list[str]]:
        """Resolve VIP boolean, ensuring 0 transport calls during offline dry-run."""
        warnings: list[str] = []
        if is_vip is not None:
            return bool(is_vip), warnings
        if self._account_cache is not None:
            return _is_vip_from_account_info(self._account_cache), warnings
        if allow_fallback and self.registry.offline_schema_dir is not None:
            warnings.append(
                "offline dry_run: skipped remote account_info (0 transport calls, assuming is_vip=False)"
            )
            return False, warnings
        try:
            return self.is_vip(refresh=False), warnings
        except (LibTVError, FileNotFoundError, OSError) as exc:
            if allow_fallback:
                warnings.append(
                    f"account_info unavailable during dry_run ({exc}); assuming is_vip=False"
                )
                return False, warnings
            raise

    # ------------------------------------------------------------------
    # Project / Canvas Management
    # ------------------------------------------------------------------
    def list_projects(
        self,
        *,
        page: int = 1,
        page_size: int = 50,
        name: str | None = None,
        team_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """List canvas projects via `libtv project list`."""
        args: list[str] = ["project", "list", "-p", str(int(page)), "-s", str(int(page_size))]
        if name:
            args.extend(["--name", name])
        if team_id is not None:
            args.extend(["--team-id", str(int(team_id))])
        data, _ = self.transport.run_json(args)
        if isinstance(data, Mapping):
            items = data.get("projectMetaList") or []
        elif isinstance(data, list):
            items = data
        else:
            items = []
        return [_normalize_project_meta(item) for item in items if isinstance(item, Mapping)]

    def create_project(
        self,
        name: str,
        *,
        description: str | None = None,
        team_id: int | None = None,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        """Create a new blank canvas project via `libtv project create`."""
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Project name must not be empty")
        args: list[str] = ["project", "create", clean_name]
        if description:
            args.extend(["-d", description])
        if team_id is not None:
            args.extend(["--team-id", str(int(team_id))])
        if folder_id is not None:
            args.extend(["--folder-id", str(int(folder_id))])
        data, _ = self.transport.run_json(args)
        if not isinstance(data, Mapping):
            raise CLICallError(
                "Unexpected response from `libtv project create`",
                code="INVALID_RESPONSE",
                retryable=False,
                details={"data": data},
            )
        normalized = _normalize_project_meta(data)
        if not normalized["project_id"]:
            raise CLICallError(
                "Missing project uuid in `libtv project create` response",
                code="MISSING_PROJECT_ID",
                retryable=False,
                details={"data": dict(data)},
            )
        return normalized

    def find_project(
        self, name: str, *, team_id: int | None = None
    ) -> dict[str, Any] | None:
        """Find a project by exact name (case-sensitive match over CLI substring filter)."""
        target = name.strip()
        if not target:
            return None
        matches = self.list_projects(name=target, page_size=100, team_id=team_id)
        for item in matches:
            if item.get("name") == target:
                return item
        return None

    def ensure_project(
        self,
        *,
        project_id: str | None = None,
        project_name: str | None = None,
        description: str | None = None,
        team_id: int | None = None,
    ) -> dict[str, Any]:
        """Reuse given project_id or find/create project by exact project_name."""
        if project_id is not None and project_id.strip():
            pid = project_id.strip()
            return {
                "project_id": pid,
                "uuid": pid,
                "name": (project_name or "").strip(),
                "reused": True,
                "raw": {},
            }
        if project_name is not None and project_name.strip():
            existing = self.find_project(project_name.strip(), team_id=team_id)
            if existing is not None:
                return {**existing, "reused": True}
            created = self.create_project(
                project_name.strip(), description=description, team_id=team_id
            )
            return {**created, "reused": False}
        raise ValueError("Either project_id or project_name must be provided")

    # ------------------------------------------------------------------
    # Model Catalog & Schema
    # ------------------------------------------------------------------
    def list_models(
        self,
        modality: str | None = None,
        *,
        refresh: bool = False,
        offline_only: bool = False,
    ) -> list[dict[str, Any]]:
        """List available models from SchemaRegistry as JSON-ready dicts."""
        entries = self.registry.list_models(
            modality=modality, refresh=refresh, offline_only=offline_only
        )
        return [entry.to_dict() for entry in entries]

    def resolve_model(
        self,
        query: str,
        modality: str | None = None,
        *,
        refresh: bool = False,
        offline_only: bool = False,
    ) -> ModelCatalogEntry:
        """Resolve a model display name, alias, or key."""
        return self.registry.resolve_model(
            query, modality=modality, refresh=refresh, offline_only=offline_only
        )

    def get_model_schema(
        self,
        query: str,
        modality: str | None = None,
        *,
        refresh: bool = False,
        summarize: bool = False,
        offline_only: bool = False,
    ) -> dict[str, Any]:
        """Fetch raw or summarized schema for a model."""
        entry, raw_schema = self.registry.get_model_schema(
            query, modality=modality, refresh=refresh, offline_only=offline_only
        )
        payload: dict[str, Any] = {"model": entry.to_dict()}
        if summarize:
            summary = summarize_model_schema(raw_schema, modality=entry.modality)
            summary["vip_required"] = bool(entry.vip_required or summary.get("vip_required"))
            payload["summary"] = summary
        else:
            payload["schema"] = raw_schema
        return payload

    # ------------------------------------------------------------------
    # Media Upload & Node Operations
    # ------------------------------------------------------------------
    def upload_media(
        self,
        project_id: str,
        file_path: str | Path,
        *,
        media_kind: str = "auto",
        node_name: str | None = None,
        x: int | None = None,
        y: int | None = None,
        cache: bool = True,
    ) -> dict[str, Any]:
        """Upload local media to a canvas project with per-project file deduplication."""
        if not project_id or not str(project_id).strip():
            raise ValueError("project_id must not be empty")
        pid = str(project_id).strip()
        path = Path(file_path)
        if not path.exists() or not path.is_file():
            raise FileNotFoundError(f"Local media file not found: {file_path}")

        resolved = path.resolve()
        norm_abs = os.path.normcase(os.path.abspath(str(resolved)))
        st = resolved.stat()
        cache_key = (pid, norm_abs, int(st.st_mtime_ns), int(st.st_size))
        kind = _infer_media_kind(resolved, media_kind)

        if cache and cache_key in self._upload_cache:
            cached_entry = dict(self._upload_cache[cache_key])
            cached_entry["cached"] = True
            return cached_entry

        label = (node_name or resolved.stem).strip() or resolved.stem
        args: list[str] = [
            "upload",
            label,
            "-p",
            pid,
            "-f",
            str(resolved),
            "-t",
            kind,
        ]
        if x is not None:
            args.extend(["--x", str(int(x))])
        if y is not None:
            args.extend(["--y", str(int(y))])

        data, _ = self.transport.run_json(args)
        if not isinstance(data, Mapping):
            raise CLICallError(
                "Unexpected response from `libtv upload`",
                code="INVALID_RESPONSE",
                retryable=False,
                details={"data": data},
            )
        node_id = _extract_node_id(data)
        record: dict[str, Any] = {
            "node_id": node_id,
            "nodeKey": node_id,
            "project_id": pid,
            "file_path": str(resolved),
            "node_name": label,
            "media_kind": str(data.get("mediaKind") or kind),
            "cdn_url": str(data.get("cdnUrl") or ""),
            "cached": False,
            "raw": dict(data),
        }
        if cache:
            self._upload_cache[cache_key] = dict(record)
        return record

    def list_nodes(
        self, project_id: str, *, group: str | None = None
    ) -> list[dict[str, Any]]:
        """List nodes in a canvas project via `libtv node list`."""
        args = ["node", "list", "-p", str(project_id)]
        if group:
            args.extend(["-g", str(group)])
        data, _ = self.transport.run_json(args)
        if isinstance(data, Mapping):
            nodes = data.get("nodes") or []
            return [dict(n) for n in nodes if isinstance(n, Mapping)]
        if isinstance(data, list):
            return [dict(n) for n in data if isinstance(n, Mapping)]
        return []

    def get_node(self, project_id: str, node_id: str) -> dict[str, Any]:
        """Inspect a single node via `libtv node <node_id> -p <project_id>`."""
        data, _ = self.transport.run_json(["node", str(node_id), "-p", str(project_id)])
        if not isinstance(data, Mapping):
            raise CLICallError(
                "Unexpected response from `libtv node <id>`",
                code="INVALID_RESPONSE",
                retryable=False,
                details={"data": data},
            )
        return dict(data)

    def clear_upload_cache(self, project_id: str | None = None) -> int:
        """Clear in-memory upload dedup cache (all projects or a single project_id)."""
        if project_id is None:
            count = len(self._upload_cache)
            self._upload_cache.clear()
            return count
        pid = str(project_id).strip()
        keys = [k for k in self._upload_cache if k[0] == pid]
        for k in keys:
            self._upload_cache.pop(k, None)
        return len(keys)

    def delete_node(self, project_id: str, node_id: str) -> dict[str, Any]:
        """Delete a node and its edges via `libtv node delete <node_id> -p <project_id>`."""
        pid = str(project_id)
        nid = str(node_id)
        res = self.transport.run_raw(
            ["node", "delete", nid, "-p", pid], check=True
        )
        stale_keys = [
            k
            for k, rec in self._upload_cache.items()
            if k[0] == pid and str(rec.get("node_id") or "") == nid
        ]
        for k in stale_keys:
            self._upload_cache.pop(k, None)
        text = res.stdout.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, Mapping):
                    return dict(parsed)
            except json.JSONDecodeError:
                pass
        return {"deleted": True, "project_id": pid, "node_id": nid, "stdout": text}

    # ------------------------------------------------------------------
    # Generation Argv & Node Creation (0-credit create, decoupled from run)
    # ------------------------------------------------------------------
    def build_generation_argv(
        self,
        *,
        project_id: str,
        node_name: str,
        node_type: str,
        prompt: str,
        validation: ValidationResult,
        left_node_ids: Sequence[str] = (),
        mixed_list_order: Sequence[str] | None = None,
        x: int | None = None,
        y: int | None = None,
        run: bool = False,
        group: str | None = None,
    ) -> list[str]:
        """Construct exact `libtv node [--x N --y N] create ...` argv."""
        argv: list[str] = ["node"]
        if x is not None:
            argv.extend(["--x", str(int(x))])
        if y is not None:
            argv.extend(["--y", str(int(y))])

        clean_name = node_name.strip() or f"{node_type}_node"
        argv.extend(["create", clean_name, "-p", str(project_id), "-t", str(node_type)])
        if group:
            argv.extend(["-g", str(group)])
        argv.extend(["--prompt", prompt])

        node_settings = validation.to_node_settings(include_model=True, include_mode_type=True)
        order_ids = (
            [str(i) for i in mixed_list_order]
            if mixed_list_order is not None
            else ([str(i) for i in left_node_ids] if validation.mode_type == "mixed2video" and left_node_ids else None)
        )
        for key, val in node_settings.items():
            if key == "mixedListOrder" and order_ids is not None:
                continue
            if val is None:
                continue
            argv.extend(["-s", f"{key}={_format_setting_value(val)}"])

        if order_ids is not None:
            compact_order = json.dumps(order_ids, ensure_ascii=False, separators=(",", ":"))
            argv.extend(["-s", f"mixedListOrder={compact_order}"])

        for nid in left_node_ids:
            argv.extend(["--left", str(nid)])

        if run:
            argv.append("--run")
        return argv

    def create_generation_node(
        self,
        *,
        project_id: str,
        node_name: str,
        node_type: str,
        prompt: str,
        model: str,
        mode_type: str | None = None,
        settings: Mapping[str, Any] | None = None,
        images: Sequence[str | Path] | None = None,
        videos: Sequence[str | Path] | None = None,
        audios: Sequence[str | Path] | None = None,
        left_node_ids: Sequence[str] = (),
        mixed_list_order: Sequence[str] | None = None,
        x: int | None = None,
        y: int | None = None,
        is_vip: bool | None = None,
        group: str | None = None,
        check_media_files: bool = True,
    ) -> dict[str, Any]:
        """Validate params dynamically and create a generation node (0 credits, no --run)."""
        resolved_vip, _ = self._resolve_vip(is_vip, allow_fallback=False)
        validation = self.registry.validate_or_raise(
            model,
            modality=node_type,
            mode_type=mode_type,
            prompt=prompt,
            settings=settings,
            images=images,
            videos=videos,
            audios=audios,
            check_media_files=check_media_files,
            is_vip=resolved_vip,
        )
        argv = self.build_generation_argv(
            project_id=project_id,
            node_name=node_name,
            node_type=node_type,
            prompt=prompt,
            validation=validation,
            left_node_ids=left_node_ids,
            mixed_list_order=mixed_list_order,
            x=x,
            y=y,
            run=False,
            group=group,
        )
        data, _ = self.transport.run_json(argv)
        if not isinstance(data, Mapping):
            raise CLICallError(
                "Unexpected response from `libtv node create`",
                code="INVALID_RESPONSE",
                retryable=False,
                details={"data": data},
            )
        node_id = _extract_node_id(data)
        return {
            "node_id": node_id,
            "nodeKey": node_id,
            "project_id": str(project_id),
            "node_name": node_name,
            "node_type": node_type,
            "argv": argv,
            "validation": validation.to_dict(),
            "raw": dict(data),
        }

    # ------------------------------------------------------------------
    # Single-Flight Execution & Watermark-Aware Download
    # ------------------------------------------------------------------
    def run_node(
        self,
        project_id: str,
        node_id: str,
        *,
        timeout: float | None = None,
        lock_timeout: float = 0.0,
    ) -> dict[str, Any]:
        """Trigger credit-consuming node generation once under SingleFlightLock (0 retries)."""
        args = ["node", str(node_id), "-p", str(project_id), "--run"]
        data, res = self.transport.run_exclusive_json(
            args,
            lock_meta={
                "op": "node_run",
                "project_id": str(project_id),
                "node_id": str(node_id),
            },
            timeout_sec=timeout,
            lock_wait_sec=lock_timeout,
        )
        payload = dict(data) if isinstance(data, Mapping) else {"raw": data}
        inner = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        task_info = inner.get("taskInfo") if isinstance(inner.get("taskInfo"), Mapping) else {}
        urls = inner.get("url") if isinstance(inner.get("url"), list) else []
        return {
            "node_id": str(node_id),
            "project_id": str(project_id),
            "task_id": payload.get("taskId") or task_info.get("taskId") or "",
            "status": payload.get("status", task_info.get("status")),
            "urls": [str(u) for u in urls],
            "elapsed_sec": res.elapsed_sec,
            "raw": payload,
        }

    def download_node(
        self,
        project_id: str,
        node_id: str,
        out_path: str | Path,
        *,
        without_ai_watermark: bool = True,
        is_vip: bool | None = None,
        min_bytes: int = 1024,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Download generated node media with strict VIP flag gating and size verification."""
        resolved_vip, _ = self._resolve_vip(is_vip, allow_fallback=False)
        target = Path(out_path)
        treat_as_dir = target.is_dir() or (not target.exists() and target.suffix == "")
        out_dir = target if treat_as_dir else target.parent
        desired_file = None if treat_as_dir else target
        out_dir.mkdir(parents=True, exist_ok=True)

        part_token = f"{os.getpid()}.{uuid.uuid4().hex[:12]}"
        staging_dir = out_dir / f".libtv_dl.part.{part_token}"
        staging_dir.mkdir(parents=True, exist_ok=True)
        temp_publish: Path | None = None

        try:
            args: list[str] = [
                "download",
                "-p",
                str(project_id),
                "-n",
                str(node_id),
                "-o",
                str(staging_dir),
            ]
            if without_ai_watermark:
                args.append("--without-ai-watermark")
            if resolved_vip is True:
                args.append("--vip")

            res: CLIResult = self.transport.run_raw(args, timeout_sec=timeout, check=True)
            stderr_warning = res.stderr.strip()
            last_line = _extract_last_nonempty_line(res.stdout).strip("\"'")
            candidate = Path(last_line) if last_line else None
            if candidate is None or not candidate.is_file():
                staged_files = [p for p in sorted(staging_dir.iterdir()) if p.is_file()] if staging_dir.is_dir() else []
                candidate = staged_files[0] if len(staged_files) == 1 else None

            if candidate is None or not candidate.exists() or not candidate.is_file():
                raise DownloadError(
                    f"libtv download did not produce a valid local file for node {node_id}",
                    code="DOWNLOAD_MISSING_FILE",
                    retryable=False,
                    stderr=res.stderr,
                    stdout=res.stdout,
                    details={
                        "out_path": str(out_path),
                        "stdout_last_line": last_line,
                        "argv": res.argv,
                    },
                )

            size_bytes = candidate.stat().st_size
            if size_bytes <= int(min_bytes):
                raise DownloadError(
                    f"Downloaded file size {size_bytes} bytes is <= min_bytes ({min_bytes}): {candidate}",
                    code="DOWNLOAD_FILE_TOO_SMALL",
                    retryable=False,
                    stderr=res.stderr,
                    stdout=res.stdout,
                    details={
                        "file_path": str(desired_file or (out_dir / candidate.name)),
                        "size_bytes": size_bytes,
                        "min_bytes": int(min_bytes),
                    },
                )

            if desired_file is not None:
                if candidate.suffix.lower() == ".zip" and desired_file.suffix.lower() != ".zip":
                    publish_dest = desired_file.with_suffix(".zip")
                else:
                    publish_dest = desired_file
            else:
                publish_dest = out_dir / candidate.name

            publish_dest.parent.mkdir(parents=True, exist_ok=True)
            temp_publish = publish_dest.with_name(f"{publish_dest.name}.part.{part_token}")
            try:
                os.replace(str(candidate), str(temp_publish))
            except OSError:
                shutil.move(str(candidate), str(temp_publish))
            os.replace(str(temp_publish), str(publish_dest))
            final_path = publish_dest
            size_bytes = final_path.stat().st_size
        finally:
            if temp_publish is not None and temp_publish.exists():
                try:
                    temp_publish.unlink()
                except OSError:
                    pass
            shutil.rmtree(staging_dir, ignore_errors=True)

        return {
            "node_id": str(node_id),
            "project_id": str(project_id),
            "file_path": str(final_path),
            "size_bytes": size_bytes,
            "without_ai_watermark": bool(without_ai_watermark),
            "vip_flag_sent": bool(resolved_vip is True),
            "stderr_warning": stderr_warning,
            "stdout_path": last_line,
        }

    # ------------------------------------------------------------------
    # High-Level Pipeline Helpers & Public Entrypoints
    # ------------------------------------------------------------------
    @staticmethod
    def _build_ordered_slots(
        *,
        images: Sequence[str | Path] | None = None,
        videos: Sequence[str | Path] | None = None,
        audios: Sequence[str | Path] | None = None,
        mixed_slots: Sequence[MixedSlot | Mapping[str, Any] | str | Path] | None = None,
    ) -> tuple[list[dict[str, Any]], list[str | Path], list[str | Path], list[str | Path]]:
        """Normalize ordered mixed slots and modality-specific file lists."""
        ordered: list[dict[str, Any]] = []
        img_list: list[str | Path] = list(images or [])
        vid_list: list[str | Path] = list(videos or [])
        aud_list: list[str | Path] = list(audios or [])

        if mixed_slots is not None:
            derived_imgs: list[str | Path] = []
            derived_vids: list[str | Path] = []
            derived_auds: list[str | Path] = []
            for idx, item in enumerate(mixed_slots, start=1):
                if isinstance(item, MixedSlot):
                    fpath = item.file_path
                    kind = _infer_media_kind(Path(fpath), item.media_kind or "auto")
                    label = item.label or Path(fpath).stem
                    slot_tag = item.slot_tag or f"{{{{Mixed {idx}}}}}"
                    extra = {"slot_type": item.slot_type, "char_id": item.char_id, "shot_no": item.shot_no}
                elif isinstance(item, Mapping):
                    fpath = str(item.get("file_path") or item.get("path") or "")
                    kind = _infer_media_kind(Path(fpath), str(item.get("media_kind") or "auto"))
                    label = str(item.get("label") or Path(fpath).stem)
                    slot_tag = str(item.get("slot_tag") or f"{{{{Mixed {idx}}}}}")
                    extra = {k: v for k, v in item.items() if k not in {"file_path", "path", "media_kind", "label", "slot_tag", "index"}}
                else:
                    fpath = str(item)
                    kind = _infer_media_kind(Path(fpath), "auto")
                    label = Path(fpath).stem
                    slot_tag = f"{{{{Mixed {idx}}}}}"
                    extra = {}
                ordered.append(
                    {
                        "index": idx,
                        "slot_tag": slot_tag,
                        "media_kind": kind,
                        "file_path": str(fpath),
                        "filename": Path(fpath).name,
                        "label": label,
                        **extra,
                    }
                )
                if kind == "image":
                    derived_imgs.append(fpath)
                elif kind == "video":
                    derived_vids.append(fpath)
                elif kind == "audio":
                    derived_auds.append(fpath)
            if not img_list:
                img_list = derived_imgs
            if not vid_list:
                vid_list = derived_vids
            if not aud_list:
                aud_list = derived_auds
            return ordered, img_list, vid_list, aud_list

        idx = 1
        for kind, seq in (("image", img_list), ("video", vid_list), ("audio", aud_list)):
            for p in seq:
                path_obj = Path(p)
                ordered.append(
                    {
                        "index": idx,
                        "slot_tag": f"{{{{Mixed {idx}}}}}",
                        "media_kind": kind,
                        "file_path": str(p),
                        "filename": path_obj.name,
                        "label": path_obj.stem,
                    }
                )
                idx += 1
        return ordered, img_list, vid_list, aud_list

    def _run_generation_pipeline(
        self,
        *,
        modality: str,
        node_type: str,
        prompt: str,
        model: str,
        mode_type: str | None,
        settings: Mapping[str, Any] | None,
        ordered_slots: list[dict[str, Any]],
        images: Sequence[str | Path],
        videos: Sequence[str | Path],
        audios: Sequence[str | Path],
        project_id: str | None,
        project_name: str | None,
        node_name: str | None,
        x: int | None,
        y: int | None,
        out_file: str | Path | None,
        without_ai_watermark: bool,
        dry_run: bool,
        stage_only: bool,
        is_vip: bool | None,
        timeout: float | None,
        force_mixed_order: bool = False,
        extra_warnings: Sequence[str] = (),
        shortcut_aspect: str | None = None,
        manifest_explicit_aspect: str | None = None,
        project_preference: ProjectPreference | str | None = None,
        plan_duration: int = 0,
        segment_id: str | None = None,
        ledger_path: str | Path | None = None,
        ledger_base_dir: str | Path | None = None,
        force: bool = False,
        resume_legacy: bool = False,
        video_dim_prober: VideoDimProber | None = None,
        pre_submit_hook: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Shared pipeline for dry-run preview, staged node creation, and billing-safe execution."""
        resolved_vip, vip_warnings = self._resolve_vip(is_vip, allow_fallback=dry_run)
        offline_strict = bool(dry_run and self.registry.offline_schema_dir is not None)

        # Resolve model schema & canonical request (aspect priority + Fail-Fast ratio + fingerprint)
        entry, raw_schema = self.registry.get_model_schema(
            model, modality=modality, offline_only=offline_strict
        )
        summary = summarize_model_schema(raw_schema, modality=modality)
        resolved_mode_key = (
            normalize_mode_type(
                mode_type,
                raw_schema,
                modality=modality,
                image_count=len(images),
                video_count=len(videos),
                audio_count=len(audios),
            )
            or mode_type
            or ("mixed2video" if modality == "video" else "text2image")
        )
        mode_props_map = {
            str(item.get("prop")): item
            for item in summary.get("settings_by_mode", {}).get(resolved_mode_key, [])
            if isinstance(item, Mapping) and item.get("prop")
        }

        resolved_req: ResolvedGenerationRequest = resolve_generation_request(
            model_key=entry.model_key,
            model_display_name=entry.display_name,
            modality=modality,
            mode_type=resolved_mode_key,
            mode_props_map=mode_props_map,
            prompt=prompt,
            ordered_slots=ordered_slots,
            explicit_settings=settings,
            shortcut_aspect=shortcut_aspect,
            manifest_explicit_aspect=manifest_explicit_aspect,
            project_preference=project_preference,
            plan_duration=plan_duration,
        )

        validation = self.registry.validate_or_raise(
            entry.display_name,
            modality=modality,
            mode_type=resolved_mode_key,
            prompt=prompt,
            settings=resolved_req.effective_settings,
            images=images or None,
            videos=videos or None,
            audios=audios or None,
            check_media_files=True,
            is_vip=resolved_vip,
            offline_only=offline_strict,
        )
        # Recompute canonical fingerprint AFTER schema normalization (P1-02: 720p==720P, defaults unified)
        resolved_req = finalize_resolved_fingerprint(resolved_req, validation.cli_settings)

        aspect_tag = (
            re.sub(r"[^A-Za-z0-9]+", "x", resolved_req.aspect_resolution.aspect_ratio or "ratio").strip("x")
            or "ratio"
        )
        if isinstance(node_name, str) and node_name.strip():
            effective_name = node_name.strip()
        elif segment_id and segment_id.strip():
            effective_name = f"{segment_id.strip()}_{validation.model_key}_{aspect_tag}_{resolved_req.request_fingerprint[:6]}"
        else:
            effective_name = f"{node_type}_{validation.model_key}_{aspect_tag}_{resolved_req.request_fingerprint[:8]}"
        effective_segment_id = (
            segment_id.strip()
            if isinstance(segment_id, str) and segment_id.strip()
            else (
                node_name.strip()
                if isinstance(node_name, str) and node_name.strip()
                else f"{node_type}_{validation.model_key}"
            )
        )
        use_mixed_order = bool(
            ordered_slots
            and (
                validation.mode_type == "mixed2video"
                or (force_mixed_order and validation.mode_type == "videoEdit2video")
            )
        )
        all_warnings = [*vip_warnings, *resolved_req.warnings, *validation.warnings, *extra_warnings]

        raw_out_file: Path | None = Path(out_file) if out_file is not None else None
        prober_fn: VideoDimProber = video_dim_prober or default_video_dim_prober

        if dry_run:
            preview_out_file: Path | None = raw_out_file
            if raw_out_file is not None:
                cand_ledger = resolve_default_ledger_path(
                    explicit_ledger=ledger_path,
                    out_file=raw_out_file,
                    episode_dir=ledger_base_dir,
                    fallback_dir=self._default_ledger_dir,
                )
                preview_ledger = SubmissionLedger(cand_ledger)
                if preview_ledger.summarize()["exists"] or raw_out_file.is_file():
                    preview_out_file = resolve_isolated_out_file(
                        raw_out_file,
                        segment_id=effective_segment_id,
                        effective_aspect=resolved_req.aspect_resolution.aspect_ratio,
                        request_fingerprint=resolved_req.request_fingerprint,
                        ledger=preview_ledger,
                        video_dim_prober=video_dim_prober,
                    )
            preview_pid = (project_id or "<project_id>").strip()
            placeholder_ids = [
                f"<slot:{s['index']}:{s['filename']}>" for s in ordered_slots
            ]
            argv_preview = self.build_generation_argv(
                project_id=preview_pid,
                node_name=effective_name,
                node_type=node_type,
                prompt=prompt,
                validation=validation,
                left_node_ids=placeholder_ids,
                mixed_list_order=(placeholder_ids if use_mixed_order else None),
                x=x,
                y=y,
                run=False,
            )
            return _coerce_json_safe(
                {
                    "status": "dry_run",
                    "modality": modality,
                    "node_type": node_type,
                    "model": validation.model_display_name,
                    "model_key": validation.model_key,
                    "mode_type": validation.mode_type,
                    "project_id": project_id,
                    "project_name": project_name,
                    "node_name": effective_name,
                    "prompt": prompt,
                    "slots": ordered_slots,
                    "effective_settings": resolved_req.effective_settings,
                    "effective_aspect": resolved_req.aspect_resolution.aspect_ratio,
                    "aspect_resolution": resolved_req.aspect_resolution.to_dict(),
                    "request_fingerprint": resolved_req.request_fingerprint,
                    "out_file": str(preview_out_file) if preview_out_file is not None else None,
                    "validation": validation.to_dict(),
                    "argv_preview": argv_preview,
                    "warnings": all_warnings,
                }
            )

        # UNIFIED WAL LEDGER & LOCK: hold ledger-scoped SingleFlightLock across BOTH `stage_only` and `live`
        # critical sections (output-path isolation -> reconcile -> [upload + create] -> WAL/staged/submitted)
        # so CLI & MCP share one lock, `stage_only` never masks unresolved paid records (P0-01/P0-02),
        # and concurrent heterogeneous-aspect calls never pick the same output path (P1-06).
        effective_ledger_path = resolve_default_ledger_path(
            explicit_ledger=ledger_path,
            out_file=raw_out_file,
            episode_dir=ledger_base_dir,
            fallback_dir=self._default_ledger_dir,
        )
        ledger = SubmissionLedger(effective_ledger_path)
        submit_lock = SingleFlightLock(lock_path=resolve_ledger_lock_path(ledger.path))

        def _dl_for_reconcile(r_pid: str, r_nid: str, target_p: Path) -> Mapping[str, Any]:
            return self.download_node(
                r_pid,
                r_nid,
                target_p,
                without_ai_watermark=without_ai_watermark,
                is_vip=resolved_vip,
                timeout=timeout,
            )

        effective_out_file: Path | None = raw_out_file
        with submit_lock.acquire(
            meta={
                "op": "stage_only_critical_section" if stage_only else "submission_critical_section",
                "segment_id": effective_segment_id,
                "request_fingerprint": resolved_req.request_fingerprint,
            },
            wait_sec=0.0,
        ):
            if raw_out_file is not None:
                effective_out_file = resolve_isolated_out_file(
                    raw_out_file,
                    segment_id=effective_segment_id,
                    effective_aspect=resolved_req.aspect_resolution.aspect_ratio,
                    request_fingerprint=resolved_req.request_fingerprint,
                    ledger=ledger,
                    video_dim_prober=prober_fn,
                )

            reconcile = reconcile_before_submit(
                ledger=ledger,
                segment_id=effective_segment_id,
                resolved=resolved_req,
                out_file=effective_out_file or Path(f"{effective_segment_id}.mp4"),
                get_node_fn=self.get_node,
                download_node_fn=_dl_for_reconcile if effective_out_file is not None else None,
                force=force,
                resume_legacy=resume_legacy,
                stage_only=stage_only,
                video_dim_prober=prober_fn,
            )
            if reconcile["action"] == "skip_completed":
                prev_rec = reconcile.get("record") or {}
                return _coerce_json_safe(
                    {
                        "status": "skipped",
                        "reason": reconcile.get("reason"),
                        "modality": modality,
                        "node_type": node_type,
                        "model": validation.model_display_name,
                        "model_key": validation.model_key,
                        "mode_type": validation.mode_type,
                        "project_id": prev_rec.get("project_id") or project_id,
                        "node_id": prev_rec.get("node_id"),
                        "task_id": prev_rec.get("task_id"),
                        "node_name": effective_name,
                        "effective_aspect": resolved_req.aspect_resolution.aspect_ratio,
                        "aspect_resolution": resolved_req.aspect_resolution.to_dict(),
                        "request_fingerprint": resolved_req.request_fingerprint,
                        "out_file": reconcile.get("out_file"),
                        "size_bytes": reconcile.get("size_bytes", 0),
                        "ledger_path": str(ledger.path),
                        "reconciliation": reconcile,
                        "warnings": all_warnings,
                    }
                )
            if reconcile["action"] == "reconciled_downloaded":
                rec = reconcile.get("record") or {}
                return _coerce_json_safe(
                    {
                        "status": "completed",
                        "reason": reconcile.get("reason"),
                        "modality": modality,
                        "node_type": node_type,
                        "model": validation.model_display_name,
                        "model_key": validation.model_key,
                        "mode_type": validation.mode_type,
                        "project_id": rec.get("project_id"),
                        "node_id": rec.get("node_id"),
                        "task_id": rec.get("task_id"),
                        "node_name": effective_name,
                        "effective_aspect": resolved_req.aspect_resolution.aspect_ratio,
                        "aspect_resolution": resolved_req.aspect_resolution.to_dict(),
                        "request_fingerprint": resolved_req.request_fingerprint,
                        "out_file": reconcile.get("out_file"),
                        "ledger_path": str(ledger.path),
                        "download": reconcile.get("download"),
                        "reconciliation": reconcile,
                        "warnings": all_warnings,
                    }
                )

            if stage_only:
                if reconcile["action"] == "resume_staged":
                    pid = str(reconcile["project_id"])
                    vnode_id = str(reconcile["node_id"])
                    proj = {"project_id": pid, "uuid": pid, "name": project_name or "", "reused": True}
                    return _coerce_json_safe(
                        {
                            "status": "staged",
                            "reused_staged_node": True,
                            "modality": modality,
                            "node_type": node_type,
                            "model": validation.model_display_name,
                            "model_key": validation.model_key,
                            "mode_type": validation.mode_type,
                            "project": proj,
                            "project_id": pid,
                            "node_id": vnode_id,
                            "node_name": effective_name,
                            "prompt": prompt,
                            "slots": ordered_slots,
                            "uploads": [],
                            "left_node_ids": [],
                            "argv": [],
                            "effective_settings": resolved_req.effective_settings,
                            "effective_aspect": resolved_req.aspect_resolution.aspect_ratio,
                            "aspect_resolution": resolved_req.aspect_resolution.to_dict(),
                            "request_fingerprint": resolved_req.request_fingerprint,
                            "out_file": str(effective_out_file) if effective_out_file is not None else None,
                            "ledger_path": str(ledger.path),
                            "validation": validation.to_dict(),
                            "reconciliation": reconcile,
                            "warnings": all_warnings,
                        }
                    )

                proj = self.ensure_project(project_id=project_id, project_name=project_name)
                pid = proj["project_id"]
                uploads: list[dict[str, Any]] = []
                left_ids: list[str] = []
                for idx, slot in enumerate(ordered_slots):
                    up = self.upload_media(
                        pid,
                        slot["file_path"],
                        media_kind=slot["media_kind"],
                        node_name=slot.get("label") or None,
                        x=0,
                        y=idx * 320,
                        cache=True,
                    )
                    uploads.append(up)
                    left_ids.append(up["node_id"])

                argv = self.build_generation_argv(
                    project_id=pid,
                    node_name=effective_name,
                    node_type=node_type,
                    prompt=prompt,
                    validation=validation,
                    left_node_ids=left_ids,
                    mixed_list_order=(left_ids if use_mixed_order else None),
                    x=x,
                    y=y,
                    run=False,
                )
                created_raw_stage, _ = self.transport.run_json(argv)
                if not isinstance(created_raw_stage, Mapping):
                    raise CLICallError(
                        "Unexpected response from `libtv node create`",
                        code="INVALID_RESPONSE",
                        retryable=False,
                        details={"data": created_raw_stage},
                    )
                vnode_id = _extract_node_id(created_raw_stage)
                ledger.append({
                    "segment_id": effective_segment_id,
                    "request_fingerprint": resolved_req.request_fingerprint,
                    "effective_aspect": resolved_req.aspect_resolution.aspect_ratio,
                    "exec_mode": "stage_only",
                    "status": "staged",
                    "forced": bool(force),
                    "model": validation.model_display_name,
                    "mode_type": validation.mode_type,
                    "project_id": pid,
                    "node_id": vnode_id,
                    "out_file": str(effective_out_file) if effective_out_file is not None else "",
                    "size_bytes": 0,
                    "warnings": all_warnings,
                })
                return _coerce_json_safe(
                    {
                        "status": "staged",
                        "reused_staged_node": False,
                        "modality": modality,
                        "node_type": node_type,
                        "model": validation.model_display_name,
                        "model_key": validation.model_key,
                        "mode_type": validation.mode_type,
                        "project": proj,
                        "project_id": pid,
                        "node_id": vnode_id,
                        "node_name": effective_name,
                        "prompt": prompt,
                        "slots": ordered_slots,
                        "uploads": uploads,
                        "left_node_ids": left_ids,
                        "argv": argv,
                        "effective_settings": resolved_req.effective_settings,
                        "effective_aspect": resolved_req.aspect_resolution.aspect_ratio,
                        "aspect_resolution": resolved_req.aspect_resolution.to_dict(),
                        "request_fingerprint": resolved_req.request_fingerprint,
                        "out_file": str(effective_out_file) if effective_out_file is not None else None,
                        "ledger_path": str(ledger.path),
                        "validation": validation.to_dict(),
                        "created_node": dict(created_raw_stage),
                        "warnings": all_warnings,
                    }
                )

            uploads = []
            left_ids = []
            argv: list[str] = []
            created_raw: Mapping[str, Any] = {}
            reused_staged = False
            if reconcile["action"] == "resume_staged":
                reused_staged = True
                pid = str(reconcile["project_id"])
                vnode_id = str(reconcile["node_id"])
                proj = {"project_id": pid, "uuid": pid, "name": project_name or "", "reused": True}
            else:
                proj = self.ensure_project(project_id=project_id, project_name=project_name)
                pid = proj["project_id"]
                for idx, slot in enumerate(ordered_slots):
                    up = self.upload_media(
                        pid,
                        slot["file_path"],
                        media_kind=slot["media_kind"],
                        node_name=slot.get("label") or None,
                        x=0,
                        y=idx * 320,
                        cache=True,
                    )
                    uploads.append(up)
                    left_ids.append(up["node_id"])

                argv = self.build_generation_argv(
                    project_id=pid,
                    node_name=effective_name,
                    node_type=node_type,
                    prompt=prompt,
                    validation=validation,
                    left_node_ids=left_ids,
                    mixed_list_order=(left_ids if use_mixed_order else None),
                    x=x,
                    y=y,
                    run=False,
                )
                created_raw_obj, _ = self.transport.run_json(argv)
                if not isinstance(created_raw_obj, Mapping):
                    raise CLICallError(
                        "Unexpected response from `libtv node create`",
                        code="INVALID_RESPONSE",
                        retryable=False,
                        details={"data": created_raw_obj},
                    )
                created_raw = created_raw_obj
                vnode_id = _extract_node_id(created_raw)

            base_result: dict[str, Any] = {
                "status": "completed",
                "modality": modality,
                "node_type": node_type,
                "model": validation.model_display_name,
                "model_key": validation.model_key,
                "mode_type": validation.mode_type,
                "project": proj,
                "project_id": pid,
                "node_id": vnode_id,
                "reused_staged_node": reused_staged,
                "node_name": effective_name,
                "prompt": prompt,
                "slots": ordered_slots,
                "uploads": uploads,
                "left_node_ids": left_ids,
                "argv": argv,
                "effective_settings": resolved_req.effective_settings,
                "effective_aspect": resolved_req.aspect_resolution.aspect_ratio,
                "aspect_resolution": resolved_req.aspect_resolution.to_dict(),
                "request_fingerprint": resolved_req.request_fingerprint,
                "out_file": str(effective_out_file) if effective_out_file is not None else None,
                "ledger_path": str(ledger.path),
                "validation": validation.to_dict(),
                "created_node": dict(created_raw),
                "warnings": all_warnings,
            }

            # PRE-SUBMIT WRITE-AHEAD PERSISTENCE strictly BEFORE credit-consuming `run_node`
            pre_rec: dict[str, Any] = {
                "segment_id": effective_segment_id,
                "request_fingerprint": resolved_req.request_fingerprint,
                "effective_aspect": resolved_req.aspect_resolution.aspect_ratio,
                "exec_mode": "live",
                "status": "pre_submit",
                "model": validation.model_display_name,
                "mode_type": validation.mode_type,
                "project_id": pid,
                "node_id": vnode_id,
                "task_id": None,
                "out_file": str(effective_out_file) if effective_out_file is not None else "",
                "size_bytes": 0,
                "warnings": all_warnings,
            }
            pre_rec = ledger.append(pre_rec)
            if pre_submit_hook is not None:
                pre_submit_hook(pre_rec)

            try:
                run_res = self.run_node(pid, vnode_id, timeout=timeout)
            except Exception as exc:
                err_code = exc.code if isinstance(exc, LibTVError) else type(exc).__name__
                cli_code = exc.cli_code if isinstance(exc, LibTVError) else None
                fail_status = (
                    "failed"
                    if isinstance(exc, (InsufficientCreditsError, SingleFlightLockError))
                    else "submitted_unknown"
                )
                ledger.append({
                    "segment_id": effective_segment_id,
                    "request_fingerprint": resolved_req.request_fingerprint,
                    "effective_aspect": resolved_req.aspect_resolution.aspect_ratio,
                    "exec_mode": "live",
                    "status": fail_status,
                    "model": validation.model_display_name,
                    "mode_type": validation.mode_type,
                    "project_id": pid,
                    "node_id": vnode_id,
                    "task_id": None,
                    "out_file": str(effective_out_file) if effective_out_file is not None else "",
                    "size_bytes": 0,
                    "error_code": err_code,
                    "cli_code": cli_code,
                    "retryable": False,
                    "message": str(exc),
                })
                if isinstance(exc, LibTVError):
                    exc.details.setdefault("project_id", pid)
                    exc.details.setdefault("node_id", vnode_id)
                    exc.details.setdefault("request_fingerprint", resolved_req.request_fingerprint)
                    exc.details.setdefault("ledger_status", fail_status)
                raise

            task_id = str(run_res.get("task_id") or "")
            base_result["run"] = run_res
            base_result["task_id"] = task_id
            ledger.append({
                "segment_id": effective_segment_id,
                "request_fingerprint": resolved_req.request_fingerprint,
                "effective_aspect": resolved_req.aspect_resolution.aspect_ratio,
                "exec_mode": "live",
                "status": "submitted",
                "model": validation.model_display_name,
                "mode_type": validation.mode_type,
                "project_id": pid,
                "node_id": vnode_id,
                "task_id": task_id or None,
                "out_file": str(effective_out_file) if effective_out_file is not None else "",
                "size_bytes": 0,
                "warnings": all_warnings,
            })

        # Download outside submission lock (already persisted as 'submitted')
        dl_size = 0
        if effective_out_file is not None:
            dl_info = self.download_node(
                pid,
                vnode_id,
                effective_out_file,
                without_ai_watermark=without_ai_watermark,
                is_vip=resolved_vip,
                timeout=timeout,
            )
            base_result["download"] = dl_info
            dl_size = int(dl_info.get("size_bytes") or 0)
        else:
            base_result["download"] = None

        ledger.append({
            "segment_id": effective_segment_id,
            "request_fingerprint": resolved_req.request_fingerprint,
            "effective_aspect": resolved_req.aspect_resolution.aspect_ratio,
            "exec_mode": "live",
            "status": "completed",
            "model": validation.model_display_name,
            "mode_type": validation.mode_type,
            "project_id": pid,
            "node_id": vnode_id,
            "task_id": task_id or None,
            "out_file": str(effective_out_file) if effective_out_file is not None else "",
            "size_bytes": dl_size,
            "warnings": all_warnings,
        })
        return _coerce_json_safe(base_result)

    def generate_video(
        self,
        prompt: str,
        *,
        model: str = _DEFAULT_VIDEO_MODEL,
        mode_type: str | None = None,
        settings: Mapping[str, Any] | None = None,
        shortcut_aspect: str | None = None,
        project_preference: ProjectPreference | str | None = None,
        images: Sequence[str | Path] | None = None,
        audios: Sequence[str | Path] | None = None,
        videos: Sequence[str | Path] | None = None,
        mixed_slots: Sequence[MixedSlot | Mapping[str, Any] | str | Path] | None = None,
        project_id: str | None = None,
        project_name: str | None = None,
        node_name: str | None = None,
        x: int | None = None,
        y: int | None = None,
        out_file: str | Path | None = None,
        without_ai_watermark: bool = True,
        dry_run: bool = False,
        stage_only: bool = False,
        is_vip: bool | None = None,
        timeout: float | None = None,
        segment_id: str | None = None,
        ledger_path: str | Path | None = None,
        ledger_base_dir: str | Path | None = None,
        force: bool = False,
        resume_legacy: bool = False,
        video_dim_prober: VideoDimProber | None = None,
        pre_submit_hook: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Validate, optionally stage or run, and optionally download a video node."""
        ordered_slots, imgs, vids, auds = self._build_ordered_slots(
            images=images,
            videos=videos,
            audios=audios,
            mixed_slots=mixed_slots,
        )
        return self._run_generation_pipeline(
            modality="video",
            node_type="video",
            prompt=prompt,
            model=model,
            mode_type=mode_type,
            settings=settings,
            ordered_slots=ordered_slots,
            images=imgs,
            videos=vids,
            audios=auds,
            project_id=project_id,
            project_name=project_name,
            node_name=node_name,
            x=x,
            y=y,
            out_file=out_file,
            without_ai_watermark=without_ai_watermark,
            dry_run=dry_run,
            stage_only=stage_only,
            is_vip=is_vip,
            timeout=timeout,
            force_mixed_order=(mixed_slots is not None),
            shortcut_aspect=shortcut_aspect,
            project_preference=project_preference,
            segment_id=segment_id,
            ledger_path=ledger_path,
            ledger_base_dir=ledger_base_dir,
            force=force,
            resume_legacy=resume_legacy,
            video_dim_prober=video_dim_prober,
            pre_submit_hook=pre_submit_hook,
        )

    def generate_image(
        self,
        prompt: str,
        *,
        model: str = _DEFAULT_IMAGE_MODEL,
        mode_type: str | None = None,
        settings: Mapping[str, Any] | None = None,
        shortcut_aspect: str | None = None,
        project_preference: ProjectPreference | str | None = None,
        images: Sequence[str | Path] | None = None,
        project_id: str | None = None,
        project_name: str | None = None,
        node_name: str | None = None,
        x: int | None = None,
        y: int | None = None,
        out_file: str | Path | None = None,
        without_ai_watermark: bool = True,
        dry_run: bool = False,
        stage_only: bool = False,
        is_vip: bool | None = None,
        timeout: float | None = None,
        segment_id: str | None = None,
        ledger_path: str | Path | None = None,
        ledger_base_dir: str | Path | None = None,
        force: bool = False,
        resume_legacy: bool = False,
        video_dim_prober: VideoDimProber | None = None,
        pre_submit_hook: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Validate, optionally stage or run, and optionally download an image node."""
        ordered_slots, imgs, vids, auds = self._build_ordered_slots(images=images)
        return self._run_generation_pipeline(
            modality="image",
            node_type="image",
            prompt=prompt,
            model=model,
            mode_type=mode_type,
            settings=settings,
            shortcut_aspect=shortcut_aspect,
            project_preference=project_preference,
            ordered_slots=ordered_slots,
            images=imgs,
            videos=vids,
            audios=auds,
            project_id=project_id,
            project_name=project_name,
            node_name=node_name,
            x=x,
            y=y,
            out_file=out_file,
            without_ai_watermark=without_ai_watermark,
            dry_run=dry_run,
            stage_only=stage_only,
            is_vip=is_vip,
            timeout=timeout,
            segment_id=segment_id,
            ledger_path=ledger_path,
            ledger_base_dir=ledger_base_dir,
            force=force,
            resume_legacy=resume_legacy,
            video_dim_prober=video_dim_prober,
            pre_submit_hook=pre_submit_hook,
        )

    # ------------------------------------------------------------------
    # Episode Discovery & Segment Generation
    # ------------------------------------------------------------------
    def parse_episode(
        self, episode_dir: str | Path, *, include_pending: bool = False
    ) -> dict[str, Any]:
        """Parse an episode directory into a JSON-ready bundle summary."""
        bundle = parse_episode(episode_dir)
        data = bundle.to_dict()
        if not include_pending:
            data["runnable_segments"] = [
                seg.to_dict() for seg in bundle.get_runnable_segments(include_pending=False)
            ]
        return _coerce_json_safe(data)

    def parse_v47_episode(
        self,
        *,
        delivery_manifest: str | Path | None = None,
        project_root: str | Path | None = None,
        episode: str | None = None,
        channel: str = "seedance",
        include_pending: bool = False,
    ) -> dict[str, Any]:
        """Parse a V4.7 P3 delivery manifest into a JSON-ready bundle summary."""
        manifest_path, work_dir = resolve_v47_paths(
            delivery_manifest=delivery_manifest,
            project_root=project_root,
            episode=episode,
        )
        bundle = parse_v47_delivery_manifest(
            manifest_path, channel=channel, include_pending=include_pending
        )
        data = bundle.to_dict()
        data["source"] = "v47_delivery_manifest"
        data["delivery_manifest"] = str(manifest_path)
        data["work_dir"] = str(work_dir)
        data["channel"] = channel
        if not include_pending:
            data["runnable_segments"] = [
                seg.to_dict() for seg in bundle.get_runnable_segments(include_pending=False)
            ]
        return _coerce_json_safe(data)

    def list_episode_segments(
        self, episode_dir: str | Path, *, include_pending: bool = False
    ) -> list[dict[str, Any]]:
        """List parsed episode segments (optionally including pending ones)."""
        return _coerce_json_safe(
            list_episode_segments(episode_dir, include_pending=include_pending)
        )

    def generate_episode_segment(
        self,
        episode_dir: str | Path | None,
        segment_id: str | int,
        *,
        delivery_manifest: str | Path | None = None,
        project_root: str | Path | None = None,
        episode: str | None = None,
        channel: str = "seedance",
        model: str = _DEFAULT_VIDEO_MODEL,
        mode_type: str | None = "mixed2video",
        settings: Mapping[str, Any] | None = None,
        shortcut_aspect: str | None = None,
        project_preference: ProjectPreference | str | None = None,
        project_id: str | None = None,
        project_name: str | None = None,
        node_name: str | None = None,
        include_pending: bool = False,
        x: int | None = None,
        y: int | None = None,
        out_file: str | Path | None = None,
        without_ai_watermark: bool = True,
        dry_run: bool = False,
        stage_only: bool = False,
        is_vip: bool | None = None,
        timeout: float | None = None,
        ledger_path: str | Path | None = None,
        force: bool = False,
        resume_legacy: bool = False,
        video_dim_prober: VideoDimProber | None = None,
        pre_submit_hook: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Parse an episode segment (standard dir or V4.7 P3 manifest) and run/stage/dry-run."""
        has_ep_dir = episode_dir is not None and str(episode_dir).strip() != ""
        has_v47 = any(
            v is not None and str(v).strip() != ""
            for v in (delivery_manifest, project_root, episode)
        )
        if has_ep_dir and has_v47:
            raise ValueError(
                "Cannot combine 'episode_dir' with V4.7 parameters ('delivery_manifest'/'project_root'/'episode')."
            )
        if not has_ep_dir and not has_v47:
            raise ValueError(
                "Provide either 'episode_dir' or V4.7 ('delivery_manifest' / 'project_root'+'episode')."
            )

        v47_manifest_path: Path | None = None
        resolved_ep_dir: Path
        if has_v47:
            v47_manifest_path, resolved_ep_dir = resolve_v47_paths(
                delivery_manifest=delivery_manifest,
                project_root=project_root,
                episode=episode,
            )
            plan: EpisodeSegmentPlan = get_v47_segment_plan(
                v47_manifest_path,
                segment_id,
                channel=channel,
                include_pending=include_pending,
            )
        else:
            assert episode_dir is not None
            resolved_ep_dir = Path(episode_dir)
            plan = get_segment_plan(
                resolved_ep_dir, segment_id, include_pending=include_pending
            )
        ordered_slots, imgs, vids, auds = self._build_ordered_slots(
            mixed_slots=plan.mixed_slots
        )
        offline_strict = bool(dry_run and self.registry.offline_schema_dir is not None)
        entry, raw_schema = self.registry.get_model_schema(
            model, modality="video", offline_only=offline_strict
        )
        mode_key = (
            normalize_mode_type(
                mode_type,
                raw_schema,
                modality="video",
                image_count=len(imgs),
                video_count=len(vids),
                audio_count=len(auds),
            )
            or "mixed2video"
        )

        # Distinguish explicit manifest ratio (None vs explicit '16:9') and ProjectPreference
        gs = plan.global_settings_raw or {}
        if gs.get("source") == "v47_delivery_manifest":
            raw_manifest_exp = gs.get("explicit_aspect") or ""
            manifest_explicit_aspect = normalize_aspect_ratio(raw_manifest_exp, allow_auto=True) if raw_manifest_exp else None
        else:
            manifest_explicit_aspect = normalize_aspect_ratio(plan.visual_style, allow_auto=True)

        eff_project_pref: ProjectPreference | str | None = project_preference
        if eff_project_pref is None:
            pr_path = gs.get("project_root") or project_root
            wd_path = gs.get("work_dir") or resolved_ep_dir
            eff_project_pref = detect_project_preference(pr_path, wd_path)

        extra_warnings = list(plan.warnings)
        # Defer deterministic aspect/fingerprint suffixing to _run_generation_pipeline when node_name is None (P1-05)
        effective_name = node_name
        if plan.missing_assets:
            extra_warnings.append(
                f"missing_assets={json.dumps(plan.missing_assets, ensure_ascii=False)}"
            )

        result = self._run_generation_pipeline(
            modality="video",
            node_type="video",
            prompt=plan.rendered_prompt,
            model=entry.display_name,
            mode_type=mode_key,
            settings=settings,
            ordered_slots=ordered_slots,
            images=imgs,
            videos=vids,
            audios=auds,
            project_id=project_id,
            project_name=project_name,
            node_name=effective_name,
            x=x,
            y=y,
            out_file=out_file,
            without_ai_watermark=without_ai_watermark,
            dry_run=dry_run,
            stage_only=stage_only,
            is_vip=is_vip,
            timeout=timeout,
            force_mixed_order=(mode_key == "mixed2video"),
            extra_warnings=extra_warnings,
            shortcut_aspect=shortcut_aspect,
            manifest_explicit_aspect=manifest_explicit_aspect,
            project_preference=eff_project_pref,
            plan_duration=plan.duration,
            segment_id=plan.segment_id,
            ledger_path=ledger_path,
            ledger_base_dir=resolved_ep_dir,
            force=force,
            resume_legacy=resume_legacy,
            video_dim_prober=video_dim_prober,
            pre_submit_hook=pre_submit_hook,
        )
        ep_meta: dict[str, Any] = {
            "source": "v47_delivery_manifest" if v47_manifest_path else "episode_dir",
            "episode_dir": str(resolved_ep_dir),
            "segment_id": plan.segment_id,
            "segment_no": plan.segment_no,
            "title": plan.title,
            "duration": plan.duration,
            "is_pending": plan.is_pending,
            "pending_reason": plan.pending_reason,
            "missing_assets": plan.missing_assets,
        }
        if v47_manifest_path is not None:
            ep_meta["delivery_manifest"] = str(v47_manifest_path)
            ep_meta["channel"] = channel
        result["episode"] = _coerce_json_safe(ep_meta)
        return _coerce_json_safe(result)


__all__ = ["LibTVClient"]
