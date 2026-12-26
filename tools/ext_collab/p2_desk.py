from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import os
import re
import subprocess
import sys
import threading
import time
import wave
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TYPE_CHECKING
from urllib.parse import urlencode

if TYPE_CHECKING:
    from ext_collab.common import EpisodePaths
else:
    EpisodePaths = Any


P2_AUDIO_TYPES = {".wav"}
_ROOT = Path(__file__).resolve().parents[2]
BATCH_OPS = _ROOT / ".agents/skills/video-recreation/scripts/batch_ops.py"
FLOW_RUNNER = _ROOT / ".agents/skills/video-recreation/scripts/flow_image_runner.py"
BRIDGE = Path(__file__).resolve().parent / "ext_bridge.py"

_IMAGE_BACKENDS = {"flow", "codex", "local"}
_QC_BACKENDS = {"openai_api", "desktop_assist"}
_DEFAULT_QC_MODEL = "gpt-6.3-astra"
_STATUSES = {
    "PLANNED", "GENERATING", "R1_READY", "R1_QC", "R1_APPLIED",
    "R2_REMEDY_PREP", "R2_GENERATING", "R2_QC", "R2_APPLIED",
    "FALLBACK_REQUIRED", "READY_TO_FINALIZE", "FINALIZED",
}
_DEFAULT_CONFIG: dict[str, Any] = {
    "image_backend": None,
    "image_backend_locked": False,
    "qc_backend": "openai_api",
    "qc_model": _DEFAULT_QC_MODEL,
    "qc_thinking_level": None,
    "board_mode": "native",
    "audit_granularity": "segment_then_scene",
    "flow_fallback_policy": "auto",
}


def _resolve_qc_model(backend: str, raw_model: Any) -> str | None:
    if backend != "openai_api":
        return None
    val = raw_model.strip() if isinstance(raw_model, str) else ""
    if not val or val.lower().startswith("gemini"):
        return _DEFAULT_QC_MODEL
    return val
_SAFE_TELEMETRY_KEYS = frozenset({"primary_api"})
_SECRET_KEY = re.compile(
    r"(?i)(?:^|[_\-])(api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"authorization|password|client[_-]?secret|bearer)(?:$|[_\-])"
)
_SECRET_TEXT = re.compile(
    r"""(?ix)
    (
      (?:api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|
         password|client[_-]?secret|token)
      ["']?\s*[:=]\s*["']?
    )
    ([^\s,"';}\]]+)
    """
)
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".avif", ".bmp"}


def _module(name: str) -> Any:
    return importlib.import_module("ext_collab." + name)


def sanitize_text(value: Any) -> str:
    """Always apply a local redaction pass, including if common is unavailable."""
    text = str(value)
    try:
        fn = getattr(_module("common"), "sanitize_text", None)
        if callable(fn):
            text = str(fn(text))
    except Exception:
        pass
    text = _SECRET_TEXT.sub(r"\1[REDACTED]", text)
    text = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/\-=]+",
                  "Bearer [REDACTED]", text)
    text = re.sub(r"\b(?:sk|AIza)[-_A-Za-z0-9]{16,}\b", "[REDACTED]", text)
    for name, secret in tuple(os.environ.items()):
        if _SECRET_KEY.search(name) and len(secret) >= 6:
            text = text.replace(secret, "[REDACTED]")
    return text


def _clean_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(k): (
                "[REDACTED]" if (str(k) not in _SAFE_TELEMETRY_KEYS and _SECRET_KEY.search(str(k)))
                else _clean_value(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, deque)):
        return [_clean_value(item) for item in value]
    if isinstance(value, Path):
        return sanitize_text(value)
    if isinstance(value, str):
        return sanitize_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return sanitize_text(value)


class P2Error(Exception):
    def __init__(
        self, status: int, code: str, details: Any = None
    ) -> None:
        self.status = int(status)
        self.code = sanitize_text(code)
        self.details = _clean_value(details)
        super().__init__(self.code)


def p2_image_roots(paths: EpisodePaths) -> tuple[Path, ...]:
    return (
        paths.handoff_dir, paths.work_dir, paths.analysis_dir,
        paths.delivery_dir, paths.project_dir / "公共资产库",
    )


def p2_audio_roots(paths: EpisodePaths) -> tuple[Path, ...]:
    return paths.delivery_dir / "声线", paths.project_dir / "声线参考"


def _read_json(path: Path, default: Any = None) -> Any:
    """Missing, partially written and invalid JSON are all safe to read."""
    try:
        common = _module("common")
        reader = getattr(common, "read_json", None)
        if callable(reader):
            parameters = inspect.signature(reader).parameters
            kwargs: dict[str, Any] = {}
            if "tolerate_decode_error" in parameters:
                kwargs["tolerate_decode_error"] = True
            if "default" in parameters:
                kwargs["default"] = default
            result = reader(path, **kwargs)
            return default if result is None else result
    except Exception:
        return default
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            return json.load(stream)
    except (OSError, ValueError, UnicodeError):
        return default


