#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google Flow 多账号动态代理与状态隔离后端 (flow_account_isolation.py)

设计目标：
1. 数据与代码彻底分离：账号 -> 本地独立代理端口 -> 预期静态出口 IP -> 独立账本/单飞锁/可选独立 DB
   全部由动态注册表 JSON 驱动（零硬编码账号/端口/IP），增删账号只需改配置或调 `register`。
2. 进程级双代理强制注入：同时设置 `GFLOW_CLI_BROWSER_PROXY`（Chrome/Playwright 流量）与
   `HTTPS_PROXY`/`HTTP_PROXY`（gflow/Python HTTP 流量）+ `NO_PROXY=127.0.0.1,localhost`，
   并清理冲突的 `ALL_PROXY`/大小写残留，杜绝回落到系统全局代理（如 127.0.0.1:<PROXY_PORT>）造成串 IP。
3. 发包前 Fail-Closed 出口 IP 断言：真实联网操作启动前，通过该账号绑定代理实测公网出口 IP，
   不匹配预期静态 IP 或代理格式含 `user:pass@`（会导致 Playwright Flow 45s 超时）即原地中止。
4. 自动按号拆分账本与单飞锁：未显式传 `--ledger-path` / `--lock-path` 时按账号动态派发，
   同时完整兼容显式覆盖与离线单测（mock/stub 不触发外网探测）。
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ENV_ACCOUNTS_CONFIG = "FLOW_ACCOUNTS_CONFIG"
ENV_ISOLATE_DB = "FLOW_ISOLATE_DB"
ENV_SKIP_EGRESS_CHECK = "FLOW_SKIP_EGRESS_CHECK"

DEFAULT_USER_CONFIG_PATH = Path.home() / ".gemini" / "gflow_accounts_isolation.json"
DEFAULT_REPO_CONFIG_PATH = Path(__file__).resolve().with_name("flow_accounts.json")
DEFAULT_LEDGER_PATH = Path.home() / ".gemini" / "gflow_traffic_ledger.json"
DEFAULT_GLOBAL_LOCK_PATH = Path.home() / ".gemini" / "gflow_single_flight.lock"

DEFAULT_EGRESS_URLS: tuple[str, ...] = (
    "https://api.ipify.org",
    "https://ifconfig.me/ip",
)
DEFAULT_EGRESS_TIMEOUT_SEC = 12.0
DEFAULT_EGRESS_CACHE_TTL_SEC = 60.0
ALLOWED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}
DISABLED_CONFIG_SENTINELS = {"off", "none", "disabled", "false", "0"}

_EGRESS_CACHE_LOCK = threading.Lock()
_EGRESS_CACHE: dict[tuple[str, str], tuple[float, str]] = {}


class AccountIsolationError(RuntimeError):
    """账号代理/IP 隔离校验失败异常（Fail-Closed）。"""


@dataclass(frozen=True)
class AccountIsolationBinding:
    profile: str
    role: str
    email: str
    proxy: str
    expected_ip: str
    ledger_path: Path
    lock_path: Path
    db_path: Path | None
    isolate_db: bool
    egress_check_urls: tuple[str, ...]
    egress_timeout_sec: float
    egress_cache_ttl_sec: float
    config_path: Path
    notes: str = ""
    nurture: dict[str, Any] = field(default_factory=dict, hash=False)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "profile": self.profile,
            "role": self.role,
            "email": self.email,
            "proxy": self.proxy,
            "expected_ip": self.expected_ip,
            "ledger_path": str(self.ledger_path),
            "lock_path": str(self.lock_path),
            "db_path": str(self.db_path) if self.db_path else "",
            "isolate_db": self.isolate_db,
            "config_path": str(self.config_path),
            "notes": self.notes,
        }
        if self.nurture:
            out["nurture"] = dict(self.nurture)
        return out


def _safe_profile_slug(profile: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(profile or "").strip() or "default")


def _expand_path(raw: str | Path) -> Path:
    text = os.path.expandvars(str(raw or "").strip())
    return Path(text).expanduser()


def _default_gflow_home() -> Path:
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            return Path(local_app) / "ffroliva" / "gflow-cli"
    return Path.home() / ".local" / "share" / "gflow-cli"


def _resolve_default_profile_offline() -> str:
    env_profile = str(os.environ.get("GFLOW_CLI_PROFILE", "")).strip()
    if env_profile:
        return env_profile
    config_toml = _default_gflow_home() / "config.toml"
    if not config_toml.is_file():
        return ""
    try:
        text = config_toml.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = re.search(r'(?m)^\s*default_profile\s*=\s*["\']([^"\']+)["\']', text)
    return match.group(1).strip() if match else ""


