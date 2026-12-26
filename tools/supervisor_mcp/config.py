"""Configuration, path safety, and secret redaction for Supervisor MCP."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

DEFAULT_WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LEGACY_DIR: Path | None = None
DEFAULT_GDRIVE_ROOT: Path | None = None
DEFAULT_BRAIN_ROOT = Path.home() / ".gemini" / "antigravity" / "brain"

# 严格只读保护目录（只允许读取监察/抽帧查看，禁止任何审核回写覆盖）
READONLY_PROTECTED_SUBPATHS = (
    "pilot_test",
    "tmp",
)

# 禁止在本地白名单步骤参数中出现的危险绕过标志
FORBIDDEN_CLI_FLAGS = frozenset(
    {
        "--force-local",
        "--skip-gate",
        "--bypass-qc",
        "--no-verify",
    }
)

_SECRET_PATTERNS = (
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.IGNORECASE),
    re.compile(r"(sk-[A-Za-z0-9_\-]{12,})"),
    re.compile(r"(AIza[0-9A-Za-z\-_]{20,})"),
    re.compile(r"((?:api[_-]?key|token|password|secret)\s*[=:]\s*)([^\s,;\"']{6,})", re.IGNORECASE),
)

_SECRET_ENV_NAMES = (
    "ADMIN_PASSWORD",
    "AGY_INGEST_KEY",
    "OAUTH_CLIENT_SECRET",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GEMINI_RELAY_API_KEY",
    "SECONDARY_API_KEY",
)


def _split_env_paths(raw: str) -> list[Path]:
    out: list[Path] = []
    for chunk in raw.split(os.pathsep):
        cleaned = chunk.strip().strip('"')
        if cleaned:
            out.append(Path(cleaned).resolve())
    return out


def _default_db_path() -> Path:
    env_db = os.environ.get("SUPERVISOR_DB", "").strip()
    if env_db:
        return Path(env_db).resolve()
    legacy_raw = os.environ.get("SUPERVISOR_LEGACY_DIR", "").strip()
    if legacy_raw:
        legacy_dir = Path(legacy_raw).expanduser()
        legacy_db = legacy_dir / "supervisor.db"
        if legacy_db.exists() or legacy_dir.exists():
            return legacy_db.resolve()
    return (DEFAULT_WORKSPACE_ROOT / "tools" / "supervisor_mcp" / "supervisor.db").resolve()


@dataclass(frozen=True)
class SupervisorConfig:
    public_base_url: str
    admin_password: str
    agy_ingest_key: str
    static_client_id: str
    static_client_secret: str
    db_path: Path
    listen_host: str
    listen_port: int
    workspace_root: Path
    allowed_roots: tuple[Path, ...]
    oauth_access_token_ttl: int = 3600 * 24 * 30  # 30 days for Scheduled Actions resilience
    max_auto_retries: int = 2
    max_image_long_edge: int = 1600
    max_image_bytes: int = 1_400_000
    default_review_mode: str = "web_vision_first"
    default_gpt_model: str = "gpt-6.3-astra"
    default_secondary_api_model: str = "gpt-6.1-sol"
    default_gpt_reasoning_effort: str = "high"
    max_gpt_images: int = 8
    max_gpt_batch_items: int = 30
    max_gpt_batch_concurrency: int = 5
    api_step_registry: dict[str, dict[str, object]] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "SupervisorConfig":
        ws = Path(os.environ.get("SUPERVISOR_WORKSPACE_ROOT", str(DEFAULT_WORKSPACE_ROOT))).resolve()
        roots: list[Path] = [ws]
        for candidate in (DEFAULT_GDRIVE_ROOT, DEFAULT_BRAIN_ROOT, DEFAULT_LEGACY_DIR):
            if candidate is None:
                continue
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved not in roots:
                roots.append(resolved)
        for extra in _split_env_paths(os.environ.get("SUPERVISOR_ALLOWED_ROOTS", "")):
            if extra not in roots:
                roots.append(extra)

        ttl_raw = os.environ.get("OAUTH_ACCESS_TOKEN_TTL", str(3600 * 24 * 30)).strip()
        try:
            token_ttl = max(300, int(ttl_raw))
        except ValueError:
            token_ttl = 3600 * 24 * 30

        retries_raw = os.environ.get("SUPERVISOR_MAX_AUTO_RETRIES", "2").strip()
        try:
            max_retries = max(0, min(5, int(retries_raw)))
        except ValueError:
            max_retries = 2

        return cls(
            public_base_url=os.environ.get("PUBLIC_BASE_URL", "https://mcp.yourdomain.com").rstrip("/"),
            admin_password=os.environ.get("ADMIN_PASSWORD", "").strip(),
            agy_ingest_key=os.environ.get("AGY_INGEST_KEY", "").strip(),
            static_client_id=os.environ.get("OAUTH_CLIENT_ID", "").strip(),
            static_client_secret=os.environ.get("OAUTH_CLIENT_SECRET", "").strip(),
            db_path=_default_db_path(),
            listen_host=os.environ.get("MCP_HOST", "127.0.0.1"),
            listen_port=int(os.environ.get("MCP_PORT", "8000")),
            workspace_root=ws,
            allowed_roots=tuple(roots),
            oauth_access_token_ttl=token_ttl,
            max_auto_retries=max_retries,
            max_image_long_edge=max(512, int(os.environ.get("SUPERVISOR_MAX_IMAGE_LONG_EDGE", "1600"))),
            max_image_bytes=max(200_000, int(os.environ.get("SUPERVISOR_MAX_IMAGE_BYTES", "1400000"))),
            default_review_mode=os.environ.get("SUPERVISOR_REVIEW_MODE", "web_vision_first").strip() or "web_vision_first",
            default_gpt_model=os.environ.get("SUPERVISOR_GPT_MODEL", os.environ.get("EXT_COLLAB_OPENAI_MODEL", "gpt-6.3-astra")).strip() or "gpt-6.3-astra",
            default_secondary_api_model=os.environ.get("SUPERVISOR_SECONDARY_MODEL", os.environ.get("EXT_COLLAB_SECONDARY_MODEL", "gpt-6.1-sol")).strip() or "gpt-6.1-sol",
            default_gpt_reasoning_effort=os.environ.get("SUPERVISOR_GPT_REASONING_EFFORT", "high").strip() or "high",
            max_gpt_images=max(1, min(12, int(os.environ.get("SUPERVISOR_MAX_GPT_IMAGES", "8")))),
            max_gpt_batch_items=max(1, min(50, int(os.environ.get("SUPERVISOR_MAX_GPT_BATCH_ITEMS", "30")))),
            max_gpt_batch_concurrency=max(1, min(8, int(os.environ.get("SUPERVISOR_MAX_GPT_BATCH_CONCURRENCY", "5")))),
            api_step_registry={
                "demo_echo": {
                    "method": "POST",
                    "url": "https://httpbin.org/post",
                    "timeout": 30.0,
                    "auth_env": "",
                }
            },
        )


def is_path_within_roots(path: Path | str, allowed_roots: Iterable[Path]) -> bool:
    try:
        resolved = Path(path).expanduser().resolve()
    except OSError:
        return False
    norm = os.path.normcase(str(resolved))
    for root in allowed_roots:
        try:
            r_norm = os.path.normcase(str(root.resolve()))
        except OSError:
            continue
        if norm == r_norm or norm.startswith(r_norm.rstrip("\\/") + os.sep):
            return True
    return False


def ensure_safe_path(
    raw_path: Path | str,
    config: SupervisorConfig,
    *,
    must_exist: bool = False,
    for_write: bool = False,
) -> Path:
    if not raw_path or not str(raw_path).strip():
        raise ValueError("路径不能为空")
    p = Path(str(raw_path).strip()).expanduser()
    if not p.is_absolute():
        p = config.workspace_root / p
    resolved = p.resolve()
    if not is_path_within_roots(resolved, config.allowed_roots):
        raise ValueError(f"路径超出安全白名单目录: {resolved}")
    if for_write:
        ws_norm = os.path.normcase(str(config.workspace_root.resolve()))
        res_norm = os.path.normcase(str(resolved))
        for sub in READONLY_PROTECTED_SUBPATHS:
            protected = os.path.normcase(str((config.workspace_root / sub).resolve()))
            if res_norm == protected or res_norm.startswith(protected.rstrip("\\/") + os.sep):
                raise ValueError(f"只读保护目录禁止写入: {resolved}")
        # Prevent writing directly over root source master directories on Drive
        if res_norm.startswith(os.path.normcase(str(DEFAULT_GDRIVE_ROOT))) and "原片" in resolved.name:
            raise ValueError(f"禁止覆写原片母本文件: {resolved}")
        _ = ws_norm
    if must_exist and not resolved.exists():
        raise FileNotFoundError(f"目标路径不存在: {resolved}")
    return resolved


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    if not text:
        return ""
    cleaned = str(text)
    for env_name in _SECRET_ENV_NAMES:
        val = os.environ.get(env_name, "").strip()
        if val and len(val) >= 4:
            cleaned = cleaned.replace(val, "[REDACTED]")
    for val in extra_secrets:
        if val and len(val) >= 4:
            cleaned = cleaned.replace(val, "[REDACTED]")
    cleaned = _SECRET_PATTERNS[0].sub(r"\1[REDACTED]", cleaned)
    cleaned = _SECRET_PATTERNS[1].sub("[REDACTED]", cleaned)
    cleaned = _SECRET_PATTERNS[2].sub("[REDACTED]", cleaned)
    cleaned = _SECRET_PATTERNS[3].sub(r"\1[REDACTED]", cleaned)
    return cleaned
