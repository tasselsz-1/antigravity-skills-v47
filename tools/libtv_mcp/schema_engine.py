"""Dynamic schema registry, parameter normalizer, and media validator for LibTV."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import time
from typing import Any, Mapping, Sequence
import wave

from .cli_transport import LibTVTransport, default_libtv_dir
from .errors import CLICallError, LibTVError, SchemaValidationError


_MODALITY_ALIASES: dict[str, str] = {
    "v": "video",
    "vid": "video",
    "video": "video",
    "i": "image",
    "img": "image",
    "image": "image",
}

_MODE_TYPE_ALIASES: dict[str, str] = {
    "t2v": "text2video",
    "text2video": "text2video",
    "text": "text2video",
    "i2v": "singleImage2video",
    "singleimage2video": "singleImage2video",
    "single_image": "singleImage2video",
    "frames": "frames2video",
    "frames2video": "frames2video",
    "firstlast": "frames2video",
    "first_last": "frames2video",
    "image2video": "image2video",
    "multiframe": "multiFrame2video",
    "multiframe2video": "multiFrame2video",
    "multi_frame": "multiFrame2video",
    "mixed": "mixed2video",
    "mixed2video": "mixed2video",
    "omni": "mixed2video",
    "r2v": "mixed2video",
    "audio2video": "audio2video",
    "edit": "videoEdit2video",
    "v2v": "videoEdit2video",
    "videoedit": "videoEdit2video",
    "videoedit2video": "videoEdit2video",
    "videoextend": "videoExtend2video",
    "videoextend2video": "videoExtend2video",
    "i2i": "image2image",
    "t2i": "image2image",
    "text2image": "image2image",
    "image2image": "image2image",
}

_PROP_ALIASES: dict[str, tuple[str, ...]] = {
    "aspect_ratio": ("ratio", "ratio_auto", "ratio_t2v"),
    "ratio": ("ratio_auto", "ratio_t2v", "aspect_ratio"),
    "audio": ("enableSound",),
    "enablesound": ("enableSound", "audio"),
    "duration": ("duration_auto",),
    "n": ("count",),
    "search_enabled": ("searchEnabled",),
    "searchenabled": ("search_enabled",),
    "portrait_check": ("enablePortraitCheck",),
    "extend_prompt": ("extendPrompt",),
    "auto_compliance": ("autoCompliance",),
}

_VALUE_ALIASES: dict[str, tuple[str, ...]] = {
    "auto": ("adaptive", "smart", "自动", "自适应", "智能"),
    "adaptive": ("auto", "smart", "自动", "自适应", "智能"),
    "on": ("true", "1", "yes", "开启"),
    "off": ("false", "0", "no", "关闭"),
}

_EXCLUDED_CLI_FIELDS: frozenset[str] = frozenset(
    {"prompt", "mixedListOrder", "model", "modeType"}
)


@dataclass(frozen=True, slots=True)
class ModelCatalogEntry:
    """Normalized catalog entry returned by `libtv model search`."""

    display_name: str
    model_key: str
    modality: str
    alias_name: str | None = None
    vip_required: bool = False
    description: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def estimated_time(self) -> Any:
        return self.raw.get("estimatedTime")

    @property
    def pricing_rule(self) -> Any:
        return self.raw.get("pricingRule")

    @property
    def support_modality(self) -> Any:
        return self.raw.get("supportModality")

    def to_dict(self, *, include_raw: bool = False) -> dict[str, Any]:
        """Serialize catalog entry to a JSON-friendly dictionary."""
        out: dict[str, Any] = {
            "display_name": self.display_name,
            "model_key": self.model_key,
            "modality": self.modality,
            "alias_name": self.alias_name,
            "vip_required": self.vip_required,
            "description": self.description,
            "estimated_time": self.estimated_time,
            "pricing_rule": self.pricing_rule,
            "support_modality": self.support_modality,
        }
        if include_raw:
            out["raw"] = dict(self.raw)
        return out


@dataclass(frozen=True, slots=True)
class MediaFileInfo:
    """Local or remote media metadata extracted via standard library headers or ffprobe."""

    path: str
    kind: str
    exists: bool
    format: str = ""
    size_bytes: int = 0
    width: int | None = None
    height: int | None = None
    duration_sec: float | None = None
    probe_source: str = "none"
    is_remote: bool = False

    @property
    def pixels(self) -> int | None:
        if self.width is not None and self.height is not None:
            return self.width * self.height
        return None


@dataclass(slots=True)
class ValidationResult:
    """Outcome of dynamic schema validation and parameter normalization."""

    valid: bool
    model_display_name: str
    model_key: str
    modality: str
    tool_key: str
    mode_type: str | None
    resolved_settings: dict[str, Any] = field(default_factory=dict)
    cli_settings: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    applied_fallbacks: list[dict[str, Any]] = field(default_factory=list)
    media_info: list[MediaFileInfo] = field(default_factory=list)
    vip_required: bool = False

    def to_node_settings(
        self, *, include_model: bool = True, include_mode_type: bool = True
    ) -> dict[str, Any]:
        """Build the `-s key=value` dict for `libtv project node create`."""
        out: dict[str, Any] = {}
        if include_model and self.model_display_name:
            out["model"] = self.model_display_name
        if include_mode_type and self.mode_type:
            out["modeType"] = self.mode_type
        out.update(self.cli_settings)
        return out

    def to_dict(self) -> dict[str, Any]:
        """Serialize validation result to a JSON-friendly dictionary."""
        return {
            "valid": self.valid,
            "model_display_name": self.model_display_name,
            "model_key": self.model_key,
            "modality": self.modality,
            "tool_key": self.tool_key,
            "mode_type": self.mode_type,
            "resolved_settings": dict(self.resolved_settings),
            "cli_settings": dict(self.cli_settings),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "applied_fallbacks": list(self.applied_fallbacks),
            "media_info": [asdict(item) for item in self.media_info],
            "vip_required": self.vip_required,
        }


def _inspect_png(data: bytes) -> tuple[int, int] | None:
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return struct.unpack(">II", data[16:24])
    return None


def _inspect_gif(data: bytes) -> tuple[int, int] | None:
    if len(data) >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        return struct.unpack("<HH", data[6:10])
    return None


def _inspect_bmp(data: bytes) -> tuple[int, int] | None:
    if len(data) >= 26 and data[:2] == b"BM":
        dib_size = struct.unpack("<I", data[14:18])[0]
        if dib_size == 12 and len(data) >= 22:
            w, h = struct.unpack("<HH", data[18:22])
            return (w, h)
        w, h = struct.unpack("<ii", data[18:26])
        return (abs(w), abs(h))
    return None


def _inspect_jpeg(path: Path) -> tuple[int, int] | None:
    with path.open("rb") as fh:
        if fh.read(2) != b"\xff\xd8":
            return None
        while True:
            byte = fh.read(1)
            if not byte:
                return None
            while byte == b"\xff":
                marker = fh.read(1)
                if not marker:
                    return None
                if marker != b"\xff":
                    byte = marker
                    break
            code = byte[0]
            if code in (0xD8, 0xD9, 0x01) or (0xD0 <= code <= 0xD7):
                continue
            seg_len_bytes = fh.read(2)
            if len(seg_len_bytes) < 2:
                return None
            seg_len = struct.unpack(">H", seg_len_bytes)[0]
            if seg_len < 2:
                return None
            if (0xC0 <= code <= 0xCF) and code not in (0xC4, 0xC8, 0xCC):
                sof = fh.read(5)
                if len(sof) < 5:
                    return None
                h, w = struct.unpack(">HH", sof[1:5])
                return (w, h)
            fh.seek(seg_len - 2, os.SEEK_CUR)


def _inspect_webp(data: bytes) -> tuple[int, int] | None:
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    chunk = data[12:16]
    if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        w, h = struct.unpack("<HH", data[26:30])
        return (w & 0x3FFF, h & 0x3FFF)
    if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        bits = struct.unpack("<I", data[21:25])[0]
        return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    if chunk == b"VP8X" and len(data) >= 30:
        w = 1 + int.from_bytes(data[24:27], "little")
        h = 1 + int.from_bytes(data[27:30], "little")
        return (w, h)
    return None


def _inspect_wav(path: Path) -> float | None:
    try:
        with wave.open(str(path), "rb") as wf:
            rate = wf.getframerate()
            frames = wf.getnframes()
            if rate > 0:
                return round(frames / float(rate), 4)
    except (wave.Error, OSError, EOFError):
        return None
    return None


def _probe_with_ffprobe(path: Path) -> tuple[int | None, int | None, float | None]:
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return None, None, None
    try:
        proc = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None, None, None
        info = json.loads(proc.stdout)
        width: int | None = None
        height: int | None = None
        duration: float | None = None
        fmt_dur = (info.get("format") or {}).get("duration")
        if fmt_dur is not None:
            duration = round(float(fmt_dur), 4)
        for stream in info.get("streams") or []:
            if not isinstance(stream, dict):
                continue
            if width is None and stream.get("width") is not None:
                width = int(stream["width"])
            if height is None and stream.get("height") is not None:
                height = int(stream["height"])
            if duration is None and stream.get("duration") is not None:
                duration = round(float(stream["duration"]), 4)
        return width, height, duration
    except (OSError, ValueError, json.JSONDecodeError, subprocess.TimeoutExpired):
        return None, None, None


def _is_remote_media_ref(raw_ref: str) -> bool:
    low = raw_ref.strip().lower()
    if low.startswith(("http://", "https://")):
        return True
    if re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        low,
    ):
        return True
    if "/" not in raw_ref and "\\" not in raw_ref and "." not in raw_ref:
        return True
    return False


def inspect_media_file(file_path: str | Path, *, kind: str = "image") -> MediaFileInfo:
    """Inspect a local or remote image, video, or audio file."""
    raw_str = str(file_path).strip()
    if _is_remote_media_ref(raw_str):
        clean_path = raw_str.split("?", 1)[0].split("#", 1)[0]
        tail = clean_path.rsplit("/", 1)[-1]
        ext = tail.rsplit(".", 1)[-1].lower() if "." in tail else ""
        return MediaFileInfo(
            path=raw_str,
            kind=kind,
            exists=True,
            format=ext,
            probe_source="remote_ref",
            is_remote=True,
        )

    path = Path(raw_str).expanduser()
    ext = path.suffix.lower().lstrip(".")
    if not path.is_file():
        return MediaFileInfo(path=str(path), kind=kind, exists=False, format=ext)

    size_bytes = path.stat().st_size
    width: int | None = None
    height: int | None = None
    duration_sec: float | None = None
    probe_source = "stat"

    if kind == "image":
        try:
            head = path.read_bytes()[:64]
            dims = (
                _inspect_png(head)
                or _inspect_gif(head)
                or _inspect_bmp(head)
                or _inspect_webp(head)
                or _inspect_jpeg(path)
            )
            if dims is not None:
                width, height = dims
                probe_source = "stdlib_header"
        except OSError:
            pass
    elif kind == "audio" and ext == "wav":
        dur = _inspect_wav(path)
        if dur is not None:
            duration_sec = dur
            probe_source = "stdlib_wave"

    if (kind == "image" and width is None) or (kind in ("video", "audio") and duration_sec is None):
        fw, fh, fdur = _probe_with_ffprobe(path)
        if fw is not None and width is None:
            width = fw
        if fh is not None and height is None:
            height = fh
        if fdur is not None and duration_sec is None:
            duration_sec = fdur
        if any(v is not None for v in (fw, fh, fdur)):
            probe_source = "ffprobe" if probe_source == "stat" else f"{probe_source}+ffprobe"

    return MediaFileInfo(
        path=str(path),
        kind=kind,
        exists=True,
        format=ext,
        size_bytes=size_bytes,
        width=width,
        height=height,
        duration_sec=duration_sec,
        probe_source=probe_source,
    )


def _norm_token(text: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (text or "").strip().lower())


def _normalize_modality(modality: str | None) -> str | None:
    if modality is None:
        return None
    key = modality.strip().lower()
    if key not in _MODALITY_ALIASES:
        raise SchemaValidationError(
            f"Unsupported modality: {modality!r}",
            errors=[f"Unsupported modality: {modality!r}"],
        )
    return _MODALITY_ALIASES[key]


class SchemaRegistry:
    """Dynamic model catalog and schema registry backed by CLI + TTL disk cache."""

    def __init__(
        self,
        *,
        transport: LibTVTransport | None = None,
        cache_dir: str | Path | None = None,
        catalog_ttl_sec: float = 1800.0,
        schema_ttl_sec: float = 3600.0,
        offline_schema_dir: str | Path | None = None,
    ) -> None:
        self.transport: LibTVTransport = transport or LibTVTransport()
        self.cache_dir: Path = (
            Path(cache_dir).expanduser()
            if cache_dir is not None
            else default_libtv_dir() / "mcp_cache"
        )
        self.catalog_ttl_sec: float = float(catalog_ttl_sec)
        self.schema_ttl_sec: float = float(schema_ttl_sec)
        self.offline_schema_dir: Path | None = (
            Path(offline_schema_dir).expanduser()
            if offline_schema_dir is not None
            else None
        )
        self._mem_catalog: dict[str, tuple[float, list[ModelCatalogEntry]]] = {}
        self._mem_schemas: dict[str, tuple[float, dict[str, Any]]] = {}

    def _cache_read(self, rel_name: str, ttl_sec: float) -> Any | None:
        path = self.cache_dir / rel_name
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return None
            saved_at = float(payload.get("saved_at", 0.0))
            if ttl_sec > 0 and (time.time() - saved_at) > ttl_sec:
                return None
            return payload.get("data")
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None

    def _cache_write(self, rel_name: str, data: Any) -> None:
        path = self.cache_dir / rel_name
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(
            {"saved_at": time.time(), "data": data},
            ensure_ascii=False,
        )
        tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            tmp_path.write_text(raw, encoding="utf-8")
            os.replace(tmp_path, path)
        except OSError:
            tmp_path.unlink(missing_ok=True)

    @staticmethod
    def _parse_catalog_entries(raw: Any, modality: str) -> list[ModelCatalogEntry]:
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            items = raw.get("matches") or raw.get("items") or raw.get("models") or []
        else:
            items = []
        entries: list[ModelCatalogEntry] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            display_name = str(item.get("modelName") or "").strip()
            model_key = str(item.get("modelKey") or "").strip()
            if not display_name and not model_key:
                continue
            entries.append(
                ModelCatalogEntry(
                    display_name=display_name or model_key,
                    model_key=model_key or display_name,
                    modality=str(item.get("modality") or modality),
                    alias_name=(
                        str(item["aliasName"]).strip()
                        if item.get("aliasName")
                        else None
                    ),
                    vip_required=bool(
                        item.get("vip") or item.get("vipRequired") or item.get("onlyVip")
                    ),
                    description=str(item.get("description") or ""),
                    raw=dict(item),
                )
            )
        return entries

    def _load_offline_schemas(self) -> list[dict[str, Any]]:
        if self.offline_schema_dir is None or not self.offline_schema_dir.is_dir():
            return []
        loaded: list[dict[str, Any]] = []
        for path in sorted(self.offline_schema_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "schema" in data:
                    loaded.append(data)
            except (OSError, json.JSONDecodeError):
                continue
        return loaded

    def list_models(
        self,
        modality: str | None = None,
        *,
        refresh: bool = False,
        offline_only: bool = False,
    ) -> list[ModelCatalogEntry]:
        """List available LibTV models from offline_schema_dir, catalog cache, or `libtv model search`."""
        norm_mod = _normalize_modality(modality)
        modalities = [norm_mod] if norm_mod else ["video", "image"]
        results: list[ModelCatalogEntry] = []

        def _load_offline_for(mod_name: str) -> list[ModelCatalogEntry]:
            return [
                ModelCatalogEntry(
                    display_name=str(
                        d.get("nameOrId") or d.get("modelName") or d.get("modelKey")
                    ),
                    model_key=str(d.get("modelKey") or d.get("modelName")),
                    modality=str(d.get("modality") or mod_name),
                    vip_required=bool(
                        (d.get("schema") or {}).get("vipRequired")
                        or ((d.get("schema") or {}).get("config") or {}).get("vipRequired")
                    ),
                    raw=d,
                )
                for d in self._load_offline_schemas()
                if str(d.get("modality") or "").lower() == mod_name
            ]

        for mod in modalities:
            now = time.monotonic()
            mem_key = f"offline:{mod}" if offline_only else mod
            mem_hit = self._mem_catalog.get(mem_key)
            if not refresh and mem_hit and (now - mem_hit[0]) <= self.catalog_ttl_sec:
                results.extend(mem_hit[1])
                continue

            # Prioritize offline_schema_dir before host disk cache; never escape to transport when offline_only=True
            if offline_only or (not refresh and self.offline_schema_dir is not None):
                offline_direct = _load_offline_for(mod)
                if offline_only:
                    self._mem_catalog[mem_key] = (now, offline_direct)
                    results.extend(offline_direct)
                    continue
                if offline_direct:
                    self._mem_catalog[mem_key] = (now, offline_direct)
                    results.extend(offline_direct)
                    continue

            cache_file = f"catalog_{mod}.json"
            if not refresh:
                disk_hit = self._cache_read(cache_file, self.catalog_ttl_sec)
                if disk_hit is not None:
                    parsed = self._parse_catalog_entries(disk_hit, mod)
                    self._mem_catalog[mem_key] = (now, parsed)
                    results.extend(parsed)
                    continue

            try:
                data, _ = self.transport.run_json(["model", "search", "-t", mod])
                self._cache_write(cache_file, data)
                parsed = self._parse_catalog_entries(data, mod)
            except LibTVError:
                offline = _load_offline_for(mod)
                if not offline:
                    raise
                parsed = offline

            self._mem_catalog[mem_key] = (time.monotonic(), parsed)
            results.extend(parsed)
        return results

    def resolve_model(
        self,
        query: str,
        modality: str | None = None,
        *,
        refresh: bool = False,
        offline_only: bool = False,
    ) -> ModelCatalogEntry:
        """Resolve a model display_name, model_key, or alias to a canonical catalog entry."""
        raw_q = (query or "").strip()
        if not raw_q:
            raise SchemaValidationError(
                "Model query cannot be empty",
                errors=["Model query cannot be empty"],
            )
        entries = self.list_models(modality=modality, refresh=refresh, offline_only=offline_only)
        q_lower = raw_q.lower()
        q_norm = _norm_token(raw_q)

        for entry in entries:
            candidates = [entry.display_name, entry.model_key]
            if entry.alias_name:
                candidates.append(entry.alias_name)
            if any(c.lower() == q_lower for c in candidates):
                return entry

        norm_hits = [
            entry
            for entry in entries
            if q_norm
            and q_norm
            in {
                _norm_token(entry.display_name),
                _norm_token(entry.model_key),
                _norm_token(entry.alias_name or ""),
            }
        ]
        if len(norm_hits) == 1:
            return norm_hits[0]

        sub_hits = [
            entry
            for entry in entries
            if q_lower in entry.display_name.lower()
            or q_lower in entry.model_key.lower()
            or (entry.alias_name and q_lower in entry.alias_name.lower())
        ]
        if len(sub_hits) == 1:
            return sub_hits[0]
        if len(sub_hits) > 1 or len(norm_hits) > 1:
            amb = sub_hits if len(sub_hits) > 1 else norm_hits
            names = [f"{e.display_name} ({e.model_key})" for e in amb[:6]]
            raise SchemaValidationError(
                f"Ambiguous model query {query!r}; matches: {', '.join(names)}",
                errors=[f"Ambiguous model query {query!r}: {names}"],
            )
        raise SchemaValidationError(
            f"Unknown LibTV model {query!r} (modality={modality or 'any'})",
            errors=[f"Unknown LibTV model {query!r}"],
        )

    def get_model_schema(
        self,
        model_query: str,
        modality: str | None = None,
        *,
        refresh: bool = False,
        offline_only: bool = False,
    ) -> tuple[ModelCatalogEntry, dict[str, Any]]:
        """Fetch and cache the full JSON schema for a resolved LibTV model."""
        entry = self.resolve_model(
            model_query, modality=modality, refresh=refresh, offline_only=offline_only
        )
        cache_key = f"{'offline:' if offline_only else ''}{entry.modality}:{entry.display_name}"
        now = time.monotonic()
        if not refresh and cache_key in self._mem_schemas:
            ts, cached = self._mem_schemas[cache_key]
            if (now - ts) <= self.schema_ttl_sec:
                return entry, cached

        def _find_offline() -> dict[str, Any] | None:
            return next(
                (
                    d
                    for d in self._load_offline_schemas()
                    if d.get("modelKey") == entry.model_key
                    or d.get("modelName") == entry.display_name
                    or d.get("nameOrId") == entry.display_name
                ),
                None,
            )

        if offline_only or (not refresh and self.offline_schema_dir is not None):
            offline_direct = _find_offline()
            if offline_direct is not None:
                self._mem_schemas[cache_key] = (now, offline_direct)
                return entry, offline_direct
            if offline_only:
                raise SchemaValidationError(
                    f"Offline schema not found for model {entry.display_name!r} ({entry.model_key}) "
                    f"in {self.offline_schema_dir}",
                    errors=[f"Offline schema not found for model {entry.display_name!r}"],
                )

        digest = hashlib.sha256(f"{entry.modality}:{entry.display_name}".encode("utf-8")).hexdigest()[:16]
        rel_file = f"schema_{digest}.json"
        if not refresh:
            disk_hit = self._cache_read(rel_file, self.schema_ttl_sec)
            if isinstance(disk_hit, dict) and "schema" in disk_hit:
                self._mem_schemas[cache_key] = (now, disk_hit)
                return entry, disk_hit

        try:
            data, _ = self.transport.run_json(["model", entry.display_name])
            if not isinstance(data, dict) or "schema" not in data:
                raise CLICallError(
                    f"Invalid model schema payload for {entry.display_name}",
                    code="INVALID_SCHEMA_PAYLOAD",
                )
            self._cache_write(rel_file, data)
        except LibTVError:
            offline_hit = _find_offline()
            if offline_hit is None:
                raise
            data = offline_hit

        self._mem_schemas[cache_key] = (time.monotonic(), data)
        return entry, data

    def validate_and_normalize(
        self,
        model_query: str,
        *,
        modality: str | None = None,
        mode_type: str | None = None,
        prompt: str | None = None,
        settings: Mapping[str, Any] | None = None,
        images: Sequence[str | Path] | None = None,
        videos: Sequence[str | Path] | None = None,
        audios: Sequence[str | Path] | None = None,
        auto_fallback: bool = True,
        strict_unknown: bool = False,
        check_media_files: bool = True,
        is_vip: bool | None = None,
        refresh: bool = False,
        offline_only: bool = False,
    ) -> ValidationResult:
        """Resolve a model and validate/normalize parameters against its live schema."""
        entry, raw_schema = self.get_model_schema(
            model_query, modality=modality, refresh=refresh, offline_only=offline_only
        )
        return validate_and_normalize_params(
            raw_schema,
            model_display_name=entry.display_name,
            model_key=entry.model_key,
            modality=entry.modality,
            tool_key=str(raw_schema.get("toolKey") or entry.model_key),
            vip_required=entry.vip_required,
            is_vip=is_vip,
            mode_type=mode_type,
            prompt=prompt,
            settings=settings,
            images=images,
            videos=videos,
            audios=audios,
            auto_fallback=auto_fallback,
            strict_unknown=strict_unknown,
            check_media_files=check_media_files,
        )

    def validate_or_raise(
        self,
        model_query: str,
        **kwargs: Any,
    ) -> ValidationResult:
        """Validate/normalize parameters and raise SchemaValidationError on failure."""
        result = self.validate_and_normalize(model_query, **kwargs)
        if not result.valid:
            raise SchemaValidationError(
                f"Schema validation failed for {result.model_display_name}: {'; '.join(result.errors)}",
                errors=result.errors,
                warnings=result.warnings,
                details=result.to_dict(),
            )
        return result


def _unwrap_schema(raw_schema: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    if "schema" in raw_schema and isinstance(raw_schema["schema"], Mapping):
        body = dict(raw_schema["schema"])
        meta = {
            "modelName": (
                raw_schema.get("nameOrId")
                or raw_schema.get("modelName")
                or body.get("modelName")
                or ""
            ),
            "modelKey": raw_schema.get("modelKey") or body.get("modelKey") or "",
            "toolKey": raw_schema.get("toolKey") or raw_schema.get("modelKey") or body.get("modelKey") or "",
            "modality": raw_schema.get("modality") or "",
            "vipRequired": bool(
                raw_schema.get("vipRequired")
                or body.get("vipRequired")
                or (body.get("config") or {}).get("vipRequired")
            ),
        }
        return meta, body
    body = dict(raw_schema)
    cfg = body.get("config") or {}
    mod = "image" if isinstance(cfg.get("settings"), list) else "video"
    meta = {
        "modelName": body.get("modelName") or body.get("modelKey") or "",
        "modelKey": body.get("modelKey") or "",
        "toolKey": body.get("toolKey") or body.get("modelKey") or "",
        "modality": mod,
        "vipRequired": bool(body.get("vipRequired") or cfg.get("vipRequired")),
    }
    return meta, body


def normalize_mode_type(
    mode_type: str | None,
    raw_schema: Mapping[str, Any],
    modality: str | None = None,
    *,
    image_count: int = 0,
    video_count: int = 0,
    audio_count: int = 0,
) -> str | None:
    """Resolve user mode_type or infer an appropriate default modeType from schema and media."""
    meta, body = _unwrap_schema(raw_schema)
    cfg = body.get("config") or {}
    props = body.get("properties") or {}
    mt_items = (props.get("modeType") or {}).get("items") or {}
    cfg_settings = cfg.get("settings")
    excluded = set(cfg.get("excludeModeTypes") or [])
    eff_mod = modality or meta.get("modality") or ("image" if isinstance(cfg_settings, list) else "video")

    known_modes: list[str] = []
    if isinstance(cfg_settings, dict):
        for k in cfg_settings.keys():
            if k not in known_modes:
                known_modes.append(k)
    if isinstance(mt_items, dict):
        for k in mt_items.keys():
            if k not in known_modes:
                known_modes.append(k)

    if mode_type is not None and str(mode_type).strip():
        raw_m = str(mode_type).strip()
        if raw_m.lower() != "auto":
            cand = _MODE_TYPE_ALIASES.get(raw_m.lower(), raw_m)
            for km in known_modes:
                if km.lower() == cand.lower():
                    return km
            return cand

    avail = [m for m in known_modes if m not in excluded]
    if eff_mod == "image" or isinstance(cfg_settings, list):
        return "image2image" if "image2image" in avail else (avail[0] if avail else None)

    def _pick(prefs: Sequence[str]) -> str | None:
        for p in prefs:
            if p in avail:
                return p
        return avail[0] if avail else None

    if video_count > 0:
        if image_count == 0 and audio_count == 0 and video_count == 1:
            return _pick(("mixed2video", "videoEdit2video", "videoExtend2video"))
        return _pick(("mixed2video", "videoEdit2video", "videoExtend2video"))
    if audio_count > 0 and image_count == 0:
        return _pick(("audio2video", "mixed2video"))
    if image_count > 0 and audio_count > 0:
        return _pick(("mixed2video",))
    if image_count == 1:
        return _pick(("singleImage2video", "frames2video", "image2video", "multiFrame2video", "mixed2video"))
    if image_count == 2:
        return _pick(("frames2video", "image2video", "multiFrame2video", "mixed2video"))
    if image_count > 2:
        return _pick(("image2video", "multiFrame2video", "mixed2video"))
    return _pick(("text2video",))


def _copy_prop_spec(raw_spec: Any) -> dict[str, Any]:
    if isinstance(raw_spec, list):
        return {"enum": list(raw_spec), "_is_list_prop": True}
    if isinstance(raw_spec, Mapping):
        copied = json.loads(json.dumps(raw_spec))
        return copied
    return {"value": raw_spec}


def _collect_candidate_props(
    schema_body: Mapping[str, Any], mode_type: str | None
) -> tuple[list[str], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    cfg = schema_body.get("config") or {}
    props = schema_body.get("properties") or {}
    raw_settings = cfg.get("settings")
    names: list[str] = []
    specs: dict[str, dict[str, Any]] = {}

    def _add_item(item: Any) -> None:
        if isinstance(item, str):
            pname = item
            if pname not in specs and pname in props:
                specs[pname] = _copy_prop_spec(props[pname])
                names.append(pname)
        elif isinstance(item, Mapping):
            pname = str(item.get("propName") or item.get("name") or "").strip()
            if pname and pname not in specs:
                base = _copy_prop_spec(props.get(pname, {}))
                base.update(json.loads(json.dumps(item)))
                specs[pname] = base
                names.append(pname)

    if isinstance(raw_settings, Mapping):
        for entry in (raw_settings.get(mode_type or "") or []):
            _add_item(entry)
    elif isinstance(raw_settings, list):
        for entry in raw_settings:
            _add_item(entry)

    for extra_key in ("modelSettings", "advancedSettings"):
        extra = cfg.get(extra_key)
        if isinstance(extra, list):
            for entry in extra:
                _add_item(entry)

    optional_specs: dict[str, dict[str, Any]] = {}
    if "count" in props and "count" not in specs:
        optional_specs["count"] = _copy_prop_spec(props["count"])
    return names, specs, optional_specs


def _resolve_prop_name(
    user_key: str,
    candidate_order: Sequence[str],
    specs: Mapping[str, Mapping[str, Any]],
    optional_specs: Mapping[str, Mapping[str, Any]],
) -> str | None:
    if user_key in specs or user_key in optional_specs:
        return user_key
    low = user_key.strip().lower()
    for pname in candidate_order:
        if pname.lower() == low:
            return pname
        orig = str(specs[pname].get("originalField") or "").strip().lower()
        if orig and orig == low:
            return pname
    for pname in optional_specs:
        if pname.lower() == low:
            return pname
    for alias_target in _PROP_ALIASES.get(low, ()):
        for pname in candidate_order:
            if pname.lower() == alias_target.lower():
                return pname
            orig = str(specs[pname].get("originalField") or "").strip().lower()
            if orig and orig == alias_target.lower():
                return pname
        for pname in optional_specs:
            if pname.lower() == alias_target.lower():
                return pname
    norm_q = _norm_token(user_key)
    for pname in candidate_order:
        if _norm_token(pname) == norm_q:
            return pname
        orig = str(specs[pname].get("originalField") or "")
        if orig and _norm_token(orig) == norm_q:
            return pname
    for pname in optional_specs:
        if _norm_token(pname) == norm_q:
            return pname
    return None


def _scalar_eq(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return str(a).lower() == str(b).lower()
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    return str(a).strip().lower() == str(b).strip().lower()


def _eval_condition(
    cond: Mapping[str, Any] | None,
    values: Mapping[str, Any],
    specs: Mapping[str, Mapping[str, Any]],
) -> bool:
    if not cond:
        return True
    for k, expected in cond.items():
        actual = values.get(k)
        if actual is None:
            for pname, sp in specs.items():
                if sp.get("originalField") == k and pname in values:
                    actual = values[pname]
                    break
        if isinstance(expected, (list, tuple, set)):
            if not any(_scalar_eq(actual, item) for item in expected):
                return False
        else:
            if not _scalar_eq(actual, expected):
                return False
    return True


def normalize_setting_value(
    prop_name: str, raw_value: Any, prop_spec: Mapping[str, Any]
) -> Any:
    """Normalize a single setting value against enum choices or numeric bounds."""
    enum_items = prop_spec.get("enum")
    if isinstance(enum_items, list) and enum_items:
        choices: list[tuple[Any, str]] = []
        for item in enum_items:
            if isinstance(item, Mapping):
                choices.append((item.get("value"), str(item.get("displayName") or "")))
            else:
                choices.append((item, str(item)))

        for val, _ in choices:
            if val == raw_value and type(val) is type(raw_value):
                return val
        if isinstance(raw_value, bool):
            cand_tokens = ("on", "true", "1") if raw_value else ("off", "false", "0")
            for val, disp in choices:
                if str(val).lower() in cand_tokens or disp.lower() in cand_tokens:
                    return val

        raw_str = str(raw_value).strip().lower()
        for val, _ in choices:
            if str(val).strip().lower() == raw_str:
                return val
        for val, disp in choices:
            if disp.strip().lower() == raw_str:
                return val
        for alias in _VALUE_ALIASES.get(raw_str, ()):
            for val, disp in choices:
                if str(val).strip().lower() == alias.lower() or disp.strip().lower() == alias.lower():
                    return val

        allowed_disp = [str(v) for v, _ in choices]
        raise ValueError(
            f"Invalid value {raw_value!r} for {prop_name!r}; allowed={allowed_disp}"
        )

    if "min" in prop_spec or "max" in prop_spec:
        if isinstance(raw_value, bool):
            raise ValueError(f"Expected numeric value for {prop_name!r}, got {raw_value!r}")
        try:
            num = float(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Expected numeric value for {prop_name!r}, got {raw_value!r}") from exc
        step = prop_spec.get("step")
        if (
            isinstance(prop_spec.get("default"), int)
            or (isinstance(step, int) and step >= 1)
        ) and num.is_integer():
            num_val: int | float = int(num)
        else:
            num_val = num
        min_v = prop_spec.get("min")
        max_v = prop_spec.get("max")
        if min_v is not None and float(num_val) < float(min_v):
            raise ValueError(f"{prop_name}={num_val} is below min {min_v}")
        if max_v is not None and float(num_val) > float(max_v):
            raise ValueError(f"{prop_name}={num_val} exceeds max {max_v}")
        return num_val

    if prop_spec.get("default") in (0, 1):
        if isinstance(raw_value, bool):
            return 1 if raw_value else 0
        s = str(raw_value).strip().lower()
        if s in ("1", "true", "on", "yes"):
            return 1
        if s in ("0", "false", "off", "no"):
            return 0
    return raw_value


def _apply_settings_and_rules(
    schema_body: Mapping[str, Any],
    mode_type: str | None,
    user_settings: Mapping[str, Any] | None,
    *,
    auto_fallback: bool,
    strict_unknown: bool,
    errors: list[str],
    warnings: list[str],
    applied_fallbacks: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    cand_order, specs, optional_specs = _collect_candidate_props(schema_body, mode_type)
    all_specs = dict(specs)
    all_specs.update(optional_specs)

    provided: dict[str, Any] = {}
    for raw_k, raw_v in (user_settings or {}).items():
        key = str(raw_k).strip()
        if key in _EXCLUDED_CLI_FIELDS:
            continue
        pname = _resolve_prop_name(key, cand_order, specs, optional_specs)
        if pname is None:
            msg = f"Unsupported setting {raw_k!r} for mode {mode_type or 'default'}"
            if strict_unknown:
                errors.append(msg)
            else:
                warnings.append(f"{msg} (ignored)")
            continue
        provided[pname] = raw_v

    resolved: dict[str, Any] = {}
    for pname, raw_v in provided.items():
        sp = all_specs[pname]
        try:
            resolved[pname] = normalize_setting_value(pname, raw_v, sp)
        except ValueError:
            resolved[pname] = raw_v

    for pname in cand_order:
        sp = specs[pname]
        if pname not in resolved and "default" in sp and not sp.get("activeWhen"):
            resolved[pname] = sp["default"]

    for pname in cand_order:
        sp = specs[pname]
        if pname not in resolved and "default" in sp and sp.get("activeWhen"):
            if _eval_condition(sp.get("activeWhen"), resolved, all_specs):
                resolved[pname] = sp["default"]

    rules = schema_body.get("settingsRules") or []
    for rule in rules:
        if not isinstance(rule, Mapping):
            continue
        if not _eval_condition(rule.get("when"), resolved, all_specs):
            continue
        override = rule.get("override")
        if isinstance(override, Mapping):
            for target_p, patch in override.items():
                if target_p in all_specs and isinstance(patch, Mapping):
                    all_specs[target_p].update(patch)
        disable_map = rule.get("disable")
        fallback_map = rule.get("fallback") or {}
        rule_msg = str(rule.get("message") or "Incompatible setting combination")
        if isinstance(disable_map, Mapping):
            for target_p, bad_vals in disable_map.items():
                if target_p not in resolved:
                    continue
                bad_list = bad_vals if isinstance(bad_vals, (list, tuple, set)) else [bad_vals]
                cur_val = resolved[target_p]
                if any(_scalar_eq(cur_val, bv) for bv in bad_list):
                    if auto_fallback and target_p in fallback_map:
                        fb_val = fallback_map[target_p]
                        resolved[target_p] = fb_val
                        applied_fallbacks.append(
                            {
                                "field": target_p,
                                "from": cur_val,
                                "to": fb_val,
                                "reason": rule_msg,
                            }
                        )
                        warnings.append(f"{rule_msg}: {target_p} {cur_val!r} -> {fb_val!r}")
                    else:
                        errors.append(f"{rule_msg}: {target_p}={cur_val!r} is disabled")

    final_resolved: dict[str, Any] = {}
    cli_settings: dict[str, Any] = {}
    for pname in [*cand_order, *optional_specs.keys()]:
        if pname not in resolved:
            continue
        sp = all_specs[pname]
        if not _eval_condition(sp.get("activeWhen"), resolved, all_specs):
            if pname in provided:
                warnings.append(
                    f"Setting {pname!r} is inactive under current options and ignored"
                )
            continue
        if sp.get("lockedWhen") and _eval_condition(sp.get("lockedWhen"), resolved, all_specs):
            if pname in provided:
                hint = sp.get("lockedHint") or "locked by current options"
                warnings.append(f"Setting {pname!r} is locked ({hint}) and omitted")
            continue
        try:
            norm_val = normalize_setting_value(pname, resolved[pname], sp)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        final_resolved[pname] = norm_val
        cli_key = str(sp.get("originalField") or pname)
        if cli_key not in _EXCLUDED_CLI_FIELDS:
            cli_settings[cli_key] = norm_val

    return final_resolved, cli_settings


def _validate_media_slots(
    schema_body: Mapping[str, Any],
    mode_type: str | None,
    images: Sequence[str],
    videos: Sequence[str],
    audios: Sequence[str],
    errors: list[str],
) -> None:
    cfg = schema_body.get("config") or {}
    props = schema_body.get("properties") or {}
    excluded = set(cfg.get("excludeModeTypes") or [])
    if mode_type and mode_type in excluded:
        errors.append(f"modeType {mode_type!r} is excluded by this model schema")
        return

    cfg_settings = cfg.get("settings")
    mt_prop = props.get("modeType") or {}
    mt_items = mt_prop.get("items") or {}
    if isinstance(cfg_settings, Mapping) and mode_type and mode_type not in cfg_settings and mode_type not in mt_items:
        errors.append(
            f"Unsupported modeType {mode_type!r}; supported={list(cfg_settings.keys())}"
        )
        return

    total = len(images) + len(videos) + len(audios)
    if mode_type == "text2video":
        if total > 0:
            errors.append("text2video does not accept reference media files")
        return

    if mode_type == "videoEdit2video":
        ve_cfg = mt_prop.get("videoEdit2videoConfig") or {}
        vmax = int(ve_cfg.get("videoMax", 1))
        imax = int(ve_cfg.get("imageMaxWithVideo", 0))
        if len(videos) < 1 or len(videos) > vmax:
            errors.append(f"videoEdit2video requires 1..{vmax} video(s), got {len(videos)}")
        if len(images) > imax:
            errors.append(f"videoEdit2video allows at most {imax} image(s), got {len(images)}")
        return

    if mode_type == "mixed2video":
        m_cfg = mt_prop.get("mixed2videoConfig") or {}
        if "imageMax" in m_cfg and len(images) > int(m_cfg["imageMax"]):
            errors.append(f"mixed2video allows at most {m_cfg['imageMax']} image(s), got {len(images)}")
        if "videoMax" in m_cfg and len(videos) > int(m_cfg["videoMax"]):
            errors.append(f"mixed2video allows at most {m_cfg['videoMax']} video(s), got {len(videos)}")
        if "audioMax" in m_cfg and len(audios) > int(m_cfg["audioMax"]):
            errors.append(f"mixed2video allows at most {m_cfg['audioMax']} audio(s), got {len(audios)}")
        if m_cfg.get("allowAudioOnly") is False and len(audios) > 0 and (len(images) + len(videos)) == 0:
            errors.append("mixed2video does not allow audio-only input")

    if mode_type and mode_type in mt_items:
        bounds = mt_items[mode_type]
        if isinstance(bounds, (list, tuple)) and len(bounds) == 2:
            min_n, max_n = int(bounds[0]), int(bounds[1])
            if total < min_n or total > max_n:
                errors.append(
                    f"modeType {mode_type!r} requires {min_n}..{max_n} media item(s), got {total}"
                )
    elif mode_type == "singleImage2video" and (len(images) != 1 or videos or audios):
        errors.append(f"singleImage2video requires exactly 1 image, got {len(images)} image(s)")
    elif mode_type == "frames2video" and (not (1 <= len(images) <= 2) or videos or audios):
        errors.append(f"frames2video requires 1..2 image(s), got {len(images)}")


def _validate_schema_rules(
    schema_body: Mapping[str, Any],
    mode_type: str | None,
    prompt: str | None,
    images: Sequence[str],
    videos: Sequence[str],
    audios: Sequence[str],
    errors: list[str],
) -> None:
    has_map: dict[str, bool] = {
        "prompt": bool((prompt or "").strip()),
        "image": len(images) > 0,
        "video": len(videos) > 0,
        "audio": len(audios) > 0,
        "media": (len(images) + len(videos) + len(audios)) > 0,
    }
    for rule in schema_body.get("rules") or []:
        if not isinstance(rule, Mapping):
            continue
        for_modes = rule.get("forModeTypes")
        if for_modes and mode_type not in for_modes:
            continue
        when_has = rule.get("whenHas")
        if when_has and not all(has_map.get(tok, False) for tok in when_has):
            continue
        req = [str(x) for x in (rule.get("require") or [])]
        if not req:
            continue
        mode = str(rule.get("mode") or "all").lower()
        ok = any(has_map.get(t, False) for t in req) if mode == "any" else all(has_map.get(t, False) for t in req)
        if not ok:
            msg = str(rule.get("message") or f"Rule requires ({mode}): {', '.join(req)}")
            errors.append(msg)


def _emit_constraint_violation(
    rule: Mapping[str, Any],
    default_msg: str,
    errors: list[str],
    warnings: list[str],
) -> None:
    msg = str(rule.get("message") or default_msg)
    if str(rule.get("action") or "block").lower() == "warn":
        warnings.append(msg)
    else:
        errors.append(msg)


def _validate_media_constraints(
    schema_body: Mapping[str, Any],
    mode_type: str | None,
    images: Sequence[str | Path],
    videos: Sequence[str | Path],
    audios: Sequence[str | Path],
    *,
    check_media_files: bool,
    errors: list[str],
    warnings: list[str],
    media_info: list[MediaFileInfo],
) -> None:
    mc = (schema_body.get("properties") or {}).get("mediaConstraints") or {}
    groups: list[tuple[str, Sequence[str | Path]]] = [
        ("image", images),
        ("video", videos),
        ("audio", audios),
    ]
    for kind, paths in groups:
        if not paths:
            continue
        kind_rules: dict[str, Any] = {}
        if isinstance(mc.get(kind), Mapping):
            kind_rules.update(mc[kind])
        if mode_type and isinstance(mc.get(mode_type), Mapping):
            mode_kind = mc[mode_type].get(kind)
            if isinstance(mode_kind, Mapping):
                kind_rules.update(mode_kind)

        durations: list[float] = []
        for raw_p in paths:
            if not check_media_files:
                continue
            info = inspect_media_file(raw_p, kind=kind)
            media_info.append(info)
            if not info.exists:
                errors.append(f"Missing {kind} file: {info.path}")
                continue
            if info.is_remote:
                fmt_rule = kind_rules.get("formats")
                if isinstance(fmt_rule, Mapping) and info.format:
                    allowed = {str(x).lower() for x in (fmt_rule.get("allowed") or [])}
                    if allowed and info.format not in allowed:
                        _emit_constraint_violation(
                            fmt_rule,
                            f"{kind} format {info.format!r} not in {sorted(allowed)}",
                            errors,
                            warnings,
                        )
                continue
            if info.duration_sec is not None:
                durations.append(info.duration_sec)
            fmt_rule = kind_rules.get("formats")
            if isinstance(fmt_rule, Mapping):
                allowed = {str(x).lower() for x in (fmt_rule.get("allowed") or [])}
                if allowed and info.format not in allowed:
                    _emit_constraint_violation(
                        fmt_rule,
                        f"{kind} format {info.format!r} not in {sorted(allowed)}",
                        errors,
                        warnings,
                    )
            size_rule = kind_rules.get("size")
            if isinstance(size_rule, Mapping):
                if size_rule.get("min") is not None and info.size_bytes < int(size_rule["min"]):
                    _emit_constraint_violation(size_rule, f"{kind} size below min", errors, warnings)
                if size_rule.get("max") is not None and info.size_bytes > int(size_rule["max"]):
                    _emit_constraint_violation(size_rule, f"{kind} size exceeds max", errors, warnings)
            for dim_key, dim_val in (("width", info.width), ("height", info.height), ("pixels", info.pixels)):
                dim_rule = kind_rules.get(dim_key)
                if isinstance(dim_rule, Mapping) and dim_val is not None:
                    if dim_rule.get("min") is not None and dim_val < float(dim_rule["min"]):
                        _emit_constraint_violation(dim_rule, f"{kind} {dim_key}={dim_val} < {dim_rule['min']}", errors, warnings)
                    if dim_rule.get("max") is not None and dim_val > float(dim_rule["max"]):
                        _emit_constraint_violation(dim_rule, f"{kind} {dim_key}={dim_val} > {dim_rule['max']}", errors, warnings)
            ar_rule = kind_rules.get("aspectRatio")
            if isinstance(ar_rule, Mapping) and info.width and info.height:
                ratio = max(info.width, info.height) / float(min(info.width, info.height))
                if ar_rule.get("max") is not None and ratio > float(ar_rule["max"]):
                    _emit_constraint_violation(ar_rule, f"{kind} aspectRatio={ratio:.2f} > {ar_rule['max']}", errors, warnings)
            dur_rule = kind_rules.get("duration")
            if isinstance(dur_rule, Mapping) and info.duration_sec is not None:
                if dur_rule.get("min") is not None and info.duration_sec < float(dur_rule["min"]):
                    _emit_constraint_violation(dur_rule, f"{kind} duration={info.duration_sec}s < {dur_rule['min']}s", errors, warnings)
                if dur_rule.get("max") is not None and info.duration_sec > float(dur_rule["max"]):
                    _emit_constraint_violation(dur_rule, f"{kind} duration={info.duration_sec}s > {dur_rule['max']}s", errors, warnings)

        tot_rule = kind_rules.get("totalDuration")
        if isinstance(tot_rule, Mapping) and durations:
            tot = sum(durations)
            if tot_rule.get("max") is not None and tot > float(tot_rule["max"]):
                _emit_constraint_violation(tot_rule, f"{kind} totalDuration={tot:.2f}s > {tot_rule['max']}s", errors, warnings)


def validate_and_normalize_params(
    raw_schema: Mapping[str, Any],
    *,
    model_display_name: str | None = None,
    model_key: str | None = None,
    modality: str | None = None,
    tool_key: str | None = None,
    vip_required: bool = False,
    is_vip: bool | None = None,
    mode_type: str | None = None,
    prompt: str | None = None,
    settings: Mapping[str, Any] | None = None,
    images: Sequence[str | Path] | None = None,
    videos: Sequence[str | Path] | None = None,
    audios: Sequence[str | Path] | None = None,
    auto_fallback: bool = True,
    strict_unknown: bool = False,
    check_media_files: bool = True,
) -> ValidationResult:
    """Validate and normalize prompt, modeType, settings, and media against a model schema."""
    meta, body = _unwrap_schema(raw_schema)
    eff_display = model_display_name or str(meta["modelName"] or meta["modelKey"])
    eff_key = model_key or str(meta["modelKey"] or eff_display)
    eff_mod = modality or str(meta["modality"] or "video")
    eff_tool = tool_key or str(meta["toolKey"] or eff_key)
    eff_vip = bool(vip_required or meta.get("vipRequired"))

    img_list = [str(p) for p in (images or ())]
    vid_list = [str(p) for p in (videos or ())]
    aud_list = [str(p) for p in (audios or ())]
    eff_mode = normalize_mode_type(
        mode_type,
        raw_schema,
        modality=eff_mod,
        image_count=len(img_list),
        video_count=len(vid_list),
        audio_count=len(aud_list),
    )

    errors: list[str] = []
    warnings: list[str] = []
    applied_fallbacks: list[dict[str, Any]] = []
    media_info: list[MediaFileInfo] = []

    if eff_vip and is_vip is not True:
        if is_vip is False:
            warnings.append(
                f"Model {eff_display!r} requires VIP membership, and current account is non-VIP"
            )
        else:
            warnings.append(f"Model {eff_display!r} requires VIP membership")

    prompt_spec = (body.get("properties") or {}).get("prompt") or {}
    max_len = int(prompt_spec.get("maxLength") or 0)
    if max_len > 0 and prompt is not None and len(prompt) > max_len:
        errors.append(f"Prompt length {len(prompt)} exceeds maxLength={max_len}")

    _validate_media_slots(body, eff_mode, img_list, vid_list, aud_list, errors)
    _validate_schema_rules(body, eff_mode, prompt, img_list, vid_list, aud_list, errors)
    _validate_media_constraints(
        body,
        eff_mode,
        img_list,
        vid_list,
        aud_list,
        check_media_files=check_media_files,
        errors=errors,
        warnings=warnings,
        media_info=media_info,
    )
    resolved, cli_settings = _apply_settings_and_rules(
        body,
        eff_mode,
        settings,
        auto_fallback=auto_fallback,
        strict_unknown=strict_unknown,
        errors=errors,
        warnings=warnings,
        applied_fallbacks=applied_fallbacks,
    )

    return ValidationResult(
        valid=len(errors) == 0,
        model_display_name=eff_display,
        model_key=eff_key,
        modality=eff_mod,
        tool_key=eff_tool,
        mode_type=eff_mode,
        resolved_settings=resolved,
        cli_settings=cli_settings,
        errors=errors,
        warnings=warnings,
        applied_fallbacks=applied_fallbacks,
        media_info=media_info,
        vip_required=eff_vip,
    )


def validate_or_raise(
    raw_schema: Mapping[str, Any],
    **kwargs: Any,
) -> ValidationResult:
    """Module-level wrapper calling validate_and_normalize_params and raising on error."""
    result = validate_and_normalize_params(raw_schema, **kwargs)
    if not result.valid:
        raise SchemaValidationError(
            f"Schema validation failed for {result.model_display_name}: {'; '.join(result.errors)}",
            errors=result.errors,
            warnings=result.warnings,
            details=result.to_dict(),
        )
    return result


def summarize_model_schema(
    raw_schema: Mapping[str, Any], *, modality: str | None = None
) -> dict[str, Any]:
    """Return a concise structured summary of a model schema for inspection and MCP tools."""
    meta, body = _unwrap_schema(raw_schema)
    cfg = body.get("config") or {}
    props = body.get("properties") or {}
    mt_prop = props.get("modeType") or {}
    cfg_settings = cfg.get("settings")
    modes: list[str] = []
    if isinstance(cfg_settings, Mapping):
        modes = list(cfg_settings.keys())
    elif isinstance(mt_prop.get("items"), Mapping):
        modes = list(mt_prop["items"].keys())
    excluded = list(cfg.get("excludeModeTypes") or [])
    modes = [m for m in modes if m not in excluded]

    mode_settings: dict[str, list[dict[str, Any]]] = {}
    target_modes = modes or ["default"]
    for m in target_modes:
        cand_order, specs, _ = _collect_candidate_props(body, m if modes else None)
        mode_settings[m] = [
            {
                "prop": p,
                "cli_field": specs[p].get("originalField") or p,
                "default": specs[p].get("default"),
                **(
                    {"enum": specs[p]["enum"]}
                    if specs[p].get("enum") is not None
                    else {}
                ),
                **(
                    {"min": specs[p]["min"]}
                    if specs[p].get("min") is not None
                    else {}
                ),
                **(
                    {"max": specs[p]["max"]}
                    if specs[p].get("max") is not None
                    else {}
                ),
                **(
                    {"step": specs[p]["step"]}
                    if specs[p].get("step") is not None
                    else {}
                ),
                "activeWhen": specs[p].get("activeWhen"),
                "lockedWhen": specs[p].get("lockedWhen"),
            }
            for p in cand_order
        ]

    return {
        "model_display_name": meta["modelName"] or meta["modelKey"],
        "model_key": meta["modelKey"],
        "tool_key": meta["toolKey"],
        "modality": modality or meta["modality"],
        "vip_required": meta["vipRequired"],
        "modes": modes,
        "excluded_modes": excluded,
        "prompt_max_length": (props.get("prompt") or {}).get("maxLength"),
        "mode_slots": mt_prop.get("items") or {},
        "mixed2video_config": mt_prop.get("mixed2videoConfig"),
        "video_edit_config": mt_prop.get("videoEdit2videoConfig"),
        "settings_by_mode": mode_settings,
        "settings_rules": body.get("settingsRules") or [],
        "rules": body.get("rules") or [],
        "media_constraints": props.get("mediaConstraints") or {},
    }