def validate_proxy_url(proxy: str) -> str:
    """校验代理地址格式：必须是 http/https/socks5 且禁止携带 user:pass@ 凭据。"""
    cleaned = str(proxy or "").strip()
    if not cleaned:
        raise AccountIsolationError("代理地址不能为空")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_PROXY_SCHEMES:
        raise AccountIsolationError(
            f"不支持的代理协议 {parsed.scheme!r}（仅允许 {sorted(ALLOWED_PROXY_SCHEMES)}）：{cleaned}"
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise AccountIsolationError(
            "GFLOW_CLI_BROWSER_PROXY 禁止携带 user:pass@ 凭据（Playwright 会触发 Flow 45s 超时）；"
            f"请改为无密码本地转发端口（如 http://127.0.0.1:<端口>），当前值：{cleaned}"
        )
    if not parsed.hostname or parsed.port is None:
        raise AccountIsolationError(f"代理地址必须包含明确主机与端口（如 http://127.0.0.1:17892）：{cleaned}")
    return f"{scheme}://{parsed.hostname}:{parsed.port}"


def validate_expected_ip(ip_str: str) -> str:
    cleaned = str(ip_str or "").strip()
    if not cleaned:
        return ""
    try:
        ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise AccountIsolationError(f"预期出口 IP 格式非法：{cleaned!r}") from exc
    return cleaned


def find_accounts_config_path(explicit_path: str | Path | None = None) -> Path | None:
    """按优先级解析动态账号隔离配置文件路径；显式禁用或不存在时返回 None。"""
    if explicit_path is not None and str(explicit_path).strip():
        raw = str(explicit_path).strip()
        if raw.lower() in DISABLED_CONFIG_SENTINELS:
            return None
        return _expand_path(raw)

    env_raw = str(os.environ.get(ENV_ACCOUNTS_CONFIG, "")).strip()
    if env_raw:
        if env_raw.lower() in DISABLED_CONFIG_SENTINELS:
            return None
        return _expand_path(env_raw)

    if DEFAULT_USER_CONFIG_PATH.is_file():
        return DEFAULT_USER_CONFIG_PATH
    if DEFAULT_REPO_CONFIG_PATH.is_file():
        return DEFAULT_REPO_CONFIG_PATH
    return None


def load_accounts_registry(config_path: str | Path | None = None) -> tuple[dict[str, Any] | None, Path | None]:
    """读取动态账号注册表 JSON；未配置或 `enabled=false` 时返回 (None, path)。"""
    resolved = find_accounts_config_path(config_path)
    if resolved is None:
        return None, None
    if not resolved.is_file():
        raise AccountIsolationError(f"账号隔离配置文件不存在：{resolved}")
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AccountIsolationError(f"无法解析账号隔离配置 {resolved}：{exc}") from exc
    if not isinstance(data, dict):
        raise AccountIsolationError(f"账号隔离配置顶层必须是 JSON 对象：{resolved}")
    if data.get("enabled", True) is False:
        return None, resolved
    accounts = data.get("accounts")
    if not isinstance(accounts, dict):
        raise AccountIsolationError(f"账号隔离配置缺少 accounts 对象：{resolved}")
    return data, resolved


def _build_binding(
    profile_name: str,
    entry: dict[str, Any],
    registry: dict[str, Any],
    config_path: Path,
) -> AccountIsolationBinding:
    proxy = validate_proxy_url(str(entry.get("proxy") or ""))
    expected_ip = validate_expected_ip(str(entry.get("expected_ip") or ""))
    split_ledger = bool(registry.get("split_ledger_by_profile", True))
    slug = _safe_profile_slug(profile_name)

    raw_ledger = str(entry.get("ledger_path") or "").strip()
    if raw_ledger:
        ledger_path = _expand_path(raw_ledger)
    elif split_ledger:
        ledger_path = Path.home() / ".gemini" / f"gflow_traffic_ledger_{slug}.json"
    else:
        ledger_path = DEFAULT_LEDGER_PATH

    raw_lock = str(entry.get("lock_path") or "").strip()
    if raw_lock:
        lock_path = _expand_path(raw_lock)
    elif ledger_path == DEFAULT_LEDGER_PATH:
        lock_path = DEFAULT_GLOBAL_LOCK_PATH
    else:
        lock_path = ledger_path.with_suffix(".lock")

    raw_db = str(entry.get("db_path") or "").strip()
    isolate_db = bool(entry.get("isolate_db", False))
    db_path = _expand_path(raw_db) if raw_db else (_default_gflow_home() / f"gflow_{slug}.db" if isolate_db else None)

    raw_urls = entry.get("egress_check_urls", registry.get("egress_check_urls", DEFAULT_EGRESS_URLS))
    urls = tuple(str(u).strip() for u in (raw_urls or DEFAULT_EGRESS_URLS) if str(u).strip()) or DEFAULT_EGRESS_URLS
    timeout = max(2.0, float(entry.get("egress_timeout_sec", registry.get("egress_timeout_sec", DEFAULT_EGRESS_TIMEOUT_SEC))))
    ttl = max(0.0, float(entry.get("egress_cache_ttl_sec", registry.get("egress_cache_ttl_sec", DEFAULT_EGRESS_CACHE_TTL_SEC))))

    raw_nurture = entry.get("nurture")
    nurture = dict(raw_nurture) if isinstance(raw_nurture, dict) else {}

    return AccountIsolationBinding(
        profile=profile_name,
        role=str(entry.get("role") or "").strip(),
        email=str(entry.get("email") or "").strip(),
        proxy=proxy,
        expected_ip=expected_ip,
        ledger_path=ledger_path,
        lock_path=lock_path,
        db_path=db_path,
        isolate_db=isolate_db,
        egress_check_urls=urls,
        egress_timeout_sec=timeout,
        egress_cache_ttl_sec=ttl,
        config_path=config_path,
        notes=str(entry.get("notes") or "").strip(),
        nurture=nurture,
    )


def resolve_account_binding(
    profile: str = "",
    *,
    config_path: str | Path | None = None,
    require_registered: bool = False,
) -> AccountIsolationBinding | None:
    """
    按 profile 名（或 role 别名如 main/alt/third）动态查找账号隔离绑定。
    - 若未启用配置则返回 None。
    - 若 require_registered=True 且未命中，抛 AccountIsolationError（Fail-Closed）。
    """
    registry, cfg_path = load_accounts_registry(config_path)
    if registry is None or cfg_path is None:
        return None

    target = str(profile or "").strip() or _resolve_default_profile_offline()
    accounts = registry.get("accounts") or {}

    if target and target in accounts and isinstance(accounts[target], dict):
        return _build_binding(target, accounts[target], registry, cfg_path)

    # 支持按 role 别名解析（如 main / alt / third）
    if target:
        for prof_name, entry in accounts.items():
            if isinstance(entry, dict) and str(entry.get("role") or "").strip().lower() == target.lower():
                return _build_binding(prof_name, entry, registry, cfg_path)

    if require_registered:
        known = ", ".join(sorted(accounts.keys())) or "<空>"
        raise AccountIsolationError(
            f"账号 profile={target!r} 未在动态隔离注册表 ({cfg_path}) 中绑定独立代理端口！"
            f"已注册账号：[{known}]。为防止流量回落到系统全局代理串 IP，已拒绝执行。"
            f"请先运行 `python flow_account_isolation.py register --profile {target or '<name>'} "
            f"--proxy http://127.0.0.1:<端口> --expected-ip <静态IP>` 完成登记。"
        )
    return None


def resolve_profile_ledger_path(
    profile: str = "",
    explicit_ledger: str | Path = "",
    *,
    config_path: str | Path | None = None,
) -> Path:
    """解析最终生效的流量账本路径：显式 `--ledger-path` 优先，其次动态注册表，最后默认路径。"""
    raw = str(explicit_ledger or "").strip()
    if raw:
        return _expand_path(raw)
    binding = resolve_account_binding(profile, config_path=config_path, require_registered=False)
    if binding is not None:
        return binding.ledger_path
    registry, _ = load_accounts_registry(config_path)
    eff_profile = str(profile or "").strip() or _resolve_default_profile_offline()
    if registry and registry.get("split_ledger_by_profile") and eff_profile:
        return Path.home() / ".gemini" / f"gflow_traffic_ledger_{_safe_profile_slug(eff_profile)}.json"
    return DEFAULT_LEDGER_PATH


def resolve_profile_lock_path(
    ledger_path: Path,
    explicit_lock: str | Path = "",
    *,
    profile: str = "",
    config_path: str | Path | None = None,
) -> Path:
    """解析与账本/账号对齐的单飞锁路径（统一覆盖 run / daemon / doctor / reset-breaker）。"""
    raw = str(explicit_lock or "").strip()
    if raw:
        return _expand_path(raw)
    binding = resolve_account_binding(profile, config_path=config_path, require_registered=False)
    if binding is not None and ledger_path.resolve() == binding.ledger_path.resolve():
        return binding.lock_path
    if ledger_path == DEFAULT_LEDGER_PATH:
        return DEFAULT_GLOBAL_LOCK_PATH
    return ledger_path.with_suffix(".lock")


def clear_egress_cache() -> None:
    with _EGRESS_CACHE_LOCK:
        _EGRESS_CACHE.clear()


def _probe_ip_via_proxy(proxy: str, url: str, timeout: float) -> str:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )
    req = urllib.request.Request(url, headers={"User-Agent": "flow-account-isolation/1.0"})
    with opener.open(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace").strip()
    first_token = body.splitlines()[0].strip() if body else ""
    ipaddress.ip_address(first_token)
    return first_token


def verify_proxy_egress_ip(
    proxy: str,
    expected_ip: str = "",
    *,
    timeout: float = DEFAULT_EGRESS_TIMEOUT_SEC,
    urls: tuple[str, ...] = DEFAULT_EGRESS_URLS,
    cache_ttl_sec: float = DEFAULT_EGRESS_CACHE_TTL_SEC,
    force_refresh: bool = False,
) -> str:
    """
    Fail-Closed 出口 IP 自检：通过指定代理实测公网出口 IP，并与 expected_ip 严格比对。
    完全绕开父进程环境变量，杜绝误测系统代理（如 7897）。
    """
    norm_proxy = validate_proxy_url(proxy)
    norm_expected = validate_expected_ip(expected_ip)
    cache_key = (norm_proxy, norm_expected)
    now = time.monotonic()

    if not force_refresh and cache_ttl_sec > 0:
        with _EGRESS_CACHE_LOCK:
            cached = _EGRESS_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) <= cache_ttl_sec:
                return cached[1]

    errors: list[str] = []
    actual_ip = ""
    for url in urls or DEFAULT_EGRESS_URLS:
        try:
            actual_ip = _probe_ip_via_proxy(norm_proxy, url, timeout=timeout)
            break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            errors.append(f"{url}: {exc}")

    if not actual_ip:
        raise AccountIsolationError(
            f"代理 {norm_proxy} 出口 IP 探测全部失败（请确认代理软件已启动且通道未断）："
            + " | ".join(errors)
        )

    if norm_expected and actual_ip != norm_expected:
        raise AccountIsolationError(
            f"代理 {norm_proxy} 出口 IP 断言失败：预期 {norm_expected}，实际 {actual_ip}！"
            "疑似代理配置未重载或发生串 IP，已 Fail-Closed 中止发包。"
        )

    if cache_ttl_sec > 0:
        with _EGRESS_CACHE_LOCK:
            _EGRESS_CACHE[cache_key] = (time.monotonic(), actual_ip)
    return actual_ip