def write_json_atomic(path: Path, value: Any) -> None:
    """Atomic replacement, with fsync and no non-atomic JSON write paths."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp"
    )
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _natural(value: Any) -> tuple[Any, ...]:
    return tuple(
        (1, int(part)) if part.isdigit() else (0, part.casefold())
        for part in re.split(r"(\d+)", str(value))
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _number(value: Any, default: float = 0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _cooldown(value: Any) -> int:
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return max(0, int(stamp.timestamp() - time.time()))
        except ValueError:
            pass
    return max(0, int(_number(value) - time.time()))


def _units(document: Any) -> list[dict[str, Any]]:
    if isinstance(document, list):
        return [v for v in document if isinstance(v, dict)]
    if isinstance(document, dict):
        for key in ("jobs", "units", "items", "tasks"):
            if key in document:
                return _units(document[key])
    return []


def _default_run_cmd(
    args: list[str], cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, cwd=str(cwd) if cwd else None,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        check=False,
    )


class P2Desk:
    def __init__(
        self,
        desk: Any,
        *,
        safe_path_fn: Callable[..., Any],
        asset_url_fn: Callable[..., Any],
        runner: Callable[..., Any] | None = None,
    ) -> None:
        self.desk = desk
        self.paths = desk.paths
        self.lock = threading.RLock()
        self.job: dict[str, Any] | None = None
        self.worker: threading.Thread | None = None
        self.logs: deque[dict[str, str]] = deque(maxlen=120)
        self.last_stop: dict[str, Any] | None = None
        self.config_path = self.paths.handoff_dir / "p2_desk_config.json"
        self.voice_review_path = self.paths.work_dir / "voice_human_review.json"
        self._flow_states_cache: tuple[float, dict, str | None] | None = None
        self._voice_stat_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        self.runner = runner if runner is not None else _default_run_cmd
        self._safe_path = safe_path_fn
        self._asset_url = asset_url_fn
        self.autopilot = _module("p2_autopilot").P2Autopilot(self.paths, asset_url=self._image_url)

    def _clean(self, value: Any) -> Any:
        value = _clean_value(value)
        fn = getattr(self.desk, "_clean", None)
        if callable(fn):
            try:
                value = fn(value)
            except Exception:
                pass
        return _clean_value(value)

    def _log(self, text: Any) -> None:
        with self.lock:
            self.logs.append({
                "ts": datetime.now().strftime("%H:%M:%S"),
                "text": sanitize_text(self._clean(str(text))),
            })

    def _event(self, event: str, action: str, batch_id: Any = None) -> None:
        status_map = {"started": "running", "completed": "done", "failed": "error"}
        try:
            fn = _module("agent_board").append_board_event
            fn(
                worker="local_script",
                model="0-token",
                title=f"P2 · {action}",
                task=f"{batch_id or self.paths.episode} ({event})",
                status=status_map.get(event, "info"),
                episode=self.paths.episode,
                stage="P2",
            )
        except Exception:
            pass

    def audio_path(self, raw: str) -> Path:
        try:
            path = Path(self._safe_path(
                raw, p2_audio_roots(self.paths), file=True
            )).resolve()
        except Exception as exc:
            raise P2Error(403, "ASSET_PATH_FORBIDDEN", str(exc)) from None
        if path.suffix.lower() not in P2_AUDIO_TYPES:
            raise P2Error(403, "ASSET_TYPE_FORBIDDEN")
        return path

    def audio_url(self, path: Path) -> str | None:
        try:
            resolved = self.audio_path(str(path))
            return "/api/p2/audio?" + urlencode({"path": str(resolved)})
        except Exception:
            return None

    def _image_url(self, path: Path | str | None) -> str | None:
        if not path:
            return None
        try:
            resolved = Path(self._safe_path(
                str(path), p2_image_roots(self.paths), file=True
            )).resolve()
            if resolved.suffix.lower() not in _IMAGE_EXTENSIONS:
                return None
            return sanitize_text(self._asset_url(resolved))
        except Exception:
            return None

    def _config(self) -> dict[str, Any]:
        saved = _read_json(self.config_path, {})
        config = dict(_DEFAULT_CONFIG)
        if isinstance(saved, dict):
            config.update({k: saved[k] for k in config if k in saved})
        if config["image_backend"] not in _IMAGE_BACKENDS:
            config["image_backend"] = None
        if config["qc_backend"] not in _QC_BACKENDS:
            config["qc_backend"] = "openai_api"
        config["qc_model"] = _resolve_qc_model(config["qc_backend"], config.get("qc_model"))
        config["qc_thinking_level"] = None
        config["image_backend_locked"] = bool(
            config["image_backend"] and self._any_products()
        )
        return config

    def _validate_request(self, body: dict[str, Any]) -> None:
        if not isinstance(body, dict):
            raise P2Error(400, "INVALID_BODY")

        def visit(value: Any, key: str = "") -> None:
            lowered = key.lower().replace("-", "_")
            if lowered in {"force_local", "local_tts", "gpu_tts"} and value:
                raise P2Error(400, "LOCAL_EXECUTION_FORBIDDEN")
            if _SECRET_KEY.search(key) and value:
                raise P2Error(400, "CREDENTIAL_PARAMETERS_FORBIDDEN")
            if isinstance(value, dict):
                for child, item in value.items():
                    visit(item, str(child))
            elif isinstance(value, list):
                for item in value:
                    visit(item, key)
            elif isinstance(value, str):
                text = value.lower().replace("-", "_")
                if (
                    "gemini_api" in text
                    or "generativelanguage.googleapis.com" in text
                    or "aiplatform.googleapis.com" in text
                    or ("gemini" in text and "official" in text)
                    or ("gemini" in lowered and "api" in lowered and value)
                    or ("gemini" in text and lowered in {
                        "api_provider", "official_api", "api_backend",
                    })
                ):
                    raise P2Error(400, "OFFICIAL_API_FORBIDDEN_IN_P2")
                if "--force_local" in text:
                    raise P2Error(400, "LOCAL_EXECUTION_FORBIDDEN")
            elif value and "gemini" in lowered and "api" in lowered:
                raise P2Error(400, "OFFICIAL_API_FORBIDDEN_IN_P2")

        visit(body)
        backend = body.get("qc_backend")
        if backend is not None and backend not in _QC_BACKENDS:
            raise P2Error(400, "INVALID_QC_BACKEND")

    def _write_begin(self, body: dict[str, Any]) -> None:
        self.desk._confirm_writable()
        self._validate_request(body)

    def _ensure_idle(self) -> None:
        if self.job is not None or getattr(self.desk, "job", None):
            raise P2Error(409, "DESK_BUSY")

    def _batch(self, batch_id: Any) -> Path:
        if (
            not isinstance(batch_id, str)
            or not batch_id
            or batch_id in {".", ".."}
            or any(c in batch_id for c in "/\\:\x00")
            or any(ord(c) < 32 for c in batch_id)
        ):
            raise P2Error(400, "INVALID_BATCH_ID")
        try:
            path = Path(self._safe_path(
                str(self.paths.batches_dir / batch_id),
                (self.paths.batches_dir,), file=False,
            )).resolve()
            if path.parent != Path(self.paths.batches_dir).resolve():
                raise ValueError("Batch must be a direct child")
            if not (path / "jobs.json").is_file():
                raise P2Error(404, "BATCH_NOT_FOUND")
            return path
        except P2Error:
            raise
        except Exception as exc:
            raise P2Error(403, "BATCH_PATH_FORBIDDEN", str(exc)) from None

    def _batch_dirs(self) -> list[Path]:
        root = Path(self.paths.batches_dir)
        try:
            result = []
            for child in root.iterdir():
                if child.is_dir() and (child / "jobs.json").is_file():
                    try:
                        result.append(self._batch(child.name))
                    except P2Error:
                        continue
            return sorted(result, key=lambda p: _natural(p.name))
        except OSError:
            return []

    def _products(self, batch: Path) -> bool:
        if (batch / "finalize_receipt.json").is_file():
            return True
        for state_rel in (
            "_flow_work/flow_image_state.json",
            "_flow_work_remedy/flow_image_state.json",
            "codex_bridge_ledger.json",
        ):
            state_doc = _read_json(batch / state_rel, None)
            if isinstance(state_doc, dict):
                for key in ("generated", "units", "completed", "outputs", "items"):
                    val = state_doc.get(key)
                    if isinstance(val, (list, dict)) and len(val) > 0:
                        return True
        try:
            for path in batch.rglob("*"):
                if not path.is_file() or path.suffix.lower() not in _IMAGE_EXTENSIONS:
                    continue
                relative = path.relative_to(batch)
                if any(
                    part.lower() in {"refs", "references", "参考", "inputs"}
                    for part in relative.parts[:-1]
                ):
                    continue
                return True
        except OSError:
            pass
        return False

    def _any_products(self) -> bool:
        return any(self._products(batch) for batch in self._batch_dirs())

    def _backend_used(self, batch: Path) -> str | None:
        for name in (
            "p2_backend.json", "finalize_receipt.json",
            "codex_bridge_ledger.json", "batch_state.json",
        ):
            data = _read_json(batch / name, {})
            if isinstance(data, dict):
                value = data.get("backend_used", data.get("backend"))
                if value in _IMAGE_BACKENDS:
                    return value
        if (batch / "codex_bridge_ledger.json").exists():
            return "codex"
        for work in (batch / "_flow_work", batch / "_flow_work_remedy"):
            if work.is_dir():
                return "flow"
        return None

    def _batch_wave(self, batch: Path) -> int:
        document = _read_json(batch / "jobs.json", {})
        objects = ([document] if isinstance(document, dict) else []) + _units(document)
        for obj in objects:
            value = str(obj.get("wave", "")).lower()
            match = re.fullmatch(r"(?:wave[\s_-]*)?([1-4])", value)
            if match:
                return int(match.group(1))
        text = " ".join(
            str(obj.get("stage", "")) + " " + str(obj.get("unit_id", ""))
            for obj in objects
        )
        for pattern, number in (
            (r"wave[\s_-]*4|_尾帧", 4),
            (r"wave[\s_-]*2|_主体", 2),
            (r"wave[\s_-]*1|_肖像|_母图", 1),
            (r"wave[\s_-]*3|_首帧", 3),
        ):
            if re.search(pattern, text, re.I):
                return number
        return 3

    def _batch_status(self, batch: Path) -> str:
        if (batch / "finalize_receipt.json").is_file():
            receipt = _read_json(batch / "finalize_receipt.json", None)
            if isinstance(receipt, dict) and receipt.get("ok", True) is not False:
                return "FINALIZED"
        if self.job and self.job.get("batch_id") == batch.name:
            action = self.job["action"]
            if action == "batch_generate":
                return "R2_GENERATING" if self.job.get("round") == 2 else "GENERATING"
            if action in {"batch_qc_run", "batch_qc_submit"}:
                return "R2_QC" if self.job.get("round") == 2 else "R1_QC"
            if action == "batch_remedy_prep":
                return "R2_REMEDY_PREP"
        for filename in (
            "batch_state.json", "p2_state.json", "status.json",
            "_flow_work_remedy/state.json", "_flow_work/state.json",
        ):
            data = _read_json(batch / filename, {})
            if isinstance(data, dict):
                status = str(data.get("status", data.get("state", ""))).upper()
                if status in _STATUSES and status != "FINALIZED":
                    return status
        if (batch / "fallback_jobs.json").is_file():
            return "FALLBACK_REQUIRED"
        for round_number in (2, 1):
            if (batch / f"qc_applied_r{round_number}.json").is_file():
                return f"R{round_number}_APPLIED"
        if (batch / "remedy_jobs.json").is_file():
            return "R2_REMEDY_PREP"
        if self._products(batch):
            return "R1_READY"
        return "PLANNED"

    def _flow_account_telemetry(self):
        with self.lock:
            now = time.monotonic()
            if self._flow_states_cache is None or now - self._flow_states_cache[0] >= 5:
                try:
                    accounts = _module("p2_autopilot_planner").read_account_states()
                    self._flow_states_cache = (now, accounts, None)
                except (RuntimeError, ValueError, OSError) as exc:
                    self._flow_states_cache = (now, {}, sanitize_text(exc))
            _, accounts, error = self._flow_states_cache
        result = {"flow_accounts": accounts}
        if error:
            result["flow_accounts_error"] = error
        return result

    def _telemetry(self) -> dict[str, Any]:
        guard: dict[str, Any] = {}
        try:
            fn = _module("agent_board").read_guard_telemetry
            params = inspect.signature(fn).parameters
            kwargs = {}
            if "paths" in params:
                kwargs["paths"] = self.paths
            if "work_dir" in params:
                kwargs["work_dir"] = self.paths.work_dir
            value = fn(**kwargs)
            if isinstance(value, dict):
                guard = value.get("telemetry", value)
        except Exception:
            pass
        primary = guard.get("primary_api", guard.get("openai-compatible-gateway", {}))
        primary = primary if isinstance(primary, dict) else {}
        secondary_api = guard.get("secondary_api", {})
        secondary_api = secondary_api if isinstance(secondary_api, dict) else {}
        home = Path.home() / ".gemini"
        flow = _read_json(home / "flow_image_runner_state.json", {})
        flow = flow if isinstance(flow, dict) else {}
        ledger = _read_json(self.paths.work_dir / "api_call_ledger.json", {})
        global_ledger = _read_json(home / "api_call_ledger.json", {})
        ledger = ledger if isinstance(ledger, dict) else {}
        global_ledger = global_ledger if isinstance(global_ledger, dict) else {}
        calls = ledger.get("calls", [])
        used = ledger.get("used", ledger.get(
            "total_calls", len(calls) if isinstance(calls, list) else 0
        ))
        cooldown = max(
            _number(ledger.get("cooldown_429_sec", 0)),
            _number(global_ledger.get("cooldown_429_sec", 0)),
            _cooldown(ledger.get("cooldown_until", ledger.get("cooldown_429_until", 0))),
            _cooldown(global_ledger.get(
                "cooldown_until", global_ledger.get("cooldown_429_until", 0)
            )),
        )
        lock_file = home / "gflow_single_flight.lock"
        return {
            "primary_api": {
                "active": max(0, int(_number(primary.get(
                    "active", primary.get("active_slots", primary.get("active_requests", 0))
                )))),
                "limit": max(1, int(_number(primary.get(
                    "limit", primary.get("max_concurrency", 100)
                ), 100))),
                "cooldown_sec": max(0, int(_number(primary.get(
                    "cooldown_sec", primary.get("cooldown_remaining_sec", 0)
                )))),
            },
            "secondary_api": {
                "blackout": bool(secondary_api.get("blackout", secondary_api.get("is_peak_banned", False))),
                "window_bj": str(secondary_api.get("window_bj", secondary_api.get("window_label", "configurable_peak_window"))),
            },
            "flow": {
                "single_flight_locked": lock_file.exists() or bool(
                    self.job and self.job.get("action") == "batch_generate"
                    and self._config_backend_only() == "flow"
                ),
                "tokens_10m": int(_number(flow.get("tokens_10m", 0))),
                "tokens_10m_limit": int(_number(flow.get("tokens_10m_limit", 8), 8)),
                "daily_calls": int(_number(flow.get("daily_calls", 0))),
                "daily_soft_rest": int(_number(flow.get("daily_soft_rest", 80), 80)),
                "project_tiles": int(_number(flow.get("project_tiles", 0))),
                "project_tile_limit": int(_number(flow.get("project_tile_limit", 100), 100)),
            },
            **self._flow_account_telemetry(),
            "local_quota": {
                "used": max(0, int(_number(used))),
                "hard_cap": 60,
                "cooldown_429_sec": max(0, int(cooldown)),
            },
            "colab_reminder": {
                "active_job": bool(guard.get("colab_reminder", {}).get(
                    "active_job", False
                )) if isinstance(guard.get("colab_reminder"), dict) else False,
                "note": "作业结束必核验 Active assignments: 0",
            },
        }

    def _config_backend_only(self) -> Any:
        config = _read_json(self.config_path, {})
        return config.get("image_backend") if isinstance(config, dict) else None

    def _voice_file_meta(self, path: Path) -> dict[str, Any]:
        key = str(path)
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return {"sample_rate": None, "duration_sec": None, "sha256": None}
        cached = self._voice_stat_cache.get(key)
        if cached and cached[0] == sig[0] and cached[1] == sig[1]:
            return cached[2]
        meta: dict[str, Any] = {"sample_rate": None, "duration_sec": None, "sha256": None}
        try:
            with wave.open(str(path), "rb") as audio:
                meta["sample_rate"] = audio.getframerate()
                meta["duration_sec"] = round(
                    audio.getnframes() / max(1, audio.getframerate()), 3
                )
        except (OSError, EOFError, wave.Error):
            pass
        try:
            meta["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest().lower()
        except OSError:
            pass
        if len(self._voice_stat_cache) >= 128:
            self._voice_stat_cache.clear()
        self._voice_stat_cache[key] = (sig[0], sig[1], meta)
        return meta

    @staticmethod
    def _parse_voice_identity(filename: str, record: dict[str, Any]) -> tuple[str, str, str]:
        char_id = str(record.get("role_id") or record.get("char_id") or "").strip()
        character = str(record.get("character") or record.get("speaker") or "").strip()
        kind = str(record.get("voice_mode") or record.get("kind") or "").strip()
        m = re.match(r"^(?:([A-Za-z]+\d+)_)?(.+?)_(心声|说话)_声线参考\.wav$", filename)
        if m:
            if not char_id and m.group(1):
                char_id = m.group(1)
            if not character and m.group(2):
                character = m.group(2)
            if not kind and m.group(3):
                kind = m.group(3)
        if not kind:
            kind = "心声" if "心声" in filename else "说话"
        if not character:
            character = Path(filename).stem
        return char_id or "角色", character, kind

    def _voice(self) -> dict[str, Any]:
        manifest_path: Path | None = None
        manifest: Any = {}
        episode_dir = getattr(self.paths, "episode_dir", self.paths.work_dir.parent)
        manifest_candidates = (
            self.paths.delivery_dir / "声线" / "声线母本批准清单.json",
            self.paths.work_dir / "声线母本批准清单.json",
            self.paths.project_dir / "中间文件" / "索引与制作记录" / "声线母本批准清单.json",
            self.paths.project_dir / "声线参考" / "声线母本批准清单.json",
            Path(episode_dir) / "声线母本批准清单.json",
            self.paths.analysis_dir / "声线母本批准清单.json",
            self.paths.delivery_dir / "声线母本批准清单.json",
        )
        for candidate in manifest_candidates:
            if candidate.is_file():
                manifest_path = candidate
                manifest = _read_json(candidate, {})
                break
        records = _units(manifest)
        if not records and isinstance(manifest, dict):
            for key in ("records", "voice_refs", "voices", "approved_voices", "声线"):
                if key in manifest:
                    records = _units(manifest[key])
                    break
        manifest_status_ok = (
            isinstance(manifest, dict)
            and str(manifest.get("status", "")).strip().upper()
            in {"VOICE_REF_APPROVED", "APPROVED", "PASSED"}
        )
        manifest_episode = (
            str(manifest.get("episode")).strip()
            if isinstance(manifest, dict) and manifest.get("episode")
            else None
        )
        human_reviews_doc = _read_json(self.voice_review_path, {})
        human_reviews = (
            human_reviews_doc.get("items", {})
            if isinstance(human_reviews_doc, dict)
            and isinstance(human_reviews_doc.get("items"), dict)
            else {}
        )
        files: dict[str, Path] = {}
        for root in p2_audio_roots(self.paths):
            try:
                for path in root.glob("*.wav"):
                    resolved = self.audio_path(str(path))
                    files[str(resolved)] = resolved
            except OSError:
                continue
        for record in records:
            raw = record.get("path", record.get("audio_path", record.get("wav_path")))
            if raw:
                path = Path(str(raw))
                if not path.is_absolute() and manifest_path:
                    path = manifest_path.parent / path
                try:
                    resolved = self.audio_path(str(path))
                    files[str(resolved)] = resolved
                except P2Error:
                    pass
        items = []
        for path in sorted(files.values(), key=lambda p: _natural(p.name)):
            record = next((
                item for item in records
                if (
                    str(item.get("file_name") or item.get("file") or "") == path.name
                    or Path(str(item.get("path", item.get(
                        "audio_path", item.get("wav_path", "")
                    )))).name == path.name
                )
            ), {})
            meta = self._voice_file_meta(path)
            live_sha = meta["sha256"]
            char_id, character, kind = self._parse_voice_identity(path.name, record)
            approved_sha = record.get("approved_sha256") or record.get("sha256")
            if "passed" in record:
                passed = bool(record.get("passed"))
            elif record and manifest_status_ok:
                passed = True
            else:
                passed = False
            if approved_sha:
                passed = bool(
                    passed
                    and live_sha
                    and live_sha == str(approved_sha).strip().lower()
                )
            if passed and meta["sample_rate"] != 48000:
                passed = False
            rev = human_reviews.get(path.name)
            rev_valid = (
                isinstance(rev, dict)
                and rev.get("decision") in {"approved", "rejected", "pending"}
                and bool(live_sha)
                and str(rev.get("sha256") or "").lower() == live_sha
            )
            human_status = str(rev["decision"]) if rev_valid else "pending"
            human_note = str(rev.get("note") or "") if rev_valid else ""
            human_reviewed_at = rev.get("updated_at") if rev_valid else None
            item: dict[str, Any] = {
                "name": path.name,
                "path": str(path),
                "char_id": char_id,
                "character": character,
                "kind": kind,
                "audio_url": self.audio_url(path),
                "sample_rate": meta["sample_rate"],
                "duration_sec": meta["duration_sec"],
                "silence_ratio": record.get("silence_ratio"),
                "approved_sha256": approved_sha,
                "sha256_short": live_sha[:12] if live_sha else None,
                "passed": passed,
                "audit_passed": passed,
                "human_status": human_status,
                "human_note": human_note,
                "human_reviewed_at": human_reviewed_at,
            }
            items.append(item)
        approved = bool(
            manifest_path and items
            and all(i["passed"] and i["sample_rate"] == 48000 for i in items)
        )
        human_approved_count = sum(1 for i in items if i["human_status"] == "approved")
        human_rejected_count = sum(1 for i in items if i["human_status"] == "rejected")
        return {
            "approved": approved,
            "manifest_exists": manifest_path is not None,
            "manifest_path": str(manifest_path) if manifest_path else None,
            "manifest_episode": manifest_episode,
            "human_approved_count": human_approved_count,
            "human_rejected_count": human_rejected_count,
            "human_total_count": len(items),
            "all_human_approved": bool(items) and human_approved_count == len(items),
            "items": items,
        }

    def _find_artifact(self, name: str) -> Path | None:
        for directory in (
            self.paths.work_dir, self.paths.analysis_dir, self.paths.handoff_dir,
            getattr(self.paths, "episode_dir", self.paths.work_dir.parent),
        ):
            candidate = Path(directory) / name
            if candidate.is_file():
                return candidate
        return None

    def _phase(
        self, batches: list[Path], voice: dict[str, Any]
    ) -> dict[str, Any]:
        checkpoint = _read_json(self.paths.work_dir / "phase_checkpoint.json", {})
        checkpoint = checkpoint if isinstance(checkpoint, dict) else {}
        nested = checkpoint.get("phase_status", checkpoint)
        nested = nested if isinstance(nested, dict) else checkpoint
        current = str(nested.get(
            "current_phase", nested.get("phase", "")
        ))
        required = (
            "待生图帧清单.json", "style_and_cast.json",
            "cuts.csv", "当前制作审核分类.json",
        )
        missing = [name for name in required if self._find_artifact(name) is None]
        evidence = not missing
        p1_gate = evidence and nested.get("p1_gate_passed", True) is not False
        if current.startswith("P1_"):
            p1_gate = False
        finalized = bool(batches) and all(
            self._batch_status(batch) == "FINALIZED" for batch in batches
        )
        p3_ready = bool(p1_gate and voice["approved"] and finalized)
        if not current:
            if not p1_gate:
                current = "P1_GATE"
            elif not batches:
                current = "P2_PLAN_BATCHES"
            elif p3_ready:
                current = "P3_DELIVERY_VERIFY"
            else:
                current = "P2_WAVE_GENERATION"
        if current.startswith("P3_") and not p3_ready:
            current = "P2_RUN_BATCHES" if batches else "P2_PLAN_BATCHES"
        reason = None
        if not p1_gate:
            reason = "P1 门禁未通过" + (": " + "、".join(missing) if missing else "")
        elif not voice["approved"]:
            reason = "48kHz 声线母本尚未批准"
        return {
            "current_phase": current,
            "p1_gate_passed": bool(p1_gate),
            "p3_ready": p3_ready,
            "blocking_reason": reason,
        }

    def state(self) -> dict[str, Any]:
        with self.lock:
            config = self._config()
            batches = self._batch_dirs()
            voice = self._voice()
            phase = self._phase(batches, voice)
            waves = [
                {"wave": 1, "label": "Wave 1 · 肖像与场景母图", "unlocked": False, "batches": []},
                {"wave": 2, "label": "Wave 2 · 角色主体母图", "unlocked": False, "batches": []},
                {"wave": 3, "label": "Wave 3 · 分镜首帧", "unlocked": False, "batches": []},
                {"wave": 4, "label": "Wave 4 · 按需分镜尾帧", "unlocked": False, "batches": []},
            ]
            for batch in batches:
                number = self._batch_wave(batch)
                waves[number - 1]["batches"].append({
                    "batch_id": batch.name,
                    "wave": number,
                    "status": self._batch_status(batch),
                    "backend_used": self._backend_used(batch),
                    "unit_count": len(_units(_read_json(batch / "jobs.json", {}))),
                })
            sheet1 = self.paths.work_dir / "人物肖像二列核验表_wave1.jpg"
            sheet2 = self.paths.work_dir / "人物原型三列对照表_wave2.jpg"

            def complete(number: int) -> bool:
                entries = waves[number - 1]["batches"]
                return bool(entries) and all(v["status"] == "FINALIZED" for v in entries)

            unlock1 = complete(1) and sheet1.is_file()
            unlock2 = complete(2) and sheet2.is_file()
            waves[0]["unlocked"] = bool(
                phase["p1_gate_passed"] and config["image_backend"]
            )
            waves[1]["unlocked"] = unlock1
            waves[2]["unlocked"] = unlock2
            waves[3]["unlocked"] = unlock2 and complete(3)
            stage_a = {
                "wave1_unlocked": unlock1,
                "wave1_sheet_url": self._image_url(sheet1),
                "wave2_unlocked": unlock2,
                "wave2_sheet_url": self._image_url(sheet2),
                "char_sheets": [],
            }
            try:
                stage_a["char_sheets"] = [
                    {"name": p.name, "preview_url": self._image_url(p)}
                    for p in sorted(
                        (self.paths.work_dir / "角色合集缓存").glob("合集_*.png"),
                        key=lambda p: _natural(p.name),
                    )
                ]
            except OSError:
                pass
            busy = bool(self.job or getattr(self.desk, "job", None))
            job = self.job or {}
            elapsed = max(0, int(time.monotonic() - job.get("_monotonic", time.monotonic())))
            pipeline = [
                {
                    "id": "p2_entry", "label": "入口与渠道",
                    "status": "done" if phase["p1_gate_passed"] and config["image_backend"] else "awaiting",
                    "detail": phase["blocking_reason"] or "明确锁定 B 类生图渠道",
                },
                {
                    "id": "p2_voice", "label": "48kHz 声线",
                    "status": "done" if voice["approved"] else "pending",
                    "detail": "核验批准清单、实时采样率与文件哈希",
                },
                {
                    "id": "p2_plan", "label": "分波物化",
                    "status": "done" if batches else "pending",
                    "detail": f"已发现 {len(batches)} 个批次",
                },
                {
                    "id": "p2_wave1", "label": "Wave 1 母图",
                    "status": "done" if unlock1 else "pending",
                    "detail": "全部归位后核验二列对照表",
                },
                {
                    "id": "p2_wave2", "label": "Wave 2 主体",
                    "status": "done" if unlock2 else "pending",
                    "detail": "全部归位后核验三列对照表",
                },
                {
                    "id": "p2_wave34", "label": "Wave 3/4 分镜",
                    "status": "done" if complete(3) and (
                        not waves[3]["batches"] or complete(4)
                    ) else "pending",
                    "detail": "首帧与按需尾帧独立审核",
                },
                {
                    "id": "p2_deliver", "label": "归位交接 P3",
                    "status": "done" if phase["p3_ready"] else "pending",
                    "detail": "仅依据真实归位回执开放 P3",
                },
            ]
            episode = getattr(self.paths, "episode", None)
            if episode is None:
                episode = getattr(self.paths, "episode_name", self.paths.work_dir.name)
            return self._clean({
                "ok": True, "episode": str(episode),
                "work_dir": str(self.paths.work_dir),
                "read_only": bool(getattr(self.desk, "read_only", False)),
                "phase_status": phase, "config": config,
                "pipeline": pipeline, "telemetry": self._telemetry(),
                "voice": voice, "stage_a": stage_a, "waves": waves,
                "busy": busy,
                "active_job": {
                    "action": job.get("action"),
                    "batch_id": job.get("batch_id"),
                    "started_at": job.get("started_at"),
                    "elapsed_sec": elapsed if job else 0,
                },
                "last_stop": self.last_stop, "logs": list(self.logs),
            })

    def _file_url(self, batch: Path, raw: Any) -> str | None:
        if not raw:
            return None
        path = Path(str(raw))
        return self._image_url(path if path.is_absolute() else batch / path)

    def _handoff(self, batch: Path, backend: str, round_number: int) -> dict[str, Any]:
        jobs_file = batch / ("remedy_jobs.json" if round_number == 2 else "jobs.json")
        jobs = _units(_read_json(jobs_file, {}))
        pending = []
        for job in jobs:
            output = job.get("output_path", job.get("output"))
            exists = False
            if isinstance(output, str):
                path = Path(output)
                path = path if path.is_absolute() else batch / path
                try:
                    safe = Path(self._safe_path(
                        str(path), p2_image_roots(self.paths), file=True
                    ))
                    exists = safe.is_file()
                except Exception:
                    pass
            if not exists:
                pending.append({
                    "unit_id": str(job.get("unit_id", job.get("id", ""))),
                    "output_path": output,
                    "aspect_ratio": job.get("aspect_ratio"),
                    "remake_profile": job.get("remake_profile"),
                })
        common = {
            "backend": backend, "batch_id": batch.name, "round": round_number,
            "jobs_file": str(jobs_file), "pending_units": pending,
            "author_agent_required": True, "direct_execution": False,
        }
        if backend == "codex":
            ledger_path = batch / "codex_bridge_ledger.json"
            ledger = _read_json(ledger_path, {})
            common.update({
                "exclusive_executor": "AGY codex_image_bridge MCP",
                "command": (
                    "codex_generate_batch(jobs_file="
                    + json.dumps(str(jobs_file), ensure_ascii=False)
                    + ", concurrency=4)"
                ),
                "concurrency": 4,
                "ledger": {
                    "path": str(ledger_path),
                    "exists": ledger_path.is_file(),
                    "summary": ledger if isinstance(ledger, dict) else {},
                },
            })
        else:
            quota = self._telemetry()["local_quota"]
            remaining = max(0, 60 - quota["used"])
            common.update({
                "exclusive_executor": "AGY image-generator",
                "concurrency": min(2, remaining),
                "single_call_hard_lock": {
                    "required": True,
                    "path": str(self.paths.work_dir / ".p2_local_api_call.lock"),
                    "acquisition": "atomic O_CREAT|O_EXCL; release in finally",
                    "scope": "one provider invocation per reservation",
                },
                "quota_reserve": {
                    "command": "quota-reserve",
                    "required_before_each_call": True,
                    "ledger_path": str(self.paths.work_dir / "api_call_ledger.json"),
                    "hard_cap": 60,
                    "fail_closed": True,
                },
                "quota_reconcile": {
                    "command": "quota-reconcile",
                    "required_after_each_call": True,
                    "include_failed_calls": True,
                    "global_429_cooldown_required": True,
                },
                "quota": {**quota, "remaining": remaining},
                "dispatch_allowed": remaining > 0 and quota["cooldown_429_sec"] == 0,
                "note": "本工作台不代调 API；执行器必须真实完成额度预留与对账。",
            })
        return self._clean(common)

    def batch_detail(self, batch_id: str) -> dict[str, Any]:
        with self.lock:
            batch = self._batch(batch_id)
            document = _read_json(batch / "jobs.json", {})
            metadata = _read_json(batch / "p2_backend.json", {})
            metadata = metadata if isinstance(metadata, dict) else {}
            backend = self._backend_used(batch)
            status = self._batch_status(batch)
            round_number = 2 if (
                status.startswith("R2") or (batch / "remedy_jobs.json").exists()
            ) else 1
            reviews: dict[int, dict[str, Any]] = {1: {}, 2: {}}
            for number in (1, 2):
                directory = self.paths.handoff_dir / "p2_qc" / batch.name / f"round{number}"
                try:
                    for path in sorted(directory.glob("page_*_review.json")):
                        data = _read_json(path, {})
                        for record in _units(data):
                            reviews[number][str(record.get("unit_id", ""))] = record
                except OSError:
                    pass
            units = []
            for entry in _units(document):
                unit_id = str(entry.get("unit_id", entry.get("id", "")))
                prompt = str(entry.get("prompt", entry.get("prompt_text", "")))
                refs_raw = entry.get("refs", entry.get("references", []))
                if isinstance(refs_raw, dict):
                    refs_raw = [
                        {"slot": key, "path": value}
                        for key, value in refs_raw.items()
                    ]
                if not isinstance(refs_raw, list):
                    refs_raw = []
                refs = []
                for index, ref in enumerate(refs_raw):
                    ref = ref if isinstance(ref, dict) else {"path": ref}
                    refs.append({
                        "slot": ref.get("slot", index + 1),
                        "role": ref.get("role"),
                        "preview_url": self._file_url(
                            batch, ref.get("path", ref.get("image_path"))
                        ),
                    })
                candidates = []
                for index, candidate in enumerate(entry.get("candidates", []) or []):
                    if isinstance(candidate, dict):
                        raw = candidate.get("path", candidate.get("output_path"))
                        candidate_index = candidate.get("index", index + 1)
                    else:
                        raw = candidate
                        candidate_index = index + 1
                    candidates.append({
                        "index": candidate_index,
                        "preview_url": self._file_url(batch, raw),
                    })
                units.append({
                    "unit_id": unit_id,
                    "segment_key": entry.get("segment_key"),
                    "continuity_group": entry.get("continuity_group"),
                    "aspect_ratio": entry.get("aspect_ratio") or (document.get("aspect_ratio") if isinstance(document, dict) else None),
                    "remake_profile": entry.get("remake_profile") or (document.get("remake_profile") if isinstance(document, dict) else None),
                    "prompt_preview": prompt[:1200],
                    "prompt_sha256": entry.get("prompt_sha256") or hashlib.sha256(
                        prompt.encode("utf-8")
                    ).hexdigest(),
                    "refs_sha256": entry.get("refs_sha256") or hashlib.sha256(
                        json.dumps(refs_raw, sort_keys=True, ensure_ascii=False).encode("utf-8")
                    ).hexdigest(),
                    "refs": refs,
                    "pick_grid_url": self._file_url(batch, entry.get("pick_grid_path")),
                    "candidates": candidates,
                    "initial_url": self._file_url(
                        batch, entry.get("initial_path", entry.get("output_path"))
                    ),
                    "remedy_url": self._file_url(batch, entry.get("remedy_path")),
                    "terminal_flow_error": entry.get("terminal_flow_error"),
                    "review_r1": reviews[1].get(unit_id),
                    "review_r2": reviews[2].get(unit_id),
                })
            strips = []
            try:
                for path in sorted(batch.glob("**/*continuity*.jpg"), key=lambda p: _natural(p.name)):
                    strips.append({"scene": path.stem, "preview_url": self._image_url(path)})
            except OSError:
                pass
            contact = None
            for name in ("contact.jpg", "contact_sheet.jpg", "contact.png", "批次联系表.jpg"):
                contact = self._image_url(batch / name)
                if contact:
                    break
            next_commands = []
            if status != "FINALIZED":
                next_commands.append({
                    "PLANNED": "batch_generate",
                    "R1_READY": "batch_qc_run",
                    "R1_APPLIED": "batch_remedy_prep",
                    "R2_REMEDY_PREP": "batch_generate",
                    "R2_APPLIED": "batch_finalize",
                    "FALLBACK_REQUIRED": "batch_extract_fallback",
                    "READY_TO_FINALIZE": "batch_finalize",
                }.get(status, "batch_contact"))
            return self._clean({
                "ok": True, "batch_id": batch.name,
                "wave": self._batch_wave(batch), "status": status,
                "round": round_number, "backend_used": backend,
                "author_agent": metadata.get("author_agent"),
                "author_run_id": metadata.get("author_run_id"),
                "contact_url": contact, "continuity_strips": strips,
                "agy_handoff": self._handoff(batch, backend, round_number)
                if backend in {"codex", "local"} and status != "FINALIZED" else None,
                "next_commands": next_commands, "units": units,
            })

    def _stop(
        self, action: str, batch_id: Any, code: str, message: Any,
        exit_code: int | None = None, stderr: Any = "",
    ) -> None:
        with self.lock:
            self.last_stop = self._clean({
                "code": code, "action": action, "batch_id": batch_id,
                "exit_code": exit_code, "message": str(message),
                "stderr_tail": str(stderr)[-6000:], "at": _now(),
            })
        self._log(f"{action}: {code}: {message}")

    def _run(self, args: list[str], action: str, batch_id: Any = None) -> Any:
        if any("--force-local" in str(arg).lower() for arg in args):
            raise P2Error(400, "LOCAL_EXECUTION_FORBIDDEN")
        self._log("执行: " + subprocess.list2cmdline(args))
        try:
            result = self.runner(args, cwd=_ROOT)
        except Exception as exc:
            self._stop(action, batch_id, "SUBPROCESS_START_FAILED", exc)
            raise P2Error(500, "SUBPROCESS_START_FAILED", str(exc)) from None
        if isinstance(result, dict):
            code = result.get("returncode", result.get("exit_code"))
            stdout, stderr = result.get("stdout", ""), result.get("stderr", "")
        elif isinstance(result, int):
            code, stdout, stderr = result, "", ""
        else:
            code = getattr(result, "returncode", None)
            stdout = getattr(result, "stdout", "")
            stderr = getattr(result, "stderr", "")
        if code is None:
            self._stop(action, batch_id, "INVALID_RUNNER_RESULT", "Missing exit code")
            raise P2Error(500, "INVALID_RUNNER_RESULT")
        if stdout:
            self._log(str(stdout)[-6000:])
        if int(code) != 0:
            self._stop(
                action, batch_id, "SUBPROCESS_FAILED",
                f"子进程退出码 {code}", int(code), stderr,
            )
            raise P2Error(502, "SUBPROCESS_FAILED", self.last_stop)
        if stderr:
            self._log(str(stderr)[-6000:])
        return result

    def _start(
        self, action: str, body: dict[str, Any], task: Callable[[], Any]
    ) -> tuple[dict[str, Any], int]:
        with self.lock:
            self._ensure_idle()
            batch_id = body.get("batch_id")
            job = {
                "action": action, "batch_id": batch_id,
                "started_at": _now(), "_monotonic": time.monotonic(),
                "round": self._round(body),
            }
            self.job = job

            def work() -> None:
                self._event("started", action, batch_id)
                self._log(f"{action} 开始")
                try:
                    task()
                except Exception as exc:
                    if not (
                        isinstance(exc, P2Error)
                        and exc.code in {"SUBPROCESS_FAILED", "SUBPROCESS_START_FAILED"}
                    ):
                        self._stop(
                            action, batch_id,
                            exc.code if isinstance(exc, P2Error) else "ACTION_FAILED",
                            str(exc),
                        )
                    self._event("failed", action, batch_id)
                else:
                    self._log(f"{action} 完成")
                    self._event("completed", action, batch_id)
                finally:
                    with self.lock:
                        if self.job is job:
                            self.job = None

            self.worker = threading.Thread(
                target=work, name=f"p2-{action}", daemon=True
            )
            try:
                self.worker.start()
            except Exception:
                self.job = None
                self.worker = None
                raise
            return self._clean({
                "ok": True, "accepted": True, "busy": True, "action": action,
                "mode": "async",
            }), 202

    def _round(self, body: dict[str, Any]) -> int:
        value = body.get("round", 1)
        if str(value) not in {"1", "2"}:
            raise P2Error(400, "INVALID_ROUND")
        return int(value)

    def _script(
        self, script: Path, command: str, extra: list[str] | None = None
    ) -> list[str]:
        if script not in {BATCH_OPS, FLOW_RUNNER, BRIDGE}:
            raise P2Error(400, "SCRIPT_FORBIDDEN")
        return [sys.executable, "-X", "utf8", str(script), command] + (extra or [])

    def _batch_command(
        self, action: str, command: str, body: dict[str, Any],
        *, round_arg: bool = False,
    ) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        batch = self._batch(body.get("batch_id"))
        extra = ["--work-dir", str(self.paths.work_dir), "--batch-dir", str(batch)]
        if round_arg:
            extra += ["--round", str(self._round(body))]
        return self._start(
            action, body,
            lambda: self._run(self._script(BATCH_OPS, command, extra), action, batch.name),
        )

    def _internal(
        self, module_name: str, function_name: str, values: dict[str, Any]
    ) -> Any:
        try:
            fn = getattr(_module(module_name), function_name)
        except (ImportError, AttributeError) as exc:
            raise P2Error(501, "INTERNAL_OPERATION_UNAVAILABLE", str(exc)) from None
        signature = inspect.signature(fn)
        kwargs = {}
        for name, parameter in signature.parameters.items():
            if parameter.kind in {
                inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL,
            }:
                continue
            if parameter.kind == inspect.Parameter.POSITIONAL_ONLY:
                raise P2Error(501, "INTERNAL_SIGNATURE_UNSUPPORTED", function_name)
            if name in values:
                kwargs[name] = values[name]
            elif parameter.default is inspect.Parameter.empty:
                raise P2Error(
                    501, "INTERNAL_SIGNATURE_UNSUPPORTED",
                    {"operation": function_name, "missing_parameter": name},
                )
        result = fn(**kwargs)
        if isinstance(result, dict) and result.get("ok") is False:
            raise P2Error(422, "INTERNAL_OPERATION_FAILED", result)
        return result

    def update_config(self, body: dict[str, Any]) -> dict[str, Any]:
        self._write_begin(body)
        patch = body.get("config", body)
        if not isinstance(patch, dict):
            raise P2Error(400, "INVALID_CONFIG")
        self._validate_request(patch)
        with self.lock:
            self._ensure_idle()
            config = self._config()
            if "image_backend" in patch:
                backend = patch["image_backend"]
                if backend not in _IMAGE_BACKENDS and backend is not None:
                    raise P2Error(400, "INVALID_IMAGE_BACKEND")
                if backend != config["image_backend"] and self._any_products():
                    raise P2Error(409, "BACKEND_LOCKED")
                config["image_backend"] = backend
            if "qc_backend" in patch:
                if patch["qc_backend"] not in _QC_BACKENDS:
                    raise P2Error(400, "INVALID_QC_BACKEND")
                config["qc_backend"] = patch["qc_backend"]
            for key, allowed in (
                ("board_mode", {"native", "board"}),
                ("audit_granularity", {"segment_then_scene", "scene"}),
                ("flow_fallback_policy", {"auto", "nano3", "nano-pro", "nano2"}),
            ):
                if key in patch:
                    if patch[key] not in allowed:
                        raise P2Error(400, "INVALID_CONFIG", {"field": key})
                    config[key] = patch[key]
            if "qc_model" in patch:
                raw_model = patch["qc_model"]
                if raw_model is None or str(raw_model).strip() == "":
                    config["qc_model"] = None
                elif isinstance(raw_model, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,120}", raw_model.strip()):
                    config["qc_model"] = raw_model.strip()
                else:
                    raise P2Error(400, "INVALID_CONFIG", {"field": "qc_model"})
            config["qc_model"] = _resolve_qc_model(config["qc_backend"], config.get("qc_model"))
            config["qc_thinking_level"] = None
            write_json_atomic(self.config_path, self._clean(config))
            return self._clean({"ok": True, "config": config})

    def voice_build(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        provider = str(body.get("provider", "colab")).strip().lower()
        if provider not in {"colab", "remote"}:
            raise P2Error(400, "REMOTE_VOICE_PROVIDER_REQUIRED")
        gpu = str(body.get("gpu", "L4")).strip().upper()
        if gpu not in {"L4", "A100", "H200"}:
            raise P2Error(400, "INVALID_GPU", {"gpu": gpu})
        args = self._script(BATCH_OPS, "build-voice-colab", [
            "--project-root", str(self.paths.project_dir),
            "--episode", str(self.paths.episode),
            "--stage", "voice-ref",
            "--gpu", gpu,
        ])
        return self._start("voice_build", body, lambda: self._run(args, "voice_build"))

    def voice_audit(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        args = self._script(BATCH_OPS, "voice-audit", [
            "--project-root", str(self.paths.project_dir),
            "--episode", str(self.paths.episode),
        ])
        return self._start("voice_audit", body, lambda: self._run(args, "voice_audit"))

    def voice_review(self, body: dict[str, Any]) -> dict[str, Any]:
        """Record human audition approval/rejection bound to each WAV's live SHA-256 (never bypasses voice-audit)."""
        self._write_begin(body)
        decision = str(body.get("decision", "approved")).strip().lower()
        if decision not in {"approved", "rejected", "pending"}:
            raise P2Error(400, "INVALID_VOICE_DECISION", {"decision": decision})
        note = sanitize_text(str(body.get("note") or "").strip())[:400]
        apply_all = bool(body.get("all"))
        target_name = str(body.get("name") or "").strip()
        if not apply_all and not target_name:
            raise P2Error(400, "VOICE_NAME_REQUIRED")
        with self.lock:
            voice_state = self._voice()
            targets = (
                voice_state["items"]
                if apply_all
                else [item for item in voice_state["items"] if item["name"] == target_name]
            )
            if not targets:
                raise P2Error(404, "VOICE_ITEM_NOT_FOUND", {"name": target_name})
            doc = _read_json(self.voice_review_path, {})
            if not isinstance(doc, dict):
                doc = {}
            entries = doc.get("items") if isinstance(doc.get("items"), dict) else {}
            now = _now()
            updated_names: list[str] = []
            for item in targets:
                meta = self._voice_file_meta(Path(item["path"]))
                sha = meta.get("sha256")
                if not sha:
                    continue
                if decision == "pending":
                    entries.pop(item["name"], None)
                else:
                    entries[item["name"]] = {
                        "decision": decision,
                        "sha256": sha,
                        "sample_rate": meta.get("sample_rate"),
                        "duration_sec": meta.get("duration_sec"),
                        "note": note,
                        "updated_at": now,
                    }
                updated_names.append(item["name"])
            write_json_atomic(
                self.voice_review_path,
                self._clean({"version": 1, "episode": str(self.paths.episode), "updated_at": now, "items": entries}),
            )
            action_label = {"approved": "人工试听通过", "rejected": "退回重做", "pending": "重置待听"}[decision]
            summary_target = f"全部 {len(updated_names)} 条声线" if apply_all else target_name
            self._log(f"声线试听审核：{summary_target} → {action_label}" + (f"（{note}）" if note else ""))
            if decision == "rejected":
                try:
                    self.desk.escalate_to_agy({
                        "source": "p2_voice",
                        "stage": "p2_voice",
                        "error_code": "VOICE_HUMAN_REJECTED",
                        "reason": f"人工试听退回声线：{summary_target}",
                        "message": note or f"声线 {summary_target} 人工试听未通过，需要 Colab 重新建声。",
                    })
                except Exception:
                    pass
            return self._clean({
                "ok": True,
                "decision": decision,
                "updated": updated_names,
                "voice": self._voice(),
            })

    def voice_approve_and_audit(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        """Mark all current 48kHz voice refs as human-approved and immediately run formal voice-audit."""
        self._write_begin(body)
        self.voice_review({"all": True, "decision": "approved", "note": str(body.get("note") or "")})
        return self.voice_audit(body)

    def plan_batches(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        phase = self._phase(self._batch_dirs(), self._voice())
        if not phase["p1_gate_passed"]:
            raise P2Error(409, "P1_GATE_NOT_PASSED", phase)
        args = self._script(BATCH_OPS, "plan-batches", [
            "--work-dir", str(self.paths.work_dir),
        ])
        return self._start("plan_batches", body, lambda: self._run(args, "plan_batches"))

    def stage_a_prototype_sheet(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        stage = str(body.get("stage", "wave1")).strip().lower()
        if stage not in {"wave1", "wave2"}:
            raise P2Error(400, "INVALID_STAGE", {"stage": stage})
        output_name = (
            "人物肖像二列核验表_wave1.jpg"
            if stage == "wave1"
            else "人物原型三列对照表_wave2.jpg"
        )
        args = self._script(BATCH_OPS, "prototype-sheet", [
            "--stage", stage,
            "--refs-dir", str(self.paths.project_dir / "公共资产库" / "原型参考照片" / "ref_prepared"),
            "--chars-dir", str(self.paths.delivery_dir / "人物"),
            "--output", str(self.paths.work_dir / output_name),
        ])
        return self._start(
            "stage_a_prototype_sheet", body,
            lambda: self._run(args, "stage_a_prototype_sheet"),
        )

    def stage_a_char_sheets(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        bg = str(body.get("bg", "white")).strip().lower()
        if bg not in {"white", "transparent"}:
            raise P2Error(400, "INVALID_BG", {"bg": bg})
        extra = ["--work-dir", str(self.paths.work_dir)]
        if bg == "transparent":
            extra += ["--bg", "transparent"]
        args = self._script(BATCH_OPS, "build-char-sheets", extra)
        return self._start(
            "stage_a_char_sheets", body,
            lambda: self._run(args, "stage_a_char_sheets"),
        )

    def batch_generate(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        with self.lock:
            self._ensure_idle()
            config = self._config()
            backend = config["image_backend"]
            if backend is None:
                raise P2Error(409, "BACKEND_NOT_LOCKED")
            batch = self._batch(body.get("batch_id"))
            requested = body.get("image_backend", body.get("backend", backend))
            used = self._backend_used(batch)
            if requested != backend or (used is not None and used != backend):
                raise P2Error(409, "MIXED_BACKEND_FORBIDDEN")
            if used is None and self._products(batch):
                raise P2Error(409, "MIXED_BACKEND_FORBIDDEN", "Existing output has no backend provenance")
            if self._batch_status(batch) == "FINALIZED":
                raise P2Error(409, "BATCH_ALREADY_FINALIZED")
            number = self._round(body)
            jobs_file = batch / ("remedy_jobs.json" if number == 2 else "jobs.json")
            if not jobs_file.is_file():
                raise P2Error(409, "JOBS_NOT_FOUND")
            wave_number = self._batch_wave(batch)
            state = self.state()
            if not state["waves"][wave_number - 1]["unlocked"]:
                raise P2Error(409, "WAVE_NOT_UNLOCKED", {"wave": wave_number})
            default_authors = {
                "flow": "google_flow",
                "codex": "codex_image_bridge",
                "local": "agy_image_generator",
            }
            author = str(body.get("author_agent") or default_authors[backend]).strip()
            if backend == "local":
                quota = self._telemetry()["local_quota"]
                if quota["cooldown_429_sec"]:
                    raise P2Error(429, "GLOBAL_429_COOLDOWN", quota)
                if quota["used"] >= 60:
                    raise P2Error(429, "LOCAL_QUOTA_EXHAUSTED", quota)
            if backend == "flow" and self._telemetry()["flow"]["single_flight_locked"]:
                raise P2Error(409, "FLOW_SINGLE_FLIGHT_LOCKED")
            metadata = self._clean({
                "backend": backend, "backend_used": backend,
                "author_agent": author,
                "author_run_id": body.get("author_run_id"),
                "round": number, "at": _now(),
            })
            write_json_atomic(batch / "p2_backend.json", metadata)
            if backend in {"codex", "local"}:
                self._event("started", "batch_generate", batch.name)
                try:
                    if backend == "codex":
                        ledger_path = batch / "codex_bridge_ledger.json"
                        ledger = _read_json(ledger_path, {})
                        if not isinstance(ledger, dict):
                            ledger = {}
                        ledger.update(metadata)
                        ledger.update({
                            "jobs_file": str(jobs_file),
                            "status": "AWAITING_AGY_EXECUTION",
                            "concurrency": 4,
                        })
                        write_json_atomic(ledger_path, self._clean(ledger))
                    handoff = self._handoff(batch, backend, number)
                except Exception as exc:
                    self._stop("batch_generate", batch.name, "HANDOFF_FAILED", exc)
                    self._event("failed", "batch_generate", batch.name)
                    raise P2Error(500, "HANDOFF_FAILED", str(exc)) from None
                self._event("completed", "batch_generate", batch.name)
                return self._clean({
                    "ok": True, "accepted": True, "busy": False,
                    "action": "batch_generate", "mode": "agy_handoff",
                    "agy_handoff": handoff,
                }), 200
            work = batch / ("_flow_work_remedy" if number == 2 else "_flow_work")

            def generate() -> None:
                fb_cfg = str(config.get("flow_fallback_policy") or "auto")
                if fb_cfg in {"nano3", "nano-pro", "nano2"}:
                    flow_model_args = ["--model", fb_cfg, "--fallback-policy", "strict"]
                else:
                    flow_model_args = ["--model", "nano3", "--fallback-policy", "auto"]
                self._run(self._script(FLOW_RUNNER, "plan", [
                    "--adapter", "video-recreation-p2",
                    "--jobs-file", str(jobs_file),
                    "--work-dir", str(work), "--count", "4",
                    *flow_model_args,
                ]), "batch_generate", batch.name)
                self._run(self._script(FLOW_RUNNER, "run", [
                    "--work-dir", str(work),
                ]), "batch_generate", batch.name)

            return self._start("batch_generate", body, generate)

    def batch_qc_run(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        batch = self._batch(body.get("batch_id"))
        config = self._config()
        backend = body.get("qc_backend", config["qc_backend"])
        if backend not in _QC_BACKENDS:
            raise P2Error(400, "INVALID_QC_BACKEND")
        if backend == "desktop_assist":
            return self.batch_qc_pack(body)
        board_mode = str(body.get("board_mode") or config["board_mode"])
        if board_mode not in {"native", "board"}:
            raise P2Error(400, "INVALID_CONFIG", {"field": "board_mode"})
        granularity = str(body.get("audit_granularity") or config["audit_granularity"])
        if granularity not in {"segment_then_scene", "scene"}:
            raise P2Error(400, "INVALID_CONFIG", {"field": "audit_granularity"})
        raw_qc_model = body.get("qc_model") if "qc_model" in body else config.get("qc_model")
        if raw_qc_model is not None and not isinstance(raw_qc_model, str):
            raise P2Error(400, "INVALID_CONFIG", {"field": "qc_model"})
        if isinstance(raw_qc_model, str) and raw_qc_model.strip() and not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", raw_qc_model.strip()):
            raise P2Error(400, "INVALID_CONFIG", {"field": "qc_model"})
        qc_model = _resolve_qc_model(backend, raw_qc_model)
        extra = [
            "--episode-dir", str(self.paths.work_dir),
            "--batch", batch.name,
            "--round", str(self._round(body)),
            "--qc-backend", backend,
            "--board-mode", board_mode,
            "--audit-granularity", granularity,
            "--json",
        ]
        if qc_model:
            extra += ["--qc-model", qc_model]
        args = self._script(BRIDGE, "run-p2-qc", extra)
        return self._start(
            "batch_qc_run", body, lambda: self._run(args, "batch_qc_run", batch.name)
        )

    def batch_qc_pack(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        batch = self._batch(body.get("batch_id"))
        number = self._round(body)
        per_page = int(body.get("per_page", 6))
        if not 1 <= per_page <= 9:
            raise P2Error(400, "INVALID_PER_PAGE", {"per_page": per_page})
        extra = [
            "--episode-dir", str(self.paths.work_dir),
            "--batch", batch.name,
            "--round", str(number),
            "--per-page", str(per_page),
            "--json",
        ]
        if body.get("force"):
            extra.append("--force")
        args = self._script(BRIDGE, "pack-p2-qc", extra)
        return self._start(
            "batch_qc_pack", body,
            lambda: self._run(args, "batch_qc_pack", batch.name),
        )

    def batch_qc_submit(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        batch = self._batch(body.get("batch_id"))
        number = self._round(body)
        document: Any = body
        if "raw_json" in body and body["raw_json"] is not None:
            try:
                document = json.loads(body["raw_json"])
            except (TypeError, ValueError):
                raise P2Error(400, "INVALID_REVIEW_JSON") from None
        if not isinstance(document, dict):
            if isinstance(document, list):
                document = {"units": document}
            else:
                raise P2Error(400, "INVALID_REVIEW_JSON")
        self._validate_request(document)
        inspector = str(body.get(
            "inspector_agent", document.get("inspector_agent", "human-workbench")
        )).strip()
        metadata = _read_json(batch / "p2_backend.json", {})
        author = metadata.get("author_agent", "") if isinstance(metadata, dict) else ""
        if not author:
            try:
                _, jobs_list = _module("p2_pack").load_batch_jobs(batch)
                det_agent, _ = _module("p2_validate").detect_batch_author_meta(jobs_list)
                author = det_agent or ""
            except Exception:
                author = ""
        if not author:
            used_be = self._backend_used(batch)
            author = {"flow": "google_flow", "codex": "codex_image_bridge", "local": "agy_image_generator"}.get(used_be or "", "aistudio-gemini")
        if not inspector:
            raise P2Error(400, "INSPECTOR_AGENT_REQUIRED")
        if inspector.casefold() == str(author).strip().casefold():
            raise P2Error(400, "INDEPENDENT_INSPECTOR_REQUIRED")
        records = document.get("units")
        if not isinstance(records, list) or not records:
            raise P2Error(400, "REVIEW_UNITS_REQUIRED")
        valid_ids = {
            str(item.get("unit_id", item.get("unit", item.get("id", ""))))
            for item in _units(_read_json(batch / "jobs.json", {}))
        }
        seen: set[str] = set()
        for item in records:
            if not isinstance(item, dict):
                raise P2Error(400, "INVALID_REVIEW_UNIT")
            unit_id = str(item.get("unit_id", item.get("unit", "")))
            if not unit_id or unit_id not in valid_ids or unit_id in seen:
                raise P2Error(400, "INVALID_REVIEW_UNIT_ID", unit_id)
            seen.add(unit_id)
            if len(str(item.get("reason", "")).strip()) < 12:
                raise P2Error(400, "REVIEW_REASON_TOO_SHORT", {"unit_id": unit_id})
        try:
            page = int(body.get("page_index", body.get("page_idx", body.get("page", 1))))
        except (TypeError, ValueError):
            raise P2Error(400, "INVALID_PAGE_INDEX") from None
        if not 0 <= page <= 9999:
            raise P2Error(400, "INVALID_PAGE_INDEX")
        review_path = (
            self.paths.handoff_dir / "p2_qc" / batch.name / f"round{number}"
            / f"page_{page:02d}_review.json"
        )
        review = self._clean({
            **document,
            "batch_id": batch.name,
            "inspector_agent": inspector,
            "author_agent": author,
            "round": number,
            "units": records,
        })

        def apply() -> None:
            write_json_atomic(review_path, review)
            applied = _module("p2_ops").apply_p2_qc(
                self.paths,
                batch=batch.name,
                round_num=number,
                reviews_dir=review_path.parent,
                author_agent=author,
                inspector_agent=inspector,
            )
            if isinstance(applied, dict) and not applied.get("passed"):
                errs = applied.get("errors") or ["apply_p2_qc failed"]
                self._stop("batch_qc_submit", batch.name, "P2_QC_APPLY_FAILED", "; ".join(str(e) for e in errs[:6]))
                raise P2Error(422, "P2_QC_APPLY_FAILED", errs)
            if body.get("auto_qc_prep", True):
                flow_work = batch / ("_flow_work_remedy" if number == 2 else "_flow_work")
                result = flow_work / "qc_result.json"
                if result.is_file():
                    self._run(self._script(FLOW_RUNNER, "qc-prep", [
                        "--work-dir", str(flow_work),
                        "--apply-qc-result", str(result),
                    ]), "batch_qc_submit", batch.name)

        return self._start("batch_qc_submit", body, apply)

    def batch_remedy_prep(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        batch = self._batch(body.get("batch_id"))
        args = self._script(BATCH_OPS, "remedy-prep", [
            "--batch-dir", str(batch),
            "--review-json", str(batch / "批次审核结论.json"),
        ])
        return self._start("batch_remedy_prep", body, lambda: self._run(args, "batch_remedy_prep", batch.name))

    def batch_extract_fallback(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        batch = self._batch(body.get("batch_id"))
        args = self._script(BRIDGE, "extract-fallback", [
            "--episode-dir", str(self.paths.work_dir),
            "--batch", batch.name,
            "--json",
        ])
        return self._start("batch_extract_fallback", body, lambda: self._run(args, "batch_extract_fallback", batch.name))

    def batch_contact(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        batch = self._batch(body.get("batch_id"))
        args = self._script(BATCH_OPS, "contact", ["--batch-dir", str(batch)])
        return self._start("batch_contact", body, lambda: self._run(args, "batch_contact", batch.name))

    def batch_finalize(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        batch = self._batch(body.get("batch_id"))
        args = self._script(BATCH_OPS, "finalize", ["--batch-dir", str(batch)])
        return self._start("batch_finalize", body, lambda: self._run(args, "batch_finalize", batch.name))

    def organize(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)

        def task() -> None:
            self._run(self._script(BATCH_OPS, "organize", [
                "--project-root", str(self.paths.project_dir),
                "--episode", str(self.paths.episode),
            ]), "organize")
            self._run(self._script(BATCH_OPS, "phase-status", [
                "--ep-dir", str(self.paths.work_dir),
            ]), "organize")

        return self._start("organize", body, task)

    def autopilot_state(self) -> dict[str, Any]:
        result = dict(self.autopilot.state())
        result.setdefault("flow_accounts", result.get("accounts", {}))
        return self._clean(result)

    def autopilot_ingest(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        self._write_begin(body)
        fields = {"source_path", "zip_bytes", "zip_filename", "account_assignments", "wave_filter", "auto_generate"}
        if set(body) - fields:
            raise P2Error(400, "INVALID_PACKAGE_FIELDS")
        options = dict(body)
        if "auto_generate" in options and type(options["auto_generate"]) is not bool:
            raise P2Error(400, "INVALID_AUTOPILOT_REQUEST", "auto_generate 须为布尔值")
        if "source_path" in options and not isinstance(options["source_path"], (str, Path)):
            raise P2Error(400, "INVALID_AUTOPILOT_REQUEST", "source_path 须为路径")
        if "source_path" in options:
            options["source_path"] = self._safe_path(options["source_path"], (self.paths.project_dir,))
        if "zip_bytes" in options and not isinstance(options["zip_bytes"], bytes):
            raise P2Error(400, "ZIP_UPLOAD_REQUIRED")
        result = self.autopilot.ingest(**options)
        if result.get("ok") is False:
            raise P2Error(422, "PACKAGE_REJECTED", result)
        return result, 202

    def autopilot_control(self, body: dict[str, Any]) -> dict[str, Any]:
        self.desk._confirm_writable()
        request = dict(body)
        backend = request.pop("qc_backend", None)
        if backend is not None and backend not in ("codex_sol", "openai_api"):
            raise P2Error(400, "INVALID_QC_BACKEND")
        self._validate_request(request)
        request["action"] = {"configure": "config", "set_profile": "account"}.get(
            body.get("action"), body.get("action")
        )
        if backend is not None:
            request["qc_backend"] = backend
        return self.autopilot.control(request)

    def review_decide(self, body: dict[str, Any]) -> dict[str, Any]:
        self._write_begin(body)
        if body.get("action") not in ("pick", "redraw") or not isinstance(body.get("unit_id"), str):
            raise P2Error(400, "INVALID_REVIEW_DECISION")
        return self.autopilot.decide_review(
            body["unit_id"], body["action"], pick_index=body.get("pick_index"),
            instruction=body.get("instruction", ""), keep_base_index=body.get("keep_base_index"),
        )

    def ledger_state(self, body=None) -> dict[str, Any]:
        return self._clean(self.autopilot.ledger_state())

    def ledger_sync(self, body: dict[str, Any]) -> dict[str, Any]:
        self._write_begin(body)
        return self.autopilot.ledger_sync()

    def handle_post(
        self, path: str, body: dict[str, Any]
    ) -> tuple[dict[str, Any], int]:
        routes: dict[str, Callable[..., Any]] = {
            "/api/p2/autopilot/ingest": self.autopilot_ingest,
            "/api/p2/autopilot/control": self.autopilot_control,
            "/api/p2/review/decide": self.review_decide,
            "/api/p2/ledger/sync": self.ledger_sync,
            "/api/p2/config": self.update_config,
            "/api/p2/voice/build": self.voice_build,
            "/api/p2/voice/audit": self.voice_audit,
            "/api/p2/voice/review": self.voice_review,
            "/api/p2/voice/approve-and-audit": self.voice_approve_and_audit,
            "/api/p2/plan-batches": self.plan_batches,
            "/api/p2/stage-a/prototype-sheet": self.stage_a_prototype_sheet,
            "/api/p2/stage-a/char-sheets": self.stage_a_char_sheets,
            "/api/p2/batch/generate": self.batch_generate,
            "/api/p2/batch/qc/run": self.batch_qc_run,
            "/api/p2/batch/qc-run": self.batch_qc_run,
            "/api/p2/batch/qc/pack": self.batch_qc_pack,
            "/api/p2/batch/qc-pack": self.batch_qc_pack,
            "/api/p2/batch/qc/submit": self.batch_qc_submit,
            "/api/p2/batch/qc-submit": self.batch_qc_submit,
            "/api/p2/batch/remedy-prep": self.batch_remedy_prep,
            "/api/p2/batch/extract-fallback": self.batch_extract_fallback,
            "/api/p2/batch/contact": self.batch_contact,
            "/api/p2/batch/finalize": self.batch_finalize,
            "/api/p2/organize": self.organize,
        }
        handler = routes.get(path.rstrip("/"))
        if handler is None:
            raise P2Error(404, "NOT_FOUND")
        try:
            result = handler(body)
            if isinstance(result, tuple):
                payload, status = result
                return self._clean(payload), status
            return self._clean(result), 200
        except P2Error:
            raise
        except Exception as exc:
            if handler in (self.autopilot_ingest, self.autopilot_control, self.review_decide, self.ledger_sync):
                if isinstance(exc, ValueError):
                    raise P2Error(400, "INVALID_AUTOPILOT_REQUEST", str(exc)) from None
                if isinstance(exc, RuntimeError):
                    raise P2Error(409, "AUTOPILOT_CONFLICT", str(exc)) from None
            status = getattr(exc, "status", 500)
            code = getattr(exc, "code", "P2_OPERATION_FAILED")
            raise P2Error(status, code, str(exc)) from None


__all__ = [
    "P2_AUDIO_TYPES", "P2Error", "P2Desk",
    "p2_image_roots", "p2_audio_roots",
    "BATCH_OPS", "FLOW_RUNNER", "BRIDGE",
]