def _merge_no_proxy(existing: str) -> str:
    items = [part.strip() for part in str(existing or "").split(",") if part.strip()]
    for required in ("127.0.0.1", "localhost"):
        if required not in items:
            items.append(required)
    return ",".join(items)


def _apply_binding_to_env(
    env: dict[str, str],
    binding: AccountIsolationBinding,
    *,
    isolate_db: bool | None = None,
) -> dict[str, str]:
    env["GFLOW_CLI_PROFILE"] = binding.profile
    env["GFLOW_CLI_BROWSER_PROXY"] = binding.proxy
    env["HTTPS_PROXY"] = binding.proxy
    env["HTTP_PROXY"] = binding.proxy
    env["https_proxy"] = binding.proxy
    env["http_proxy"] = binding.proxy
    env.pop("ALL_PROXY", None)
    env.pop("all_proxy", None)
    merged_no_proxy = _merge_no_proxy(env.get("NO_PROXY") or env.get("no_proxy") or "")
    env["NO_PROXY"] = merged_no_proxy
    env["no_proxy"] = merged_no_proxy

    use_isolated_db = binding.isolate_db if isolate_db is None else bool(isolate_db)
    if not use_isolated_db and str(os.environ.get(ENV_ISOLATE_DB, "")).strip().lower() in {"1", "true", "yes", "on"}:
        use_isolated_db = True
    if use_isolated_db:
        db_target = binding.db_path or (_default_gflow_home() / f"gflow_{_safe_profile_slug(binding.profile)}.db")
        env["GFLOW_CLI_DB_PATH"] = str(db_target)
        env["GFLOW_DB_PATH"] = str(db_target)
    return env


def resolve_profile_db_path(
    profile: str = "",
    *,
    explicit: str | Path | None = None,
    config_path: str | Path | None = None,
) -> Path | None:
    """解析指定账号生效的 gflow SQLite 路径；未启用分库且未显式指定时返回 None（交由调用方回落默认 gflow.db）。"""
    if explicit is not None and str(explicit).strip():
        raw = str(explicit).strip()
        if raw.lower() in {"none", "off", "disable", "disabled"}:
            return None
        return Path(raw).expanduser()
    try:
        binding = resolve_account_binding(profile, config_path=config_path, require_registered=False)
    except AccountIsolationError:
        binding = None
    if binding is not None:
        env_iso = str(os.environ.get(ENV_ISOLATE_DB, "")).strip().lower() in {"1", "true", "yes", "on"}
        if binding.isolate_db or binding.db_path is not None or env_iso:
            return binding.db_path or (_default_gflow_home() / f"gflow_{_safe_profile_slug(binding.profile)}.db")
    for env_key in ("GFLOW_CLI_DB_PATH", "GFLOW_DB_PATH"):
        raw = str(os.environ.get(env_key, "") or "").strip()
        if raw:
            if raw.lower() in {"none", "off", "disable", "disabled"}:
                return None
            return Path(raw).expanduser()
    return None


def prepare_isolated_env(
    profile: str = "",
    *,
    base_env: dict[str, str] | None = None,
    config_path: str | Path | None = None,
    verify_egress: bool = False,
    require_registered: bool | None = None,
    isolate_db: bool | None = None,
    force_refresh_egress: bool = False,
) -> tuple[dict[str, str], dict[str, Any]]:
    """
    为指定账号构建独立子进程环境变量，并按需执行 Fail-Closed 出口 IP 断言。
    不会修改当前父进程的 os.environ。
    """
    env = dict(os.environ if base_env is None else base_env)
    registry, cfg_path = load_accounts_registry(config_path)
    if registry is None or cfg_path is None:
        return env, {"isolated": False, "reason": "config_disabled_or_missing", "profile": str(profile or "").strip()}

    strict = bool(registry.get("strict_unknown_profile", False)) if require_registered is None else bool(require_registered)
    # 仅在真实联网校验或调用方显式要求时强制未注册报错，避免离线命令/单测误拦截
    enforce_unknown = strict and (verify_egress or require_registered is True)
    binding = resolve_account_binding(
        profile,
        config_path=cfg_path,
        require_registered=enforce_unknown,
    )
    if binding is None:
        return env, {
            "isolated": False,
            "reason": "profile_not_registered",
            "profile": str(profile or "").strip() or _resolve_default_profile_offline(),
            "config_path": str(cfg_path),
        }

    # 若父环境已显式注入了不同代理且未通过隔离后端，Fail-Closed 告警防误混
    existing_browser_proxy = str(env.get("GFLOW_CLI_BROWSER_PROXY") or "").strip()
    if existing_browser_proxy and validate_proxy_url(existing_browser_proxy) != binding.proxy:
        raise AccountIsolationError(
            f"账号 {binding.profile!r} 的进程环境代理冲突："
            f"当前 GFLOW_CLI_BROWSER_PROXY={existing_browser_proxy}，注册表绑定为 {binding.proxy}。"
            "为防止跨账号串 IP，已中止执行。"
        )

    _apply_binding_to_env(env, binding, isolate_db=isolate_db)

    verified_ip = ""
    skip_egress = str(env.get(ENV_SKIP_EGRESS_CHECK, "")).strip().lower() in {"1", "true", "yes"}
    if verify_egress and not skip_egress:
        verified_ip = verify_proxy_egress_ip(
            binding.proxy,
            binding.expected_ip,
            timeout=binding.egress_timeout_sec,
            urls=binding.egress_check_urls,
            cache_ttl_sec=binding.egress_cache_ttl_sec,
            force_refresh=force_refresh_egress,
        )

    meta = {
        "isolated": True,
        **binding.to_dict(),
        "verified_exit_ip": verified_ip,
        "egress_checked": bool(verify_egress and not skip_egress),
    }
    return env, meta


def enforce_worker_process_isolation(
    profile: str = "",
    *,
    config_path: str | Path | None = None,
    verify_egress: bool = True,
    force_refresh_egress: bool = False,
) -> dict[str, Any]:
    """
    Worker / strict_gflow_command 进程内第二道防线：
    直接将当前进程的 os.environ 对齐到目标 profile 的动态隔离绑定，并验证出口 IP。
    """
    isolated_env, meta = prepare_isolated_env(
        profile,
        base_env=dict(os.environ),
        config_path=config_path,
        verify_egress=verify_egress,
        force_refresh_egress=force_refresh_egress,
    )
    if meta.get("isolated"):
        for key in (
            "GFLOW_CLI_PROFILE",
            "GFLOW_CLI_BROWSER_PROXY",
            "HTTPS_PROXY",
            "HTTP_PROXY",
            "https_proxy",
            "http_proxy",
            "NO_PROXY",
            "no_proxy",
            "GFLOW_CLI_DB_PATH",
            "GFLOW_DB_PATH",
        ):
            if key in isolated_env:
                os.environ[key] = isolated_env[key]
        os.environ.pop("ALL_PROXY", None)
        os.environ.pop("all_proxy", None)
    return meta


def list_registered_accounts(config_path: str | Path | None = None) -> tuple[list[AccountIsolationBinding], Path | None]:
    registry, cfg_path = load_accounts_registry(config_path)
    if registry is None or cfg_path is None:
        return [], cfg_path
    accounts = registry.get("accounts") or {}
    bindings = [
        _build_binding(name, entry, registry, cfg_path)
        for name, entry in accounts.items()
        if isinstance(entry, dict)
    ]
    return bindings, cfg_path


def register_account(
    *,
    profile: str,
    proxy: str,
    expected_ip: str,
    role: str = "",
    email: str = "",
    ledger_path: str = "",
    lock_path: str = "",
    isolate_db: bool = False,
    notes: str = "",
    config_path: str | Path | None = None,
) -> tuple[AccountIsolationBinding, Path]:
    """动态注册或更新一个账号的隔离绑定，原子落盘至注册表 JSON。"""
    prof = str(profile or "").strip()
    if not prof:
        raise AccountIsolationError("--profile 不能为空")
    norm_proxy = validate_proxy_url(proxy)
    norm_ip = validate_expected_ip(expected_ip)

    target_cfg = find_accounts_config_path(config_path) or DEFAULT_REPO_CONFIG_PATH
    if target_cfg.is_file():
        data = json.loads(target_cfg.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise AccountIsolationError(f"配置文件格式错误：{target_cfg}")
    else:
        data = {
            "schema_version": 1,
            "enabled": True,
            "strict_unknown_profile": True,
            "split_ledger_by_profile": True,
            "egress_check_urls": list(DEFAULT_EGRESS_URLS),
            "egress_timeout_sec": DEFAULT_EGRESS_TIMEOUT_SEC,
            "egress_cache_ttl_sec": DEFAULT_EGRESS_CACHE_TTL_SEC,
            "accounts": {},
        }
    accounts = data.setdefault("accounts", {})
    if not isinstance(accounts, dict):
        raise AccountIsolationError(f"accounts 字段必须是对象：{target_cfg}")

    slug = _safe_profile_slug(prof)
    entry: dict[str, Any] = {
        "role": role.strip(),
        "email": email.strip(),
        "proxy": norm_proxy,
        "expected_ip": norm_ip,
        "ledger_path": ledger_path.strip() or f"~/.gemini/gflow_traffic_ledger_{slug}.json",
        "lock_path": lock_path.strip() or f"~/.gemini/gflow_traffic_ledger_{slug}.lock",
        "isolate_db": bool(isolate_db),
    }
    if notes.strip():
        entry["notes"] = notes.strip()
    accounts[prof] = entry

    target_cfg.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_cfg.with_suffix(target_cfg.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, target_cfg)

    return _build_binding(prof, entry, data, target_cfg), target_cfg


def remove_account(profile: str, *, config_path: str | Path | None = None) -> tuple[bool, Path]:
    target_cfg = find_accounts_config_path(config_path) or DEFAULT_REPO_CONFIG_PATH
    if not target_cfg.is_file():
        raise AccountIsolationError(f"配置文件不存在：{target_cfg}")
    data = json.loads(target_cfg.read_text(encoding="utf-8"))
    accounts = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(accounts, dict):
        raise AccountIsolationError(f"配置文件格式错误：{target_cfg}")
    removed = accounts.pop(profile, None) is not None
    if removed:
        tmp_path = target_cfg.with_suffix(target_cfg.suffix + ".tmp")
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, target_cfg)
    return removed, target_cfg


def _is_pid_alive_local(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
            )
            if not handle:
                return ctypes.windll.kernel32.GetLastError() != 87
            try:
                code = ctypes.c_ulong()
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _find_active_flow_daemons(bindings: list[AccountIsolationBinding]) -> list[dict[str, Any]]:
    """检查已注册账号是否存在存活的 daemon 或持锁进程，防止热态拆分共用 gflow.db。"""
    active: list[dict[str, Any]] = []
    seen_files: set[Path] = set()
    for b in bindings:
        slug = _safe_profile_slug(b.profile)
        candidates = [
            b.ledger_path.parent / f"gflow_video_daemon_{slug}.json",
            b.ledger_path.with_name(f"{b.ledger_path.stem}_daemon_{slug}.json"),
            b.lock_path,
        ]
        for cand in candidates:
            try:
                rc = cand.resolve()
            except OSError:
                rc = cand
            if rc in seen_files or not cand.is_file():
                continue
            seen_files.add(rc)
            try:
                data = json.loads(cand.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            try:
                pid = int(data.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            if pid > 0 and _is_pid_alive_local(pid):
                active.append({"profile": b.profile, "pid": pid, "file": str(cand)})
    return active


def _sqlite_backup_file(src_path: Path, dst_path: Path) -> None:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_path.exists():
        dst_path.unlink()
    with contextlib.closing(sqlite3.connect(str(src_path), timeout=10.0)) as src_conn:
        with contextlib.closing(sqlite3.connect(str(dst_path), timeout=10.0)) as dst_conn:
            src_conn.backup(dst_conn)
            dst_conn.commit()


def _count_profile_rows(conn: sqlite3.Connection, profile: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    for tbl in tables:
        if tbl == "sqlite_sequence" or tbl.startswith("sqlite_"):
            continue
        cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
        if tbl == "profiles" and "name" in cols:
            counts[tbl] = int(conn.execute('SELECT count(*) FROM "profiles" WHERE name = ?', (profile,)).fetchone()[0])
        elif "profile_name" in cols:
            counts[tbl] = int(conn.execute(f'SELECT count(*) FROM "{tbl}" WHERE profile_name = ?', (profile,)).fetchone()[0])
    return counts


def _prune_db_to_profile(db_path: Path, profile: str) -> dict[str, int]:
    with contextlib.closing(sqlite3.connect(str(db_path), timeout=10.0)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        for tbl in tables:
            if tbl in ("schema_migrations", "sqlite_sequence") or tbl.startswith("sqlite_"):
                continue
            cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
            if tbl == "profiles" and "name" in cols:
                conn.execute('DELETE FROM "profiles" WHERE name != ?', (profile,))
            elif "profile_name" in cols:
                conn.execute(f'DELETE FROM "{tbl}" WHERE profile_name IS NULL OR profile_name != ?', (profile,))
        if "operation_assets" in tables and "operations" in tables:
            conn.execute('DELETE FROM "operation_assets" WHERE operation_id NOT IN (SELECT id FROM "operations")')
        if "scene_clips" in tables and "scenes" in tables:
            conn.execute('DELETE FROM "scene_clips" WHERE scene_id NOT IN (SELECT id FROM "scenes")')
        conn.commit()
        chk = conn.execute("PRAGMA integrity_check").fetchone()
        if not chk or str(chk[0]).lower() != "ok":
            raise AccountIsolationError(f"分库完整性校验失败 ({db_path}): {chk}")
        conn.execute("VACUUM")
        counts = _count_profile_rows(conn, profile)
    return counts


def split_shared_gflow_db(
    *,
    source_db: str | Path | None = None,
    config_path: str | Path | None = None,
    backup_dir: str | Path | None = None,
    profiles: list[str] | None = None,
    apply: bool = False,
    enable_config: bool = False,
    force_overwrite: bool = False,
) -> dict[str, Any]:
    """
    将共用 gflow.db 按注册表账号无损拆分为独立 gflow_<profile>.db（含一致性备份与行数核验）。
    任一已注册账号存在存活 daemon 或持锁进程时直接拒拆，防止热态写锁损坏数据库。
    """
    bindings, cfg_path = list_registered_accounts(config_path)
    if not bindings or cfg_path is None:
        raise AccountIsolationError("未发现有效的账号隔离注册表，无法执行分库。")

    src = Path(source_db).expanduser() if source_db else (_default_gflow_home() / "gflow.db")
    if not src.is_file():
        raise AccountIsolationError(f"源共用数据库不存在：{src}")

    active = _find_active_flow_daemons(bindings)
    if active and apply:
        raise AccountIsolationError(
            f"检测到存活 Flow daemon/持锁进程，拒绝在热态下拆分共用库：{active}。"
            "请先停止所有账号的 daemon 并确认无在途任务后再执行 split-db --apply。"
        )

    filter_set = {p.strip() for p in (profiles or []) if p.strip()}
    selected = [b for b in bindings if not filter_set or b.profile in filter_set]
    if not selected:
        raise AccountIsolationError(f"未匹配到待分库账号：{sorted(filter_set)}")

    with contextlib.closing(sqlite3.connect(f"file:{src.resolve().as_posix()}?mode=ro", uri=True, timeout=5.0)) as ro_conn:
        expected_counts = {b.profile: _count_profile_rows(ro_conn, b.profile) for b in selected}

    plan_entries: list[dict[str, Any]] = []
    for b in selected:
        slug = _safe_profile_slug(b.profile)
        target = b.db_path or (src.parent / f"gflow_{slug}.db")
        if target.resolve() == src.resolve():
            raise AccountIsolationError(f"账号 {b.profile!r} 的目标分库路径与源库相同：{target}")
        if target.exists() and not force_overwrite and apply:
            raise AccountIsolationError(f"目标分库已存在（如需覆盖请显式传 --force-overwrite）：{target}")
        plan_entries.append({
            "profile": b.profile,
            "target_db": str(target),
            "exists": target.exists(),
            "expected_counts": expected_counts[b.profile],
        })

    if not apply:
        return {
            "ok": True,
            "dry_run": True,
            "source_db": str(src),
            "config_path": str(cfg_path),
            "active_daemons": active,
            "targets": plan_entries,
            "enable_config": bool(enable_config),
        }

    ts_tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bdir = Path(backup_dir).expanduser() if backup_dir else (src.parent / "backups")
    backup_path = bdir / f"{src.stem}.pre_split.{ts_tag}{src.suffix}"
    _sqlite_backup_file(src, backup_path)

    split_results: list[dict[str, Any]] = []
    for item in plan_entries:
        prof = item["profile"]
        target = Path(item["target_db"])
        tmp_db = target.with_name(f"{target.name}.tmp.{os.getpid()}")
        try:
            _sqlite_backup_file(backup_path, tmp_db)
            actual_counts = _prune_db_to_profile(tmp_db, prof)
            if actual_counts != item["expected_counts"]:
                raise AccountIsolationError(
                    f"账号 {prof!r} 分库行数核验不一致：expected={item['expected_counts']} actual={actual_counts}"
                )
            for suffix in ("-wal", "-shm"):
                side = Path(str(target) + suffix)
                if side.exists():
                    side.unlink()
            os.replace(str(tmp_db), str(target))
            for suffix in ("-wal", "-shm"):
                side = Path(str(tmp_db) + suffix)
                if side.exists():
                    with contextlib.suppress(OSError):
                        side.unlink()
            split_results.append({
                "profile": prof,
                "target_db": str(target),
                "size_bytes": target.stat().st_size,
                "counts": actual_counts,
            })
        finally:
            if tmp_db.exists():
                with contextlib.suppress(OSError):
                    tmp_db.unlink()

    config_updated = False
    if enable_config:
        raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        acct_map = raw_cfg.get("accounts")
        if isinstance(acct_map, dict):
            for res in split_results:
                entry = acct_map.get(res["profile"])
                if isinstance(entry, dict):
                    entry["isolate_db"] = True
                    entry["db_path"] = res["target_db"]
            tmp_cfg = cfg_path.with_suffix(cfg_path.suffix + ".tmp")
            tmp_cfg.write_text(json.dumps(raw_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_cfg, cfg_path)
            config_updated = True

    return {
        "ok": True,
        "dry_run": False,
        "source_db": str(src),
        "backup_path": str(backup_path),
        "config_path": str(cfg_path),
        "config_updated": config_updated,
        "targets": split_results,
    }


def _build_cli_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Google Flow 多账号动态代理与状态隔离后端 CLI")
    p.add_argument("--config", default="", help="显式指定账号隔离注册表 JSON 路径")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出当前生效注册表中的全部账号绑定")

    p_res = sub.add_parser("resolve", help="解析指定账号的代理、预期 IP、账本与单飞锁")
    p_res.add_argument("--profile", default="", help="账号 profile 名或 role 别名（留空则读取默认账号）")

    p_chk = sub.add_parser("check", help="实测各账号代理出口 IP 是否与预期静态 IP 严格一致（零 Flow 请求）")
    p_chk.add_argument("--profile", default="", help="仅检测指定账号；留空则检测全部已注册账号")

    p_reg = sub.add_parser("register", help="动态注册或更新一个账号的代理与状态隔离绑定")
    p_reg.add_argument("--profile", required=True)
    p_reg.add_argument("--proxy", required=True, help="无密码本地代理，如 http://127.0.0.1:17895")
    p_reg.add_argument("--expected-ip", required=True, help="锁死出口静态公网 IP")
    p_reg.add_argument("--role", default="")
    p_reg.add_argument("--email", default="")
    p_reg.add_argument("--ledger-path", default="")
    p_reg.add_argument("--lock-path", default="")
    p_reg.add_argument("--isolate-db", action="store_true")
    p_reg.add_argument("--notes", default="")

    p_rm = sub.add_parser("remove", help="从注册表中移除指定账号")
    p_rm.add_argument("--profile", required=True)

    p_exec = sub.add_parser("exec", help="在指定账号的独立双代理与出口 IP 断言下执行任意命令")
    p_exec.add_argument("--profile", required=True)
    p_exec.add_argument("--isolate-db", action="store_true")
    p_exec.add_argument("--skip-egress-check", action="store_true")
    p_exec.add_argument("command", nargs=argparse.REMAINDER, help="待执行命令（建议前置 `--`）")

    p_split = sub.add_parser("split-db", help="将共用 gflow.db 按注册表账号无损拆分为独立 gflow_<profile>.db")
    p_split.add_argument("--source", default="", help="源共用 gflow.db 路径（默认自动定位 gflow-cli 目录）")
    p_split.add_argument("--backup-dir", default="", help="一致性备份目录（默认源库同级 backups/）")
    p_split.add_argument("--profiles", default="", help="逗号分隔账号过滤（留空表示全部已注册账号）")
    p_split.add_argument("--apply", action="store_true", help="真实执行拆分（不传则仅 dry-run 预览）")
    p_split.add_argument("--enable-config", action="store_true", help="配合 --apply 同步将注册表 isolate_db 设为 true 并写入 db_path")
    p_split.add_argument("--force-overwrite", action="store_true", help="允许覆盖已存在的目标分库")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    cfg = args.config or None

    try:
        if args.cmd == "list":
            bindings, cfg_path = list_registered_accounts(cfg)
            print(json.dumps({
                "ok": True,
                "config_path": str(cfg_path) if cfg_path else "",
                "count": len(bindings),
                "accounts": [b.to_dict() for b in bindings],
            }, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "resolve":
            binding = resolve_account_binding(args.profile, config_path=cfg, require_registered=True)
            assert binding is not None
            print(json.dumps({"ok": True, "binding": binding.to_dict()}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "check":
            if args.profile:
                targets = [resolve_account_binding(args.profile, config_path=cfg, require_registered=True)]
            else:
                targets, _ = list_registered_accounts(cfg)
            results: list[dict[str, Any]] = []
            all_ok = True
            seen_ips: dict[str, str] = {}
            for b in targets:
                assert b is not None
                try:
                    actual_ip = verify_proxy_egress_ip(
                        b.proxy, b.expected_ip,
                        timeout=b.egress_timeout_sec,
                        urls=b.egress_check_urls,
                        force_refresh=True,
                    )
                    collision = seen_ips.get(actual_ip)
                    if collision and collision != b.profile:
                        all_ok = False
                        results.append({
                            **b.to_dict(),
                            "ok": False,
                            "actual_ip": actual_ip,
                            "error": f"出口 IP 与账号 {collision} 重叠！",
                        })
                    else:
                        seen_ips[actual_ip] = b.profile
                        results.append({**b.to_dict(), "ok": True, "actual_ip": actual_ip})
                except AccountIsolationError as exc:
                    all_ok = False
                    results.append({**b.to_dict(), "ok": False, "actual_ip": "", "error": str(exc)})
            print(json.dumps({"ok": all_ok, "checked": len(results), "results": results}, ensure_ascii=False, indent=2))
            return 0 if all_ok else 2

        if args.cmd == "register":
            binding, cfg_path = register_account(
                profile=args.profile,
                proxy=args.proxy,
                expected_ip=args.expected_ip,
                role=args.role,
                email=args.email,
                ledger_path=args.ledger_path,
                lock_path=args.lock_path,
                isolate_db=args.isolate_db,
                notes=args.notes,
                config_path=cfg,
            )
            print(json.dumps({"ok": True, "config_path": str(cfg_path), "binding": binding.to_dict()}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "remove":
            removed, cfg_path = remove_account(args.profile, config_path=cfg)
            print(json.dumps({"ok": True, "removed": removed, "profile": args.profile, "config_path": str(cfg_path)}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "exec":
            cmd = list(args.command or [])
            if cmd and cmd[0] == "--":
                cmd = cmd[1:]
            if not cmd:
                raise AccountIsolationError("exec 缺少待执行命令，例如：exec --profile acct_alt -- gflow credits user")
            env, _meta = prepare_isolated_env(
                args.profile,
                config_path=cfg,
                verify_egress=not args.skip_egress_check,
                require_registered=True,
                isolate_db=True if args.isolate_db else None,
                force_refresh_egress=True,
            )
            completed = subprocess.run(cmd, env=env, check=False)
            return int(completed.returncode)

        if args.cmd == "split-db":
            prof_list = [p.strip() for p in str(args.profiles or "").split(",") if p.strip()]
            res = split_shared_gflow_db(
                source_db=args.source or None,
                config_path=cfg,
                backup_dir=args.backup_dir or None,
                profiles=prof_list or None,
                apply=bool(args.apply),
                enable_config=bool(args.enable_config),
                force_overwrite=bool(args.force_overwrite),
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
    except AccountIsolationError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
