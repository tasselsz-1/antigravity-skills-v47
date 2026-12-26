#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google Flow 落盘持久化、单飞互斥锁与防限流熔断控制器 (flow_traffic_guard.py)
- 原子写盘（tmp + fsync + os.replace）与追加式 JSONL 审计日志
- 跨终端单飞锁（concurrency = 1），杜绝多进程并发冲撞 Flow
- 跨会话滚动流量账本（每小时/每日请求上限、单次/可选24h积分预算、最小调用间隔；Google Flow 无官方单日积分上限，24h 积分默认仅作统计不设硬限）
- 429/配额限流定时熔断 + CAPTCHA/登录失效人工解锁熔断（严禁自动重试或绕过验证）
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import inspect
import json
import math
import os
import random
import re
import sqlite3
import subprocess
import sys
import time
import tomllib
import urllib.parse
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flow_account_isolation import (
    AccountIsolationError,
    enforce_worker_process_isolation,
    prepare_isolated_env,
    resolve_account_binding,
    resolve_profile_db_path,
    resolve_profile_ledger_path,
    resolve_profile_lock_path,
)

EXIT_OK = 0
EXIT_TRAFFIC_CAP = 42
EXIT_AUTH_OR_CAPTCHA = 43
EXIT_UNCERTAIN_IN_FLIGHT = 44
EXIT_CREDIT_GUARD = 45
EXIT_MODEL_QUOTA = 46
EXIT_CONTENT_POLICY = 47
EXIT_HARD_BLOCK = 48
EXIT_SAME_IMAGE = 49
EXIT_VALIDATION_ERROR = 2

LOCAL_PRE_SUBMIT_EXIT_CODES = frozenset({2, 8, 11, 13, 17, 18, 23, 24, 28, 29, 32, 36, 37, 39, 45})


def is_local_pre_submit_failure(returncode: int, request_sent: bool | None = None) -> bool:
    """判定是否为未向 Google Flow 发起生成的本地/提交前零令牌失败。"""
    if request_sent is False:
        return True
    if request_sent is True:
        return False
    return int(returncode) in LOCAL_PRE_SUBMIT_EXIT_CODES


def _is_local_unsubmitted_event(event: dict[str, Any]) -> bool:
    """判断账本事件是否为未发包本地失败留痕（request_sent 优先；缺失时 submit_tokens 优先于旧字段 recaptcha_tokens）。"""
    if isinstance(event.get("request_sent"), bool):
        return not event["request_sent"]
    raw_submit = event.get("submit_tokens")
    if raw_submit is not None:
        tokens = max(0, int(raw_submit))
    else:
        raw_tokens = event.get("recaptcha_tokens")
        tokens = 1 if raw_tokens is None else max(0, int(raw_tokens))
    return tokens == 0 and str(event.get("outcome") or "").strip().lower() != "ok"


def _event_recaptcha_tokens(event: dict[str, Any]) -> int:
    raw_tokens = event.get("recaptcha_tokens")
    if raw_tokens is None:
        return 1 if event.get("action") in RECAPTCHA_ACTIONS else 0
    return max(0, int(raw_tokens))


def _event_submit_tokens(event: dict[str, Any]) -> int:
    """读取单条事件的生成提交令牌数（submit_tokens 优先，本地未发包为 0）。"""
    if _is_local_unsubmitted_event(event):
        return 0
    raw_submit = event.get("submit_tokens")
    if raw_submit is not None:
        return max(0, int(raw_submit))
    return _event_recaptcha_tokens(event)


MEDIA_UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
MEDIA_ID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}")


def is_media_uuid(raw: str) -> bool:
    """严格按 gflow_cli/api/video.py 契约判断输入字符串是否为 Flow 站内 8-4-4-4-12 媒体 UUID。"""
    s = str(raw or "").strip()
    if not s:
        return False
    return bool(MEDIA_UUID_RE.fullmatch(s))


def count_local_upload_refs(refs: list[str] | tuple[str, ...] | None) -> int:
    """仅统计非站内 UUID 的真实本地文件路径数（用于精确估算 UPLOAD_IMAGE 令牌与上传缓冲）。"""
    return sum(1 for r in (refs or []) if str(r or "").strip() and not is_media_uuid(str(r)))


def classify_video_media_inputs(
    start_image: str | None = None,
    end_image: str | None = None,
    reference_images: list[str] | tuple[str, ...] | None = None,
) -> tuple[int, list[str]]:
    """
    统一视频媒体槽位分类（严格对齐 gflow_cli/api/video.py 与 flow_video_worker.py）：
    - start_image / end_image：支持 Flow 8-4-4-4-12 站内媒体 UUID（0 本地上传），其余按本地文件计 1；
    - reference_images（--ref）：仅支持本地文件路径，严禁传站内 UUID（返回 invalid_uuid_refs 供预检直接拒绝）。
    返回 (local_upload_count, invalid_uuid_refs)。
    """
    local_count = 0
    for frame in (start_image, end_image):
        s = str(frame or "").strip()
        if s and not is_media_uuid(s):
            local_count += 1
    invalid_uuid_refs: list[str] = []
    for ref in (reference_images or []):
        s = str(ref or "").strip()
        if not s:
            continue
        if is_media_uuid(s):
            invalid_uuid_refs.append(s)
        else:
            local_count += 1
    return local_count, invalid_uuid_refs

DEFAULT_LEDGER_PATH = Path.home() / ".gemini" / "gflow_traffic_ledger.json"
DEFAULT_GLOBAL_LOCK_PATH = Path.home() / ".gemini" / "gflow_single_flight.lock"
DEFAULT_GLOBAL_DISPATCH_LOCK_PATH = Path.home() / ".gemini" / "gflow_global_dispatch.lock"
ENV_GLOBAL_DISPATCH_LOCK = "FLOW_GLOBAL_DISPATCH_LOCK"
DEFAULT_VIDEO_MAX_PER_HOUR = 12
DEFAULT_VIDEO_RECOVERY_MAX_PER_HOUR = 6
RECOMMENDED_VIDEO_MAX_PER_HOUR_CEILING = 12
DEFAULT_VIDEO_MAX_PER_DAY = 0  # Google Flow 官方无单日视频次数上限（风控仅短时记忆）；默认 0 关闭，仅显式传 >0 时启用可选防过度保底
DEFAULT_VIDEO_RECOVERY_MAX_PER_DAY = 0  # 恢复期由双达标与短时窗（10m≤6、1h≤6、S2S 240s）控速，默认不设 24h 次数上限
DEFAULT_IMAGE_MAX_PER_HOUR = 24
DEFAULT_IMAGE_RECOVERY_MAX_PER_HOUR = 15

VIDEO_ACTIONS = ("t2v", "i2v", "r2v", "upscale", "character")
IMAGE_ACTIONS = ("t2i", "i2i", "image_t2i", "image_i2i", "image_upscale")
VIDEO_MODAL_ACTIONS = ("t2v", "i2v", "r2v", "extend", "upscale",
                       "video_t2v", "video_i2v", "video_r2v", "video_extend")
ALL_FLOW_ACTIONS = tuple(dict.fromkeys(VIDEO_ACTIONS + VIDEO_MODAL_ACTIONS + IMAGE_ACTIONS))


def _event_modality(action: str) -> str:
    if action in IMAGE_ACTIONS:
        return "image"
    if action in VIDEO_MODAL_ACTIONS:
        return "video"
    return "character" if action == "character" else ""
# 纳入 10m 生成提交限流窗的动作（character 建档不占用生成提交令牌）
RECAPTCHA_ACTIONS = VIDEO_MODAL_ACTIONS + IMAGE_ACTIONS

_IMAGE_MODEL_ALIASES = {
    "nano3": "nano3",
    "nano-3": "nano3",
    "nano-banana-3": "nano3",
    "nano_banana_3": "nano3",
    "nanobanana3": "nano3",
    "beluga_thinking_med": "nano3",
    "beluga-thinking-med": "nano3",
    "paper_volcano": "nano3",
    "paper-volcano": "nano3",
    "nano2": "nano2",
    "nano2.1": "nano2",
    "nano21": "nano2",
    "nano-2.1": "nano2",
    "nano-banana-2": "nano2",
    "nano-banana-2.1": "nano2",
    "narwhal": "nano2",
    "beluga": "nano2",
    "nano2-lite": "nano2-lite",
    "nano-2-lite": "nano2-lite",
    "nano-banana-2-lite": "nano2-lite",
    "harbor_seal": "nano2-lite",
    "nano-pro": "nano-pro",
    "nanopro": "nano-pro",
    "nano-banana-pro": "nano-pro",
    "gem_pix_2": "nano-pro",
}

_DEPRECATED_IMAGE_MODELS = {"image4", "imagen4", "imagen-4", "imagen_3_5"}

_MODEL_QUOTA_PATTERNS = (
    r"per_model_daily_quota",
    r"reached the daily limit for",
    r"daily limit for nano banana",
    r"daily quota",
    r"daily limit exceeded",
    r"model quota exceeded",
    r"try using a different model",
)

_CONTENT_POLICY_PATTERNS = (
    r"contentpolicyerror",
    r"public_error_unsafe",
    r"public_error_image_filtered",
    r"image_filtered",
    r"public_error_prominent_people_filter_failed",
    r"public_error_danger_filter",
    r"danger_filter",
    r"public_error_minor",
    r"public_error_violence",
    r"prominent_people_filter",
    r"prominent\s+people",
    r"might violate our policies",
    r"violates? our (content )?polic",
    r"safety filter",
)

_WAF_PATTERNS = (
    r"\bwafrejectionerror\b",
    r"\bpublic_error_unusual_activity\b",
    r"\bunusual activity\b",
    r"\bhttp\s*403\b",
    r"\bforbidden\b",
)

_HARD_MANUAL_PATTERNS = (
    r"\bcaptcha\b",
    r"\brecaptcha\b",
    r"\bturnstile\b",
    r"\bverify you are human\b",
    r"\bhuman verification\b",
    r"\banti[- ]?bot\b",
    r"\bchallenge\b",
    r"\bconfirm it'?s you\b",
    r"\bnot logged in\b",
    r"\bsession expired\b",
    r"\blogin required\b",
    r"\bunauthorized\b",
    r"\bforbidden\b",
    r"\bhttp\s*401\b",
    r"\bhttp\s*403\b",
    r"\brevoked session\b",
    r"\bauth login\b",
    r"\bwafrejectionerror\b",
    r"\bpublic_error_unusual_activity\b",
    r"\bunusual activity\b",
)

_RATE_LIMIT_PATTERNS = (
    r"\b429\b",
    r"\btoo many requests\b",
    r"requesting generations too quickly",
    r"generating prompts too quickly",
    r"error\s*code\s*253\b",
    r"\brate[- ]?limit",
    r"\bquota exceeded\b",
    r"\bquota reached\b",
    r"\bresource_exhausted\b",
    r"\bthrottl",
    r"\boverloaded\b",
    r"\btemporarily unavailable\b",
    r"\btry again later\b",
    r"\bhigh demand\b",
)


def normalize_image_model(model: str) -> str:
    raw = str(model or "nano3").strip().lower()
    if raw in _DEPRECATED_IMAGE_MODELS:
        raise ValueError(f"模型 {model!r} 已于 2026-07 从 Google Flow 下架，严禁调用；请改用 nano3 / nano2 / nano-pro / nano2-lite。")
    if raw not in _IMAGE_MODEL_ALIASES:
        raise ValueError(f"不支持的 Flow 生图模型: {model!r}（仅支持 nano3 / nano2 / nano-pro / nano2-lite）")
    return _IMAGE_MODEL_ALIASES[raw]


def image_ref_cap(model: str) -> int:
    norm = normalize_image_model(model)
    if norm == "nano3":
        return 14
    return 3 if norm == "nano2-lite" else 10


def image_quota_pool(action: str, model: str = "nano3", scale: str = "") -> str:
    act = str(action or "").strip().lower()
    if act == "image_upscale":
        sc = str(scale or "2k").strip().lower()
        return "image_upscale_4k" if sc == "4k" else "image_upscale_2k"
    norm = normalize_image_model(model)
    if norm == "nano3":
        return "nano3_1k"
    return "nano_pro" if norm == "nano-pro" else "nano2_shared"


def is_peak_hours(current_ts: float | None = None) -> bool:
    """Google Flow 全球高峰期：UTC 14:00-17:00（北京时间 22:00-01:00）。"""
    t = now_ts() if current_ts is None else float(current_ts)
    utc_hour = datetime.fromtimestamp(t, tz=timezone.utc).hour
    return 14 <= utc_hour < 17


def next_utc_midnight_ts(current_ts: float | None = None) -> float:
    """返回下一个 UTC 00:00（北京时间 08:00）时间戳。"""
    t = now_ts() if current_ts is None else float(current_ts)
    dt = datetime.fromtimestamp(t, tz=timezone.utc)
    next_day = dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() + 86400.0
    return next_day


def now_ts() -> float:
    return time.time()


def iso_now(ts: float | None = None) -> str:
    t = now_ts() if ts is None else ts
    return datetime.fromtimestamp(t, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def atomic_write_text(path: Path, content: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f"{target.name}.tmp.{os.getpid()}.{int(time.time() * 1000) % 100000}"
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        for i in range(5):
            try:
                os.replace(str(tmp), str(target))
                break
            except PermissionError:
                if i == 4:
                    raise
                time.sleep(0.03 * (i + 1))
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()


def atomic_write_json(path: Path, data: Any) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    atomic_write_text(path, payload + "\n")


def load_json_safe(path: Path, default: Any = None) -> Any:
    p = Path(path)
    if not p.is_file():
        return default
    return json.loads(p.read_text(encoding="utf-8-sig"))


def canonical_json_digest(data: Any) -> str:
    """返回 JSON 数据的规范化 SHA-256 摘要，用于在锁内校验计划文件快照一致性。"""
    payload = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_file_sha256(path: str | Path) -> str:
    """读取文件（64KB 分块）并返回小写十六进制 SHA-256；路径为空、不存在或不可读时返回空字符串。"""
    if not path or not str(path).strip():
        return ""
    try:
        p = Path(path)
        if not p.is_file():
            return ""
        h = hashlib.sha256()
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest().lower()
    except (OSError, ValueError, TypeError):
        return ""


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": iso_now(), **record}
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with target.open("a", encoding="utf-8", newline="\n") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


def _pid_alive(pid: int) -> bool:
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
                # ERROR_INVALID_PARAMETER indicates a nonexistent PID. Access denied is inconclusive.
                return ctypes.windll.kernel32.GetLastError() != 87
            try:
                code = ctypes.c_ulong()
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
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


@contextlib.contextmanager
def _acquire_reclaim_mutex(claim: Path):
    """基于 OS 内核文件锁的失效锁回收互斥（Windows: msvcrt.locking；POSIX: fcntl.flock + inode 核验）。

    协调文件永不 unlink，避免路径替换导致多竞争者锁定不同 inode；
    持有进程异常崩溃时由操作系统内核立即释放锁，无需超时等待或解析文件内容。
    """
    claim.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR
    try:
        fd = os.open(str(claim), flags, 0o600) if os.name != "nt" else os.open(str(claim), flags)
    except OSError:
        yield False
        return
    locked = False
    try:
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                st_fd = os.fstat(fd)
                st_path = os.stat(str(claim))
                if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
                    raise OSError("reclaim mutex inode replaced")
        except OSError:
            locked_ok = False
        else:
            locked_ok = True
        yield locked_ok
    finally:
        if locked:
            with contextlib.suppress(OSError):
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


class SingleFlightLock:
    """跨终端单飞互斥文件锁，确保同一时刻只有 1 个进程访问 Google Flow。"""

    def __init__(self, lock_path: Path = DEFAULT_GLOBAL_LOCK_PATH, stale_after_sec: float = 3600.0) -> None:
        self.lock_path = Path(lock_path)
        self.stale_after_sec = stale_after_sec
        self._acquired = False

    @staticmethod
    def _inspect_lock_file(path: Path, stale_after_sec: float) -> tuple[int, bool]:
        try:
            raw_bytes = path.read_bytes()
        except OSError:
            return -1, False
        try:
            meta = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(meta, dict):
                raise ValueError("lock metadata must be a JSON object")
            raw_pid = meta.get("pid")
            if isinstance(raw_pid, bool):
                raise ValueError("lock pid must not be bool")
            owner_pid = int(raw_pid or -1)
            if owner_pid > 0:
                return owner_pid, not _pid_alive(owner_pid)
            raw_ts = meta["ts"]
            if isinstance(raw_ts, bool):
                raise ValueError("lock ts must not be bool")
            created = float(raw_ts)
            if not (0.0 < created < float("inf")):
                raise ValueError("lock ts must be finite positive")
            return owner_pid, now_ts() - created > stale_after_sec
        except (UnicodeDecodeError, ValueError, TypeError, AttributeError, KeyError, OverflowError):
            return -1, False

    def _owner_status(self) -> tuple[int, bool]:
        return self._inspect_lock_file(self.lock_path, self.stale_after_sec)

    def _remove_stale_lock(self) -> bool:
        # Recheck under an OS-kernel mutex so contenders share one inode and crashes auto-release.
        claim = self.lock_path.with_name(self.lock_path.name + ".reclaim")
        with _acquire_reclaim_mutex(claim) as acquired:
            if not acquired:
                return False
            _, stale = self._owner_status()
            if not stale:
                return False
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                return True
            except OSError:
                return False
            return True

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    info = json.dumps({"pid": os.getpid(), "created_at": iso_now(), "ts": now_ts()})
                    os.write(fd, info.encode("utf-8"))
                finally:
                    os.close(fd)
                self._acquired = True
                return
            except FileExistsError:
                owner_pid, stale = self._owner_status()
                if stale and attempt == 0 and self._remove_stale_lock():
                    continue
                raise RuntimeError(
                    f"检测到另一个 Flow 执行进程正在运行（lock={self.lock_path}, pid={owner_pid}）。"
                    f"为防止触发 Google Flow 并发限流，已拒绝启动。"
                )

    def release(self) -> None:
        if self._acquired:
            with contextlib.suppress(OSError):
                self.lock_path.unlink()
            self._acquired = False

    def __enter__(self) -> "SingleFlightLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


@contextlib.contextmanager
def flow_state_locks(account_lock_path: Path, state_path: Path):
    """按状态锁、账号锁的次序保护同一轮状态读改写。"""
    state_lock_path = Path(state_path).with_suffix(".lock").resolve()
    account_lock_path = Path(account_lock_path).resolve()
    with contextlib.ExitStack() as locks:
        locks.enter_context(SingleFlightLock(state_lock_path))
        if account_lock_path != state_lock_path:
            locks.enter_context(SingleFlightLock(account_lock_path))
        yield


def resolve_global_dispatch_lock_path(account_lock_path: Path | None = None) -> Path | None:
    """解析全机跨账号发包互斥锁路径（同一时刻全机仅允许 1 个账号执行上传/提交/下载，冷却期自动让锁）。"""
    env_raw = str(os.environ.get(ENV_GLOBAL_DISPATCH_LOCK, "") or "").strip()
    if env_raw:
        if env_raw.lower() in {"none", "off", "disable", "disabled"}:
            return None
        return Path(env_raw).expanduser().resolve()
    if account_lock_path is not None:
        return (Path(account_lock_path).resolve().parent / "gflow_global_dispatch.lock").resolve()
    return DEFAULT_GLOBAL_DISPATCH_LOCK_PATH.resolve()


def inspect_global_dispatch_lock(lock_path: Path | None = None) -> dict[str, Any]:
    """只读查看跨账号发包互斥锁当前持有状态。"""
    resolved = resolve_global_dispatch_lock_path() if lock_path is None else Path(lock_path).resolve()
    if resolved is None:
        return {"enabled": False, "path": "", "locked": False, "stale": False, "pid": 0, "profile": "", "action": "", "job_id": "", "age_sec": 0.0}
    if not resolved.is_file():
        return {"enabled": True, "path": str(resolved), "locked": False, "stale": False, "pid": 0, "profile": "", "action": "", "job_id": "", "age_sec": 0.0}
    owner_pid, stale = SingleFlightLock._inspect_lock_file(resolved, 1800.0)
    meta: dict[str, Any] = {}
    with contextlib.suppress(OSError, ValueError):
        raw = json.loads(resolved.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            meta = raw
    created_ts = float(meta.get("ts") or 0.0) if isinstance(meta.get("ts"), (int, float)) else 0.0
    age = max(0.0, now_ts() - created_ts) if created_ts > 0.0 else 0.0
    return {
        "enabled": True,
        "path": str(resolved),
        "locked": not stale,
        "stale": bool(stale),
        "pid": owner_pid if owner_pid > 0 else 0,
        "profile": str(meta.get("profile") or ""),
        "action": str(meta.get("action") or ""),
        "job_id": str(meta.get("job_id") or ""),
        "age_sec": round(age, 1),
    }


class GlobalDispatchLock:
    """
    全机跨账号单发互斥锁（仅包住单条任务的上传/提交/等待周期，进入短冷/长冷前即释放）：
    - 严禁两个账号在同一时刻并发向 Google Flow 发包申请（防击穿并发/带宽/风控上限）；
    - 允许独立 DB + 独立 IP 的双号热会话在对方冷却间隔期内分时交错推进；
    - 遇他号持锁时礼貌等待并在崩溃残留时自动回收，绝不静默跳过。
    """

    def __init__(
        self,
        lock_path: Path | None = DEFAULT_GLOBAL_DISPATCH_LOCK_PATH,
        *,
        profile: str = "",
        action: str = "",
        job_id: str = "",
        stale_after_sec: float = 1800.0,
        wait_timeout_sec: float = 1800.0,
        poll_min_sec: float = 0.4,
        poll_max_sec: float = 1.0,
    ) -> None:
        self.lock_path = Path(lock_path) if lock_path is not None else None
        self.profile = str(profile or "").strip()
        self.action = str(action or "").strip()
        self.job_id = str(job_id or "").strip()
        self.stale_after_sec = float(stale_after_sec)
        self.wait_timeout_sec = max(0.0, float(wait_timeout_sec))
        self.poll_min_sec = max(0.01, float(poll_min_sec))
        self.poll_max_sec = max(self.poll_min_sec, float(poll_max_sec))
        self._acquired = False
        self.waited_sec = 0.0

    def _remove_stale_lock(self) -> bool:
        assert self.lock_path is not None
        claim = self.lock_path.with_name(self.lock_path.name + ".reclaim")
        with _acquire_reclaim_mutex(claim) as acquired:
            if not acquired:
                return False
            _, stale = SingleFlightLock._inspect_lock_file(self.lock_path, self.stale_after_sec)
            if not stale:
                return False
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                return True
            except OSError:
                return False
            return True

    def acquire(self) -> float:
        if self.lock_path is None:
            self._acquired = False
            self.waited_sec = 0.0
            return 0.0
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        start = time.monotonic()
        announced = False
        while True:
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    info = json.dumps(
                        {
                            "pid": os.getpid(),
                            "profile": self.profile,
                            "action": self.action,
                            "job_id": self.job_id,
                            "created_at": iso_now(),
                            "ts": now_ts(),
                        },
                        ensure_ascii=False,
                    )
                    os.write(fd, info.encode("utf-8"))
                finally:
                    os.close(fd)
                self._acquired = True
                self.waited_sec = max(0.0, time.monotonic() - start)
                if announced:
                    print(
                        f"[跨账号发包互斥] {self.profile or 'default'} 已获取发包权（等待 {self.waited_sec:.1f}s），继续执行 {self.action}/{self.job_id}",
                        file=sys.stderr,
                    )
                return self.waited_sec
            except FileExistsError:
                owner_pid, stale = SingleFlightLock._inspect_lock_file(self.lock_path, self.stale_after_sec)
                if stale and self._remove_stale_lock():
                    continue
                if owner_pid == os.getpid():
                    raise RuntimeError(f"检测到同进程重复获取跨账号发包互斥锁（lock={self.lock_path}）")
                elapsed = time.monotonic() - start
                if elapsed >= self.wait_timeout_sec:
                    meta_info = inspect_global_dispatch_lock(self.lock_path)
                    raise RuntimeError(
                        f"等待跨账号发包互斥锁超时（{self.wait_timeout_sec:.0f}s）："
                        f"当前由 {meta_info.get('profile') or f'pid={owner_pid}'} 持有 "
                        f"({meta_info.get('action')}/{meta_info.get('job_id')}, lock={self.lock_path})"
                    )
                if not announced:
                    meta_info = inspect_global_dispatch_lock(self.lock_path)
                    holder = meta_info.get("profile") or f"pid={owner_pid}"
                    print(
                        f"[跨账号发包互斥] {self.profile or 'default'} 暂候："
                        f"等待 {holder} 完成当前请求 ({meta_info.get('action')}/{meta_info.get('job_id')}) 后再发包...",
                        file=sys.stderr,
                    )
                    announced = True
                remaining = self.wait_timeout_sec - elapsed
                step = min(remaining, random.uniform(self.poll_min_sec, self.poll_max_sec))
                if step > 0:
                    time.sleep(step)

    def release(self) -> None:
        if self._acquired and self.lock_path is not None:
            with contextlib.suppress(OSError):
                self.lock_path.unlink()
            self._acquired = False

    def __enter__(self) -> "GlobalDispatchLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def parse_retry_after_sec(text: str) -> float:
    """从错误文本/JSON 中解析 Retry-After 或 retryAfter 冷却秒数（上限 86400s）。"""
    if not text:
        return 0.0
    m_hdr = re.search(r"Retry-After\s*:\s*(\d+(?:\.\d+)?)", text, re.I)
    if m_hdr:
        try:
            val = float(m_hdr.group(1))
            if val > 0.0:
                return min(86400.0, val)
        except ValueError:
            pass
    m_json = re.search(r"retryAfter[\"']?\s*[:=]\s*[\"']?([^\"'\s,}]+)", text, re.I)
    if m_json:
        raw = m_json.group(1).strip()
        num_str = raw[:-1] if raw.lower().endswith("s") and len(raw) > 1 else raw
        try:
            val = float(num_str)
            if val > 0.0:
                return min(86400.0, val)
        except ValueError:
            pass
        try:
            iso_str = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            dt = datetime.fromisoformat(iso_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delta = dt.timestamp() - now_ts()
            if delta > 0.0:
                return min(86400.0, delta)
        except ValueError:
            pass
    return 0.0


def is_upload_rate_limit(stdout: str, stderr: str) -> bool:
    """仅当同时命中 429/限流信号且明确指向资产上传路径时返回 True。"""
    blob = f"{stdout or ''}\n{stderr or ''}".lower()
    has_rate = bool(re.search(r"(?:\b429\b|\bthrottl|\brate[- ]?limit|\bresource_exhausted\b)", blob))
    if not has_rate:
        return False
    return bool(
        re.search(
            r"(?:post\s+/assets|uploaduserimage|upload_image|upload\s+image|asset\s+upload|media\s+upload)",
            blob,
        )
    )


FLOW_RUNTIME_ENV = {
    "GFLOW_CLI_BROWSER_VISIBILITY": "headed",
    "GFLOW_CLI_TRANSPORT": "ui_automation",
    "GFLOW_CLI_CONCURRENCY": "1",
    "GFLOW_CLI_BROWSER_ENGINE": "playwright",
    "GFLOW_CLI_UPDATE_CHECK": "0",
    "GFLOW_CLI_WIRE_READS": "0",
}
FLOW_DEFAULT_BROWSER_WINDOW_POSITION = "80,60"
FLOW_DEFAULT_AGENT_CENTRIC_COMPOSER = "1"
DAEMON_IDLE_TIMEOUT = 1500.0
# ui_automation 模式下同项目通过临时副页签隔离下载，主编辑页签持续留页累积 会话风控 行为信任；
# 日常 24 次（随机 20-24）仅作长会话兜底，主动换页由 1800s (30m) 空闲回收（兼容视频 12–20m 波间休整）+ 55m 长时老化 + 遇 403 必毁驱动。
DAEMON_PAGE_MAX_MINTS = 24
DAEMON_PAGE_MAX_MINTS_DIRECT_HTTP = 9
DAEMON_PAGE_MAX_AGE = 3300.0
DAEMON_PAGE_MAX_IDLE = 1800.0
FLOW_EXISTING_REF_WAIT_S = 18.0
# The SDK starts its deadline before the first lookup. Measured ~10 s per
# sequential mention. Extra budget is eligibility for recovery, never a sleep.
FLOW_EXTRA_REF_WINDOW_S = 12.0
FLOW_EXISTING_REF_RELOAD_PAUSE_S = 6.5
# 生成后签名 CDN 图片下载超时与纯 CDN 重试护栏（仅作用于 flow-content.google GET，0 提交额度）
FLOW_IMAGE_DOWNLOAD_TIMEOUT_MS = 300_000
FLOW_IMAGE_DOWNLOAD_MAX_ATTEMPTS = 2
FLOW_IMAGE_DOWNLOAD_RETRY_MIN_SEC = 2.5
FLOW_IMAGE_DOWNLOAD_RETRY_MAX_SEC = 4.5
_AGY_IMAGE_DOWNLOAD_TIMEOUT_MS: contextvars.ContextVar[int] = contextvars.ContextVar(
    "_agy_image_download_timeout_ms", default=0
)
_AGY_VIDEO_SUBMIT_ACTIVE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_agy_video_submit_active", default=False
)


def _is_image_download_timeout_error(exc: BaseException) -> bool:
    """判断异常是否属于生成后签名 CDN 下载阶段的网络超时（严格排除 WAF/4xx/5xx/格式错误）。"""
    non_retry_names = {
        "WafRejectionError",
        "RateLimitError",
        "AuthExpiredError",
        "ContentPolicyError",
        "WireFormatError",
        "QuotaExhaustedError",
        "FlowApiError",
        "ConfigurationError",
    }
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        cls_name = type(cur).__name__
        if cls_name in non_retry_names:
            return False
        status = getattr(cur, "status_code", None)
        if status is None:
            status = getattr(cur, "http_status", None)
        if isinstance(status, int) and status >= 400:
            return False
        if isinstance(cur, (TimeoutError, asyncio.TimeoutError)) or "TimeoutError" in cls_name:
            return True
        msg = str(cur).lower()
        if any(tok in msg for tok in ("timeout", "timed out", "ms exceeded")):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _patch_request_context_get_for_image_download(req_cls: Any) -> bool:
    """幂等挂钩 APIRequestContext.get：仅在 download_image 上下文变量激活时将超时提至 FLOW_IMAGE_DOWNLOAD_TIMEOUT_MS。"""
    orig_get = getattr(req_cls, "get", None)
    if not callable(orig_get):
        return False
    if getattr(orig_get, "_agy_download_timeout_patched", False):
        return True

    async def _patched_request_get(req_self: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
        override_ms = int(_AGY_IMAGE_DOWNLOAD_TIMEOUT_MS.get() or 0)
        if override_ms > 0:
            cur_t = kwargs.get("timeout")
            if cur_t is None or (isinstance(cur_t, (int, float)) and float(cur_t) < float(override_ms)):
                kwargs["timeout"] = float(override_ms)
        return await orig_get(req_self, url, *args, **kwargs)

    _patched_request_get._agy_download_timeout_patched = True  # type: ignore[attr-defined]
    try:
        setattr(req_cls, "get", _patched_request_get)
        return True
    except (AttributeError, TypeError):
        return False


def supported_gflow_version(value: Any) -> bool:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:\.post\d+)?", str(value))
    return bool(match and tuple(map(int, match.groups())) >= (0, 110, 0))


def has_proxy_configured(env=None) -> tuple[bool, list[str]]:
    source = os.environ if env is None else env
    keys = ("GFLOW_CLI_BROWSER_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")
    configured = [key for name in keys for key in (name, name.lower())
                  if key in source and str(source[key]).strip()]
    return bool(configured), list(dict.fromkeys(k.upper() for k in configured))


def resolve_flow_runtime_env(transport: str = "ui_automation", env=None) -> tuple[dict[str, str], dict[str, Any]]:
    proxy, names = has_proxy_configured(env)
    if transport not in {"ui_automation", "auto"}:
        raise ValueError(f"不支持的传输策略 {transport!r}")
    reason = "explicit_browser"
    if transport == "auto":
        reason = "proxy_requires_browser" if proxy else "browser_transport_only"
    return dict(FLOW_RUNTIME_ENV), {"requested": transport, "effective": "ui_automation",
                                   "reason": reason, "proxy_variables": names}


def apply_flow_runtime_env(env: dict[str, str] | Any) -> None:
    """注入统一 Flow 运行时环境变量，设置屏内有头窗口坐标并默认开启 agent-centric 直出兼容开关。"""
    env.update(FLOW_RUNTIME_ENV)
    if "GFLOW_CLI_BROWSER_WINDOW_POSITION" not in env:
        override = os.environ.get("AGY_FLOW_WINDOW_POSITION")
        env["GFLOW_CLI_BROWSER_WINDOW_POSITION"] = (
            FLOW_DEFAULT_BROWSER_WINDOW_POSITION if override is None else override.strip()
        )
    if "GFLOW_CLI_AGENT_CENTRIC_COMPOSER" not in env:
        override_ac = os.environ.get("AGY_FLOW_AGENT_CENTRIC_COMPOSER")
        env["GFLOW_CLI_AGENT_CENTRIC_COMPOSER"] = (
            FLOW_DEFAULT_AGENT_CENTRIC_COMPOSER if override_ac is None else override_ac.strip()
        )


async def _human_bezier_move(
    page: Any,
    move_fn: Any,
    end_x: int,
    end_y: int,
    *,
    timeout: float = 4.0,
) -> tuple[bool, float]:
    """按三次贝塞尔曲线 + smoothstep 变速轨迹移动鼠标，消除等速直线机械轨迹。"""
    cur = getattr(page, "_agy_cursor_pos", None)
    if isinstance(cur, (tuple, list)) and len(cur) == 2:
        x0, y0 = float(cur[0]), float(cur[1])
    else:
        x0 = float(random.randint(240, 960))
        y0 = float(random.randint(180, 580))
    x3, y3 = float(end_x), float(end_y)
    dx, dy = x3 - x0, y3 - y0
    dist = math.hypot(dx, dy)
    # 沿法线方向施加适度自然弧度偏移，避免共线直线移动
    nx, ny = (-dy / dist, dx / dist) if dist > 1.0 else (0.0, 1.0)
    arc = random.uniform(-0.24, 0.24) * max(60.0, dist)
    if abs(arc) < 18.0:
        arc = math.copysign(random.uniform(18.0, 42.0), arc or 1.0)
    x1 = x0 + dx * random.uniform(0.22, 0.40) + nx * arc
    y1 = y0 + dy * random.uniform(0.22, 0.40) + ny * arc
    x2 = x0 + dx * random.uniform(0.60, 0.82) + nx * (arc * random.uniform(0.35, 0.85))
    y2 = y0 + dy * random.uniform(0.60, 0.82) + ny * (arc * random.uniform(0.35, 0.85))
    segs = random.randint(7, 13)
    slept = 0.0
    deadline = time.monotonic() + max(0.8, float(timeout))
    for i in range(1, segs + 1):
        u = i / segs
        # smoothstep 缓入缓出（起步慢、中段快、临近目标减速）
        t = u * u * (3.0 - 2.0 * u)
        mt = 1.0 - t
        px = (mt**3) * x0 + 3 * (mt**2) * t * x1 + 3 * mt * (t**2) * x2 + (t**3) * x3
        py = (mt**3) * y0 + 3 * (mt**2) * t * y1 + 3 * mt * (t**2) * y2 + (t**3) * y3
        if i < segs:
            px += random.uniform(-2.2, 2.2)
            py += random.uniform(-2.2, 2.2)
        ix = max(8, min(1272, int(round(px))))
        iy = max(8, min(712, int(round(py))))
        rem_t = max(0.25, deadline - time.monotonic())
        try:
            await asyncio.wait_for(move_fn(ix, iy, steps=1), timeout=rem_t)
        except TypeError:
            await asyncio.wait_for(move_fn(ix, iy), timeout=rem_t)
        except Exception:
            if i == 1:
                return False, slept
            break
        if i < segs:
            pause = random.uniform(0.014, 0.044)
            await asyncio.sleep(pause)
            slept += pause
    with contextlib.suppress(Exception):
        setattr(page, "_agy_cursor_pos", (end_x, end_y))
    return True, slept


def flow_subprocess_env(
    extra: dict[str, str] | None = None,
    *,
    profile: str = "",
    verify_egress: bool = False,
    require_registered: bool | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONUNBUFFERED", "1")
    if extra:
        env.update(extra)
    if str(profile or "").strip():
        env, _ = prepare_isolated_env(
            profile,
            base_env=env,
            verify_egress=verify_egress,
            require_registered=require_registered,
        )
    apply_flow_runtime_env(env)
    return env


def validate_chrome_profile(profile_dir: Path, settings: Any) -> None:
    from gflow_cli.browser_manager import channel_for_profile
    from gflow_cli.errors import ConfigurationError

    try:
        chrome = profile_dir.is_dir() and channel_for_profile(profile_dir) == "chrome"
    except (OSError, UnicodeError) as exc:
        raise ConfigurationError(f"无法读取 Chrome profile 标志：{profile_dir}") from exc
    if not chrome:
        raise ConfigurationError(f"需要系统 Chrome 和以 chrome 策略登记的 profile：{profile_dir}")
    if settings.concurrency != 1:
        raise ConfigurationError("Flow 工作区只允许 1 个浏览器页槽")
    if settings.storage_uri:
        raise ConfigurationError("Flow 工作区要求本地输出，不能配置 GFLOW_CLI_STORAGE_URI")




def _install_reference_picker_recheck(mention: Any) -> bool:
    """Re-read a transient picker miss once, before the SDK selects any image."""
    cls = getattr(mention, "MentionMixin", None)
    original = getattr(cls, "_mention_by_token", None)
    option_js = getattr(mention, "_OPTION_TOKENS_JS", None)
    selector = getattr(mention, "PICKER_OPTION", None)
    if not (callable(original) and option_js and selector):
        return False
    if getattr(original, "_agy_picker_recheck", False):
        return True

    # Only wrap this one SDK call. Never patch a shared Page or change the
    # uploader, the generation request, or the SDK's chip/order validation.
    class PickerPage:
        def __init__(self, page: Any, token: str, position: int) -> None:
            self._page = page
            self._token = token
            self._position = position
            self._checked = False
            self.missed = False

        def __getattr__(self, name: str) -> Any:
            return getattr(self._page, name)

        async def evaluate(self, expression: str, *args: Any, **kwargs: Any) -> Any:
            page = self._page
            options = await page.evaluate(expression, *args, **kwargs)
            if (self._checked or expression != option_js or args != (selector,)
                    or kwargs or not self._token or not isinstance(options, list)
                    or self._token in options):
                return options
            self._checked = True
            url = page.url
            await page.wait_for_timeout(2500)
            if page.url != url:
                raise RuntimeError("Flow reference picker changed page before recheck")
            updated = await page.evaluate(expression, *args)
            if page.url != url:
                raise RuntimeError("Flow reference picker changed page during recheck")
            self.missed = self._token not in updated
            mention.log.info(
                "agy.reference_picker_recheck", position=self._position,
                initial_count=len(options), final_count=len(updated),
                matched=self._token in updated,
            )
            # Return actual options, never a guessed title or synthesized match.
            return updated

    async def checked(self: Any, page: Any, query: str, token: str, media_id: str,
                      *, expect_chips: int) -> None:
        picker = PickerPage(page, token, expect_chips)
        try:
            await original(self, picker, query, token, media_id, expect_chips=expect_chips)
        except mention.ReferenceNotFoundError as exc:
            # The SDK emits identical text for a picker miss and an unexpected
            # chip after Enter. Only a confirmed pre-selection miss may recover.
            if picker.missed:
                exc._agy_picker_miss = True
            raise

    checked._agy_picker_recheck = True  # type: ignore[attr-defined]
    cls._mention_by_token = checked
    return True


def _install_multi_ref_window(mention: Any) -> bool:
    """Scale image recovery per request without changing other sessions or video."""
    cls = getattr(mention, "MentionMixin", None)
    original = getattr(cls, "reference_existing", None)
    if not callable(original) or not all(hasattr(mention, attr) for attr in (
        "_picker_query", "_heal_catalog", "refreshed_from_picker", "ReferenceNotFoundError",
    )):
        return False
    if getattr(original, "_agy_multi_window", False):
        return True

    async def bounded(self: Any, page: Any, project_id: str, request: Any, *,
                      name_resolver: Any = None) -> tuple[str, ...]:
        refs = request.refs
        if len(refs) < 2:
            return await original(self, page, project_id, request, name_resolver=name_resolver)
        for ref in refs:
            mention._picker_query(ref)
        stale = {ref.name: ref.display_name for ref in refs}
        budget = FLOW_EXISTING_REF_WAIT_S + FLOW_EXTRA_REF_WINDOW_S * (len(refs) - 1)
        started = time.monotonic()
        initial_url = page.url
        # Keep the SDK's lookup, settings, chip checks and caption healing.
        # A longer deadline alone would permit repeated reloads on an early miss.
        reloaded = False
        while True:
            try:
                tokens = await self.await_existing_references(page, refs)
                await self.apply_image_settings(page, request)
                ids = await self.attach_existing_references(page, refs, tokens)
            except mention.ReferenceNotFoundError as exc:
                if (reloaded or page.url != initial_url
                        or time.monotonic() - started >= budget
                        or not (getattr(exc, "_agy_picker_miss", False)
                                or "is not in this project's grid" in str(exc))):
                    raise
                found = await mention.refreshed_from_picker(self, page, refs)
                if found:
                    if tuple(r.name for r in found) != tuple(r.name for r in refs):
                        raise
                    refs = found
                elapsed = time.monotonic() - started
                if page.url != initial_url or elapsed >= budget:
                    raise
                mention.log.info("migrated.existing_reference_reload", count=len(refs),
                                 elapsed_s=round(elapsed, 2), window_s=budget)
                await page.wait_for_timeout(FLOW_EXISTING_REF_RELOAD_PAUSE_S * 1000)
                if page.url != initial_url:
                    raise
                reloaded = True
                await page.reload(wait_until="domcontentloaded", timeout=45_000)
                if page.url != initial_url:
                    raise
                if await self.ensure_editor(page, project_id) == "agent_only":
                    from gflow_cli.api.transports import agent_only_composer as agent
                    raise agent.refuse_unported("image-to-image")
                continue
            await mention._heal_catalog(name_resolver, refs, stale)
            return ids

    bounded._agy_multi_window = True  # type: ignore[attr-defined]
    cls.reference_existing = bounded
    return True




def strict_gflow_command() -> None:
    """Check the selected profile inside the SDK process that will run the CLI."""
    from gflow_cli import __version__, json_output
    from gflow_cli._cli_helpers import _make_provider_dir, _resolve_profile, run_with_handlers
    from gflow_cli.api.client import FlowApiClient
    from gflow_cli.api.submit_policy import BrowserVisibility
    from gflow_cli.cli import main
    from gflow_cli.config import get_settings, reset_settings
    from gflow_cli.errors import ConfigurationError

    apply_flow_runtime_env(os.environ)
    reset_settings()
    args = sys.argv[1:]
    command = args[:2]
    profile = next(
        (token.split("=", 1)[1] if token.startswith("--profile=") else args[i + 1]
         for i, token in reversed(list(enumerate(args)))
         if token.startswith("--profile=") or (token == "--profile" and i + 1 < len(args))),
        None,
    )

    async def prepare() -> None:
        if not supported_gflow_version(__version__):
            raise ConfigurationError(f"需要 gflow-cli 0.110.0+，当前为 {__version__}")
        settings = get_settings()
        resolved_profile = _resolve_profile(profile or settings.profile)
        try:
            enforce_worker_process_isolation(resolved_profile, verify_egress=True)
        except AccountIsolationError as exc:
            raise ConfigurationError(str(exc)) from exc
        reset_settings()
        settings = get_settings()
        profile_dir = _make_provider_dir(resolved_profile)
        validate_chrome_profile(profile_dir, settings)
        install_gflow_client_pacing()
        if command == ["auth", "status"]:
            # Upstream auth status may open a headless probe. Verify with a headed client.
            async with FlowApiClient(
                profile_dir=profile_dir, visibility=BrowserVisibility.HEADED,
                transport="ui_automation", settings=settings,
            ) as client:
                await client.get_credits()
            json_output.emit({"status": "ok", "authenticated": True})

    run_with_handlers(prepare, cli_command=" ".join(command), as_json=True)
    if command != ["auth", "status"]:
        main(args, prog_name="gflow")


def gflow_subprocess_args(gflow_bin: str, args: list[str], python_exe: str | Path | None, *, real: bool) -> list[str]:
    if not real or args == ["--version"] or args[:2] == ["auth", "list"]:
        return [gflow_bin, *args]
    if python_exe is None:
        raise FileNotFoundError("未找到 gflow-cli 0.110.0+ 虚拟环境")
    entry = (
        "import sys; sys.path.insert(0, sys.argv.pop(1)); "
        "from flow_traffic_guard import strict_gflow_command; strict_gflow_command()"
    )
    return [str(python_exe), "-B", "-c", entry, str(Path(__file__).resolve().parent), *args]


def run_doctor_checks(
    governor: TrafficGovernor, gflow_bin: str, profile: str, run_gflow: Any,
    *, online: bool, daemon_alive: bool = False,
) -> dict[str, Any]:
    auth = {"status": "skipped", "skip_reason": "offline"}
    credits = dict(auth)
    if (block := governor.network_block()) is not None:
        auth = {"status": "fail", "skip_reason": "breaker", "detail": block[1]}
        credits["skip_reason"] = "breaker"
    elif daemon_alive:
        auth["skip_reason"] = credits["skip_reason"] = "active_daemon"
    elif online and gflow_bin:
        profile_args = ["--profile", profile] if profile else []
        with SingleFlightLock(resolve_profile_lock_path(governor.ledger_path, profile=profile)):
            if (block := governor.network_block()) is not None:
                return {"auth_status": {"status": "fail", "skip_reason": "breaker", "detail": block[1]},
                        "credits_probe": {"status": "skipped", "skip_reason": "breaker"}}
            for key, args in (
                (auth, ["auth", "status", *profile_args]),
                (credits, ["credits", "user", "--json", *profile_args]),
            ):
                key.clear()
                try:
                    result = run_gflow(gflow_bin, args, timeout=45)
                except (TimeoutError, subprocess.TimeoutExpired):
                    key.update(status="fail", detail="Flow 只读体检超时")
                    break
                key.update(status="pass" if result.returncode == 0 else "fail", exit_code=result.returncode)
                if result.returncode:
                    key["detail"] = (result.stderr or result.stdout)[-400:]
                    if is_waf_failure(result.returncode, result.stdout, result.stderr):
                        governor.trip_breaker("Flow 只读体检收到 WAF 拒签", requires_manual_reset=True, is_waf=True)
                    break
                if key is credits:
                    key["data"] = business_json(result.stdout)
                    if not isinstance(key["data"].get("credits"), (float, int)):
                        key.update(status="fail", detail="积分响应缺少 credits")
        if auth["status"] == "fail":
            credits["skip_reason"] = "auth_failed"
    return {"auth_status": auth, "credits_probe": credits}


def track_session_chrome(client: Any, ledger_path: Path, launch_id: str, session_mode: str) -> Any:
    """Record a confirmed Chrome launch even if later client setup fails."""
    if not launch_id:
        return client
    launch_context = client._launch_persistent_context
    launched = False

    async def launch_once(kwargs):
        nonlocal launched
        if launched:
            raise RuntimeError("热会话需要重新启动 Chrome，已停止当前会话")
        context = await launch_context(kwargs)
        launched = True
        try:
            TrafficGovernor(ledger_path).record_chrome_launch(launch_id, session_mode)
        except OSError:
            with contextlib.suppress(Exception):
                await context.close()
            raise
        return context

    client._launch_persistent_context = launch_once
    return client


def business_json(stdout: str, *, failed: bool = False) -> dict[str, Any]:
    """Read the CLI business object from stdout, skipping structured and text logs."""
    decoder = json.JSONDecoder()
    cursor = 0
    result: dict[str, Any] = {}
    while cursor < len(stdout):
        start = stdout.find("{", cursor)
        if start < 0:
            break
        try:
            value, cursor = decoder.raw_decode(stdout, start)
        except ValueError:
            cursor = start + 1
            continue
        if isinstance(value, dict) and value.get("status") == ("fail" if failed else "ok"):
            result = value
    return result


def verified_upscale_path(
    stdout: str, directory: str | Path, media_id: str, scale: str,
    suffixes: tuple[str, ...], *, project_id: str = "",
) -> Path:
    payload = business_json(stdout)
    raw = payload.get("path")
    if (payload.get("media_id") != media_id or payload.get("scale") != scale
            or (project_id and payload.get("project_id") != project_id)
            or not isinstance(raw, str) or not raw or "://" in raw):
        raise ValueError("超分成功载荷缺少有效的媒体、倍率、项目或本地路径")
    return validate_upscale_local_file(raw, directory, suffixes)


def validate_upscale_local_file(raw: str, directory: str | Path, suffixes: tuple[str, ...]) -> Path:
    if not raw or "://" in raw:
        raise ValueError("超分产物缺少本地路径")
    root = Path(directory).resolve(strict=True)
    target = Path(raw).resolve(strict=True)
    if not target.is_relative_to(root) or not target.is_file() or target.suffix.lower() not in suffixes:
        raise ValueError("超分产物必须是本次临时目录内的有效本地文件")
    return target


def worker_error_fields(exc: BaseException, runtime: dict[str, Any]) -> dict[str, Any]:
    error = isinstance(exc, runtime["GFlowError"])
    incident = getattr(exc, "incident_ref", None)
    return {
        "error_type": type(exc).__name__,
        "exit_code_legacy": runtime["legacy_exit_code_for"](exc) if error else None,
        "route": getattr(exc, "route", None),
        "charged": getattr(exc, "charged", None),
        "retryable": False,
        "next_action": exc.resolved_next_action() if error else "none",
        "operation_id": getattr(exc, "operation_id", None),
        "incident_id": getattr(incident, "id", None),
    }


def request_sent_by_exception(
    exc: BaseException, pre_submit_types: tuple[type, ...], *,
    phase: str = "submit", remote_started: bool = False, attempted: bool = False,
) -> bool | None:
    name = type(exc).__name__
    detail = str(getattr(exc, "detail", "") or exc)
    if (remote_started or getattr(exc, "operation_id", None)
            or name in {"MediaDownloadError", "MediaAttributionError", "RpcResponseUnavailableError"}
            or name == "WafRejectionError" and phase != "preflight"):
        return True
    if name == "RelaunchFailed":
        if "refused the token before" in detail.lower():
            return True
        return None if attempted else False
    if phase == "preflight" or isinstance(exc, pre_submit_types):
        return False
    if name == "TransportTimeoutError" and (phase == "upscale" or attempted):
        return True
    if name in {"UpscaleUnavailableError", "UiSelectorDriftError"} and getattr(exc, "charged", None) == "no":
        return False
    return None


async def dispose_rejected_page(client: Any) -> bool:
    try:
        page = client.page
        if not page.is_closed():
            await asyncio.wait_for(page.close(), timeout=5.0)
        return True
    except Exception:
        # The owning context still closes when the worker exits.
        return False


def _emit_page_rotation_log(payload: dict[str, Any]) -> None:
    """Emit structured page-rotation telemetry to stderr without polluting IPC stdout."""
    with contextlib.suppress(OSError, ValueError):
        print(
            f"[Flow页签轮换] {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}",
            file=sys.stderr,
            flush=True,
        )













# 纯客户端请求节拍与冷却等待参数（仅 asyncio.sleep + time.monotonic()，不含任何鼠标/滚轮模拟或 DOM 探测）
FLOW_SESSION_STARTUP_WAIT_MIN_SEC = 10.0
FLOW_SESSION_STARTUP_WAIT_MAX_SEC = 16.0
FLOW_TAB_ROTATE_COOLDOWN_MIN_SEC = 12.0
FLOW_TAB_ROTATE_COOLDOWN_MAX_SEC = 22.0
FLOW_PROJECT_OPEN_WAIT_MIN_SEC = 8.5
FLOW_PROJECT_OPEN_WAIT_MAX_SEC = 15.0
FLOW_POST_UPLOAD_WAIT_MIN_SEC = 3.5
FLOW_POST_UPLOAD_WAIT_MAX_SEC = 7.5
FLOW_POST_PROMPT_WAIT_MIN_SEC = 2.5
FLOW_POST_PROMPT_WAIT_MAX_SEC = 5.5
FLOW_MIN_PAGE_STAY_BEFORE_SUBMIT_MIN_SEC = 14.0
FLOW_MIN_PAGE_STAY_BEFORE_SUBMIT_MAX_SEC = 22.0
FLOW_EXISTING_REF_WAIT_CAP_S = 18.0
FLOW_EXISTING_REF_RELOAD_PAUSE_CAP_S = 6.5

_PAGE_PACING_STATE: dict[int, dict[str, Any]] = {}
_AGY_UPLOAD_PACING_DONE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_agy_upload_pacing_done", default=False
)


def is_real_playwright_page(page: Any) -> bool:
    """判断页面对象是否为标准 Playwright Page（mock 测试 stub 自动跳过长等待）。"""
    return page is not None and str(type(page).__module__).startswith("playwright")


def _record_page_entered(page: Any, project_id: str = "") -> float:
    now = time.monotonic()
    if len(_PAGE_PACING_STATE) > 32:
        oldest = sorted(_PAGE_PACING_STATE.items(), key=lambda kv: float(kv[1].get("entered_at", 0.0)))[:16]
        for k, _ in oldest:
            _PAGE_PACING_STATE.pop(k, None)
    _PAGE_PACING_STATE[id(page)] = {"entered_at": now, "project_id": str(project_id or "")}
    return now


def _clear_page_pacing_state(page: Any) -> None:
    _PAGE_PACING_STATE.pop(id(page), None)


async def wait_client_cooldown(
    min_sec: float,
    max_sec: float,
    *,
    event: str = "session_cooldown",
    reason: str = "",
) -> float:
    """纯客户端冷却等待（仅 asyncio.sleep，不执行鼠标/滚轮模拟、不探测页面 DOM）。"""
    hi = max(0.0, float(max_sec))
    lo = max(0.0, min(float(min_sec), hi))
    wait_s = random.uniform(lo, hi) if hi > 0.0 else 0.0
    if wait_s > 0.0:
        await asyncio.sleep(wait_s)
    _emit_page_rotation_log({
        "event": event,
        "reason": reason,
        "wait_sec": round(wait_s, 2),
    })
    return wait_s


def install_gflow_client_pacing() -> dict[str, bool]:
    """零侵入客户端节拍、防高频刷新与 CDN 下载超时护栏（幂等可重入；纯 asyncio.sleep + time.monotonic()，零鼠标/滚轮模拟、零 DOM 探测）：
    1) upload_reuse_project_page: 同项目连续上传参考图后留在当前项目页，避免反复退回 about:blank 触发高频整页重载；
    2) reload_budget_cap: 收紧 reference_existing 轮询重载预算（18s / 6.5s），防 90s 内 6 次连续 page.reload()；
    3) project_open_cooldown: 项目页首次进入或重置后纯等待 8.5–15.0s（按 Python 侧状态防同页重复）；
    4) inter_upload_pacing: 生图 upload_reference 与视频 I2V/R2V _upload_via_toolbar 上传间隔纯等待 3.5–7.5s（ContextVar 防嵌套双等），保护 POST /assets 上传桶；
    5) post_prompt_and_min_stay_pacing: 灌词后纯等待 2.5–5.5s，并按 Python 单调时钟补足项目页最小停留 14.0–22.0s；
    6) image_download_timeout_guard: 生成后签名 CDN 图片下载超时提至 300s + 最多 1 次纯 CDN 超时重试（严格排除 WAF/4xx/5xx，0 提交额度）。
    """
    applied = {
        "upload_reuse_project_page": False,
        "reload_budget_cap": False,
        "project_open_cooldown": False,
        "inter_upload_pacing": False,
        "post_prompt_and_min_stay_pacing": False,
        "image_download_timeout_guard": False,
    }

    # 1) 同项目参考图上传免反复跳 about:blank 重载；真实回退空页时清理 Python 侧页面计时状态
    try:
        from gflow_cli.api.transports import _ui_session

        cls_sess = getattr(_ui_session, "UiSessionMixin", None)
        orig_park = getattr(cls_sess, "_park_composer_page", None) if cls_sess is not None else None
        if cls_sess is not None and callable(orig_park):
            if not getattr(orig_park, "_agy_client_pacing_patched", False):
                async def _patched_park_composer_page(self: Any, page: Any, *, event: str) -> None:
                    cur_url = str(getattr(page, "url", "") or "")
                    if (
                        event == "migrated.upload_page_park_failed"
                        and cur_url.startswith("https://flow.google.com/project/")
                    ):
                        return
                    _clear_page_pacing_state(page)
                    await orig_park(self, page, event=event)

                _patched_park_composer_page._agy_client_pacing_patched = True  # type: ignore[attr-defined]
                cls_sess._park_composer_page = _patched_park_composer_page
            applied["upload_reuse_project_page"] = True
    except ImportError:
        pass

    # 2) 收紧 reference_existing / existing_frames 重载频率预算，防 90s 内高频 page.reload()
    capped_any = False
    for mod_name in (
        "gflow_cli.api.transports._mc_common",
        "gflow_cli.api.transports._mc_mention",
        "gflow_cli.api.transports.migrated_existing_frames",
        "gflow_cli.api.transports.migrated_composer",
    ):
        try:
            mod = __import__(mod_name, fromlist=["EXISTING_REF_WAIT_S"])
        except ImportError:
            continue
        if hasattr(mod, "EXISTING_REF_WAIT_S"):
            setattr(mod, "EXISTING_REF_WAIT_S", float(FLOW_EXISTING_REF_WAIT_CAP_S))
            capped_any = True
        if hasattr(mod, "EXISTING_REF_RELOAD_PAUSE_S"):
            setattr(mod, "EXISTING_REF_RELOAD_PAUSE_S", float(FLOW_EXISTING_REF_RELOAD_PAUSE_CAP_S))
            capped_any = True
    applied["reload_budget_cap"] = capped_any

    # 3) 项目页首次进入 / 切项目 / 任务重置后的纯客户端冷却等待（8.5–15.0s）
    try:
        from gflow_cli.api.transports import _mc_editor_gate

        cls_gate = getattr(_mc_editor_gate, "EditorGateMixin", None)
        orig_ensure = getattr(cls_gate, "ensure_editor", None) if cls_gate is not None else None
        if cls_gate is not None and callable(orig_ensure):
            if not getattr(orig_ensure, "_agy_client_pacing_patched", False):
                async def _patched_ensure_editor(
                    self: Any,
                    page: Any,
                    project_id: str,
                    *,
                    timeout_s: float = 30.0,
                ) -> Any:
                    result = await orig_ensure(self, page, project_id, timeout_s=timeout_s)
                    if not is_real_playwright_page(page):
                        return result
                    pid_str = str(project_id or "")
                    prev = _PAGE_PACING_STATE.get(id(page))
                    if prev is not None and prev.get("project_id") == pid_str:
                        return result
                    _record_page_entered(page, pid_str)
                    await wait_client_cooldown(
                        FLOW_PROJECT_OPEN_WAIT_MIN_SEC,
                        FLOW_PROJECT_OPEN_WAIT_MAX_SEC,
                        event="project_open_cooldown",
                        reason=f"project:{pid_str[:8]}",
                    )
                    return result

                _patched_ensure_editor._agy_client_pacing_patched = True  # type: ignore[attr-defined]
                cls_gate.ensure_editor = _patched_ensure_editor
            applied["project_open_cooldown"] = True
    except ImportError:
        pass

    # 4) 生图与视频 I2V/R2V 连续上传间隔纯等待（3.5–7.5s，ContextVar 防嵌套双等），避免 0ms 连续 POST /assets
    async def _run_post_upload_wait(page: Any, *, reason: str) -> bool:
        if not is_real_playwright_page(page):
            return False
        await wait_client_cooldown(
            FLOW_POST_UPLOAD_WAIT_MIN_SEC,
            FLOW_POST_UPLOAD_WAIT_MAX_SEC,
            event="inter_upload_pacing",
            reason=reason,
        )
        return True

    try:
        from gflow_cli.api.transports import _ui_image

        cls_img = getattr(_ui_image, "ImageGenerationMixin", None)
        orig_upload = getattr(cls_img, "upload_reference", None) if cls_img is not None else None
        if cls_img is not None and callable(orig_upload):
            if not getattr(orig_upload, "_agy_client_pacing_patched", False):
                async def _patched_upload_reference(
                    self: Any,
                    *,
                    project_id: str,
                    path: Any,
                ) -> Any:
                    tok = _AGY_UPLOAD_PACING_DONE.set(False)
                    try:
                        res = await orig_upload(self, project_id=project_id, path=path)
                        if res is None:
                            return res
                        if not _AGY_UPLOAD_PACING_DONE.get():
                            await _run_post_upload_wait(
                                getattr(self, "_page", None),
                                reason=f"image:{str(project_id or '')[:8]}",
                            )
                        return res
                    finally:
                        _AGY_UPLOAD_PACING_DONE.reset(tok)

                _patched_upload_reference._agy_client_pacing_patched = True  # type: ignore[attr-defined]
                cls_img.upload_reference = _patched_upload_reference
            applied["inter_upload_pacing"] = True
    except ImportError:
        pass

    try:
        from gflow_cli.api.transports import _mc_upload_frame

        cls_frame = getattr(_mc_upload_frame, "UploadFrameMixin", None)
        orig_toolbar_upload = getattr(cls_frame, "_upload_via_toolbar", None) if cls_frame is not None else None
        if cls_frame is not None and callable(orig_toolbar_upload):
            if not getattr(orig_toolbar_upload, "_agy_client_pacing_patched", False):
                async def _patched_upload_via_toolbar(
                    self: Any,
                    page: Any,
                    project_id: str,
                    image_path: Any,
                ) -> Any:
                    res = await orig_toolbar_upload(self, page, project_id, image_path)
                    if res is not None:
                        did_wait = await _run_post_upload_wait(
                            page,
                            reason=f"video_frame:{str(project_id or '')[:8]}",
                        )
                        if did_wait:
                            _AGY_UPLOAD_PACING_DONE.set(True)
                    return res

                _patched_upload_via_toolbar._agy_client_pacing_patched = True  # type: ignore[attr-defined]
                cls_frame._upload_via_toolbar = _patched_upload_via_toolbar
            applied["inter_upload_pacing"] = True
    except ImportError:
        pass

    # 5) 灌词后纯等待（2.5–5.5s）+ Python 单调时钟项目页最小停留补足（14.0–22.0s，多图已耗时则零额外等）
    try:
        from gflow_cli.api.transports import _mc_submit_observe

        cls_sub = getattr(_mc_submit_observe, "SubmitObserveMixin", None)
        orig_send = getattr(cls_sub, "send_prompt", None) if cls_sub is not None else None
        if cls_sub is not None and callable(orig_send):
            if not getattr(orig_send, "_agy_client_pacing_patched", False):
                async def _patched_send_prompt(
                    self: Any,
                    page: Any,
                    prompt: str,
                    *,
                    append: bool = False,
                ) -> None:
                    await orig_send(self, page, prompt, append=append)
                    if not is_real_playwright_page(page):
                        return
                    await wait_client_cooldown(
                        FLOW_POST_PROMPT_WAIT_MIN_SEC,
                        FLOW_POST_PROMPT_WAIT_MAX_SEC,
                        event="post_prompt_pacing",
                        reason="before_submit",
                    )
                    hi = max(0.0, float(FLOW_MIN_PAGE_STAY_BEFORE_SUBMIT_MAX_SEC))
                    lo = max(0.0, min(float(FLOW_MIN_PAGE_STAY_BEFORE_SUBMIT_MIN_SEC), hi))
                    if hi <= 0.0:
                        return
                    state = _PAGE_PACING_STATE.get(id(page))
                    entered_at = float(state.get("entered_at", 0.0)) if state else 0.0
                    if entered_at <= 0.0:
                        entered_at = _record_page_entered(page, "")
                    elapsed = max(0.0, time.monotonic() - entered_at)
                    target_min = random.uniform(lo, hi)
                    deficit = max(0.0, target_min - elapsed)
                    if deficit > 0.05:
                        await asyncio.sleep(deficit)
                        _emit_page_rotation_log({
                            "event": "min_page_stay_pacing",
                            "elapsed_before_sec": round(elapsed, 2),
                            "target_min_sec": round(target_min, 2),
                            "wait_sec": round(deficit, 2),
                        })

                _patched_send_prompt._agy_client_pacing_patched = True  # type: ignore[attr-defined]
                cls_sub.send_prompt = _patched_send_prompt
            applied["post_prompt_and_min_stay_pacing"] = True
    except ImportError:
        pass

    # 6) 生成后签名 CDN 图片下载超时放大（120s -> 300s）+ 最多 1 次纯 CDN 超时重试（严格排除 WAF/4xx/5xx，0 提交额度）
    try:
        from gflow_cli.api import _flow_generation

        cls_gen = getattr(_flow_generation, "GenerationSurface", None)
        orig_dl_image = getattr(cls_gen, "download_image", None) if cls_gen is not None else None
        if cls_gen is not None and callable(orig_dl_image):
            try:
                _api_mod = __import__("playwright.async_api", fromlist=["APIRequestContext"])
                _req_ctx_cls = getattr(_api_mod, "APIRequestContext", None)
                if _req_ctx_cls is not None:
                    _patch_request_context_get_for_image_download(_req_ctx_cls)
            except ImportError:
                pass

            if not getattr(orig_dl_image, "_agy_client_pacing_patched", False):
                async def _patched_download_image(self: Any, image: Any, out_path: Any) -> Any:
                    page_obj = getattr(self, "_page", None)
                    req_obj = getattr(page_obj, "request", None) if page_obj is not None else None
                    if req_obj is not None:
                        _patch_request_context_get_for_image_download(type(req_obj))
                    timeout_ms = max(120_000, int(FLOW_IMAGE_DOWNLOAD_TIMEOUT_MS))
                    max_attempts = max(1, int(FLOW_IMAGE_DOWNLOAD_MAX_ATTEMPTS))
                    media_id = str(getattr(image, "media_name", "") or "")
                    tok = _AGY_IMAGE_DOWNLOAD_TIMEOUT_MS.set(timeout_ms)
                    try:
                        for attempt_idx in range(1, max_attempts + 1):
                            try:
                                return await orig_dl_image(self, image, out_path)
                            except Exception as exc:
                                if attempt_idx >= max_attempts or not _is_image_download_timeout_error(exc):
                                    raise
                                hi_w = max(0.0, float(FLOW_IMAGE_DOWNLOAD_RETRY_MAX_SEC))
                                lo_w = max(0.0, min(float(FLOW_IMAGE_DOWNLOAD_RETRY_MIN_SEC), hi_w))
                                wait_s = random.uniform(lo_w, hi_w) if hi_w > 0.0 else 0.0
                                with contextlib.suppress(OSError, ValueError):
                                    print(
                                        f"[Flow图片下载兜底] {json.dumps({'event': 'image_cdn_download_retry', 'attempt': attempt_idx, 'max_attempts': max_attempts, 'timeout_ms': timeout_ms, 'wait_sec': round(wait_s, 2), 'media_id': media_id[:16], 'error': f'{type(exc).__name__}: {str(exc)[:140]}'}, ensure_ascii=False, separators=(',', ':'))}",
                                        file=sys.stderr,
                                        flush=True,
                                    )
                                if wait_s > 0.0:
                                    await asyncio.sleep(wait_s)
                    finally:
                        _AGY_IMAGE_DOWNLOAD_TIMEOUT_MS.reset(tok)

                _patched_download_image._agy_client_pacing_patched = True  # type: ignore[attr-defined]
                cls_gen.download_image = _patched_download_image
            applied["image_download_timeout_guard"] = True
    except ImportError:
        pass

    return applied


async def rotate_warm_page(
    client: Any,
    reason: str,
    *,
    cooldown_min_sec: float = FLOW_TAB_ROTATE_COOLDOWN_MIN_SEC,
    cooldown_max_sec: float = FLOW_TAB_ROTATE_COOLDOWN_MAX_SEC,
    force_cooldown: bool = False,
) -> dict[str, Any]:
    """Rotate the single idle page under the SDK's browser and transport locks (standard tab recycle + pure sleep cooldown)."""
    failure = {"rotated": False, "reason": reason}
    context = getattr(client, "_context", None)
    queue = getattr(client, "_page_queue", None)
    old_page = getattr(client, "_page", None)
    transport = getattr(client, "transport", None)
    gate = getattr(client, "_relaunch_gate", None)
    lock = getattr(client, "_relaunch_lock", None)
    transport_lock = getattr(transport, "_generate_lock", None)
    if lock is not None and lock.locked() or transport_lock is not None and transport_lock.locked():
        _emit_page_rotation_log({
            "event": "warm_page_rotate",
            "rotated": False,
            "reason": reason,
            "detail": "locks_busy",
        })
        return failure
    async with lock or contextlib.nullcontext(), transport_lock or contextlib.nullcontext():
        if (context is None or queue is None or old_page is None or transport is None
                or getattr(client, "_unusable", False)
                or gate is not None and not gate.is_set()
                or getattr(getattr(client, "settings", None), "concurrency", 1) != 1
                or queue.qsize() != 1 or list(getattr(client, "_pages", ())) != [old_page]
                or getattr(transport, "_page", None) is not old_page):
            _emit_page_rotation_log({
                "event": "warm_page_rotate",
                "rotated": False,
                "reason": reason,
                "detail": "precondition_failed",
            })
            return failure
        if queue.get_nowait() is not old_page:
            client._unusable = True
            _emit_page_rotation_log({
                "event": "warm_page_rotate",
                "rotated": False,
                "reason": reason,
                "detail": "queue_mismatch",
            })
            return failure
        try:
            new_page = await context.new_page()
        except BaseException as exc:
            queue.put_nowait(old_page)
            _emit_page_rotation_log({
                "event": "warm_page_rotate",
                "rotated": False,
                "reason": reason,
                "detail": "new_page_error",
                "error": f"{type(exc).__name__}: {exc}",
            })
            raise
        try:
            await asyncio.wait_for(old_page.close(), timeout=5.0)
        except BaseException as exc:
            client._unusable = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(new_page.close(), timeout=5.0)
            _emit_page_rotation_log({
                "event": "warm_page_rotate",
                "rotated": False,
                "reason": reason,
                "detail": "close_old_page_error",
                "error": f"{type(exc).__name__}: {exc}",
            })
            raise
        _clear_page_pacing_state(old_page)
        is_real_page = is_real_playwright_page(new_page)
        cooldown_sec = 0.0
        if force_cooldown or is_real_page:
            try:
                cooldown_sec = await wait_client_cooldown(
                    cooldown_min_sec,
                    cooldown_max_sec,
                    event="tab_rotate_cooldown",
                    reason=reason,
                )
            except BaseException as exc:
                client._unusable = True
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(new_page.close(), timeout=5.0)
                _emit_page_rotation_log({
                    "event": "warm_page_rotate",
                    "rotated": False,
                    "reason": reason,
                    "detail": "cooldown_interrupted",
                    "error": f"{type(exc).__name__}: {exc}",
                })
                raise
        client._pages = [new_page]
        client._page = transport._page = new_page
        transport._deferred_park_pending = False
        queue.put_nowait(new_page)
        result = {
            "rotated": True,
            "reason": reason,
            "closed_old_pages": 1,
            "cooldown_sec": round(cooldown_sec, 2),
        }
        _emit_page_rotation_log({"event": "warm_page_rotate", **result})
        return result



def decode_gflow_failure(
    returncode: int, stdout: str, stderr: str, ipc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalise SDK CLI and worker failures without treating logs as an error payload."""
    payload = business_json(stdout, failed=True) if returncode else {}
    nested = payload.get("error")
    fields = dict(nested) if isinstance(nested, dict) else dict(payload)
    if ipc:
        fields.update(ipc)
    fields["error_type"] = str(fields.get("class") or fields.get("error_type") or fields.get("error_class") or "")
    legacy = fields.get("exit_code_legacy")
    fields["legacy_code"] = legacy if isinstance(legacy, int) else {40: 4, 41: 5, 42: 6, 43: 7, 44: 9}.get(returncode, returncode)
    fields["text"] = "\n".join(filter(None, (
        fields["error_type"], str(fields.get("detail") or fields.get("error_detail") or ""),
        str(fields.get("failure_reasons") or ""), str(fields.get("error_message") or ""),
        stderr or "", stdout or "",
    ))).lower()
    sent = fields.get("request_sent")
    if not isinstance(sent, bool):
        name = fields["error_type"]
        if (name in {"RpcResponseUnavailableError", "MediaDownloadError", "MediaAttributionError", "WafRejectionError"}
                or fields.get("operation_id") or fields.get("failure_reasons")):
            sent = True
        elif fields["legacy_code"] == 22 or name in {"BadParameter", "UsageError", "ProfileDirectoryNotFound"}:
            sent = False
        elif name == "UiSelectorDriftError":
            sent = False if fields.get("charged") == "no" else None
        elif fields["legacy_code"] in LOCAL_PRE_SUBMIT_EXIT_CODES:
            sent = False
        else:
            sent = None
    fields["request_sent"] = sent
    return fields


def _matches(text: str, patterns: tuple[str, ...]) -> bool:
    return any(re.search(pattern, text) for pattern in patterns)


def is_waf_failure(
    returncode: int, stdout: str = "", stderr: str = "", ipc: dict[str, Any] | None = None,
) -> bool:
    if not returncode:
        return False
    failure = decode_gflow_failure(returncode, stdout, stderr, ipc)
    code, name, text = failure["legacy_code"], failure["error_type"], failure["text"]
    if code == 22 or name in {"UpscaleUnavailableError", "ServerCancelUnavailableError"}:
        return False
    if code == 10 or name == "WafRejectionError":
        return True
    if code in (4, 5) or name in {"RateLimitError", "ContentPolicyError"}:
        return False
    if _matches(text, _WAF_PATTERNS[:3]):
        return True
    return not name and code not in (2, 3, 8, 11, 13, 17, 18, 23, 27) and _matches(text, _WAF_PATTERNS)


def needs_reconciliation(failure: dict[str, Any]) -> bool:
    if failure.get("request_sent") is False:
        return False
    return (
        failure.get("next_action") == "reconcile"
        or failure.get("legacy_code") in (6, 7, 9, 15, 26, 124)
        or failure.get("error_type") in {"RpcResponseUnavailableError", "MediaDownloadError", "MediaAttributionError"}
    )


def classify_gflow_failure(
    returncode: int, stdout: str, stderr: str, ipc: dict[str, Any] | None = None,
) -> tuple[str, str]:
    category, message, _ = classify_gflow_image_failure(returncode, stdout, stderr, ipc)
    return {
        "WAF_403": "AUTH_OR_CAPTCHA",
        "AUTH_LOCK": "AUTH_OR_CAPTCHA",
        "RATE_LIMIT": "RATE_LIMIT_OR_QUOTA",
        "MODEL_QUOTA_EXCEEDED": "RATE_LIMIT_OR_QUOTA",
    }.get(category, category), message


def classify_gflow_image_failure(
    returncode: int, stdout: str, stderr: str, ipc: dict[str, Any] | None = None,
) -> tuple[str, str, int]:
    failure = decode_gflow_failure(returncode, stdout, stderr, ipc)
    code, name, text = failure["legacy_code"], failure["error_type"], failure["text"]
    if code == 22 or name == "UpscaleUnavailableError":
        return "HARD_BLOCK", f"目标放大倍率不可用（exit={returncode}）", EXIT_HARD_BLOCK
    if is_waf_failure(returncode, stdout, stderr, ipc):
        return "WAF_403", f"命中 WAF / public_error_unusual_activity（exit={returncode}）", EXIT_AUTH_OR_CAPTCHA
    if code in (3, 8, 12, 14, 38) or name in {"AuthExpiredError", "AuthMissingError"}:
        return "AUTH_LOCK", f"登录或账号校验失败（exit={returncode}）", EXIT_AUTH_OR_CAPTCHA
    if code in (37, 45):
        return "CREDIT_GUARD_ABORT", f"触发积分/余额保护（exit={returncode}）", EXIT_CREDIT_GUARD
    if code == 5 or name == "ContentPolicyError" or _matches(text, _CONTENT_POLICY_PATTERNS):
        return "CONTENT_POLICY", f"安全过滤拦截（exit={returncode}）", EXIT_CONTENT_POLICY
    if code in (11, 17, 18, 23, 24, 27, 28, 29, 32, 36, 39):
        return "HARD_BLOCK", f"配置、模型、UI 或上传能力校验失败（exit={returncode}）", EXIT_HARD_BLOCK
    model_quota = _matches(text, _MODEL_QUOTA_PATTERNS)
    if code == 4 or name == "RateLimitError" or model_quota or _matches(text, _RATE_LIMIT_PATTERNS):
        if model_quota:
            return "MODEL_QUOTA_EXCEEDED", f"模型 quota reached（exit={returncode}）", EXIT_MODEL_QUOTA
        return "RATE_LIMIT", f"限流 quota reached（exit={returncode}）", EXIT_TRAFFIC_CAP
    if code == 15 or name in {"BrowserSessionClosedError", "RelaunchFailed"}:
        return "SESSION_CLOSED", f"浏览器会话已结束（exit={returncode}）", returncode
    if code in (9, 124) or name == "TransportTimeoutError" or "timed out after" in text:
        return "TRANSPORT_TIMEOUT", f"传输超时，提交结果待核对（exit={returncode}）", returncode or 9
    if code in (6, 7, 26) or name in {"WireFormatError", "RpcResponseUnavailableError", "MediaDownloadError"}:
        return "RECONCILE", f"Flow 响应或已生成产物待核对（exit={returncode}）", EXIT_UNCERTAIN_IN_FLIGHT
    if code != 2 and _matches(text, _HARD_MANUAL_PATTERNS):
        return "AUTH_LOCK", f"登录或人机验证失败（exit={returncode}）", EXIT_AUTH_OR_CAPTCHA
    return "OTHER_ERROR", f"gflow 非零退出（exit={returncode}）", returncode or 1


@dataclass
class TrafficPolicy:
    min_gap_sec: float = 35.0
    max_per_hour: int = DEFAULT_VIDEO_MAX_PER_HOUR  # 单 Profile 视频每小时上限（默认 12 条/小时；<= 0 表示显式不限制）
    waf_recovery_max_per_hour: int = DEFAULT_VIDEO_RECOVERY_MAX_PER_HOUR
    max_per_day: int = DEFAULT_VIDEO_MAX_PER_DAY  # 默认 0 关闭（Google Flow 无单日视频次数上限，仅短时风控记忆；传 >0 启用可选防过度保底）
    waf_recovery_max_per_day: int = DEFAULT_VIDEO_RECOVERY_MAX_PER_DAY  # 默认 0 关闭（仅显式同时设 >0 时在恢复期收紧）
    max_session_credits: float = 120.0
    max_daily_credits: float = 0.0  # 默认 0 不限制（Google Flow 无单日积分上限，仅显式传 >0 时启用可选保护）
    min_remaining_credits: float = 100.0
    breaker_cooldown_sec: float = 2100.0  # 生成侧 429 首撞默认冷静期 35 分钟
    rate_limit_repeat_cooldown_sec: float = 5400.0  # 生成侧 429 6h 内连撞冷静期 90 分钟
    upload_rate_cooldown_sec: float = 3600.0  # POST /assets 上传侧 429 冷静期 60 分钟
    waf_first_cooldown_sec: float = 2700.0  # Tier 1 首撞 403 冷静期下限 45 分钟（向后兼容旧字段）
    waf_first_cooldown_min_sec: float = 2700.0  # Tier 1 首撞/毕业后偶发 403 随机冷静期下限 45 分钟
    waf_first_cooldown_max_sec: float = 3600.0  # Tier 1 首撞/毕业后偶发 403 随机冷静期上限 60 分钟
    waf_repeat_cooldown_sec: float = 10800.0  # Tier 2 探针失败或恢复未毕业期间再撞 403 停火 3 小时
    waf_tier3_cooldown_sec: float = 86400.0  # Tier 3 3h 冷却后探针仍 403 或 24h 内未毕业连撞第 3 次停火 24 小时
    waf_recovery_video_min_sec: float = 5400.0  # 视频恢复毕业时长底线 90 分钟（从首条成功探针起算）
    waf_recovery_video_min_ok: int = 8  # 视频恢复毕业连续成功底线 8 条（AND 双达标）
    waf_recovery_image_min_sec: float = 3600.0  # 图片恢复毕业时长底线 60 分钟（从首条成功探针起算）
    waf_recovery_image_min_ok: int = 15  # 图片恢复毕业连续成功底线 15 次（AND 双达标）
    waf_recovery_idle_expire_sec: float = 172800.0  # 48h 账本事件留存上限，防极旧历史账本无毕业时间戳时永驻恢复期
    # 图像域（Ultra 5x 0 积分基准，独立于视频小时/积分帽）
    image_min_gap_sec: float = 35.0
    image_waf_recovery_gap_sec: float = 60.0
    image_rate_cooldown_sec: float = 2100.0  # 35 分钟短时限流冷静期
    image_max_per_hour: int = DEFAULT_IMAGE_MAX_PER_HOUR
    image_waf_recovery_max_per_hour: int = DEFAULT_IMAGE_RECOVERY_MAX_PER_HOUR
    image_nano3_daily_cap: int = 560
    image_pro_daily_cap: int = 480
    image_nano2_shared_daily_cap: int = 960
    image_upscale_2k_daily_cap: int = 460
    image_upscale_4k_daily_cap: int = 100
    block_peak_hours: bool = False
    apply_peak_slowdown: bool = False
    # 跨视频+生图+放大合并 WAF 滑动窗口（对照 #241 实测 ~14 次生成提交 / 10min 触发 403）
    waf_window_sec: float = 600.0
    max_recaptcha_per_window: int = 8
    # 图像域 Start-to-Start 节拍与防日内热度墙主动大休（向后兼容旧字段）
    image_s2s_gap_sec: float = 60.0
    image_s2s_peak_gap_sec: float = 60.0
    image_s2s_recovery_gap_sec: float = 80.0
    image_finish_floor_sec: float = 15.0
    image_finish_floor_recovery_sec: float = 20.0
    image_i2i_extra_gap_min_sec: float = 15.0
    image_i2i_extra_gap_max_sec: float = 25.0
    image_pack_switch_rest_min_sec: float = 240.0  # 跨包/跨目录或跨进程切波默认波间冷却下限（日常 4–6m）
    image_pack_switch_rest_max_sec: float = 360.0
    image_pack_switch_recovery_rest_min_sec: float = 480.0  # 60m WAF 恢复期跨包/跨波冷却下限（8–10m，防未毕业无缝切新包/新项目撞 403）
    image_pack_switch_recovery_rest_max_sec: float = 600.0
    image_new_project_heat_window_sec: float = 5400.0  # 新建 Flow Project 前滚动热度评估窗（90m）
    image_new_project_heat_submits_90m: int = 12  # 近 90m 提交 >= 12 次触发建新项前热度大休（低热 0 等待）
    image_new_project_heat_submits_1h: int = 10  # 近 1h 提交 >= 10 次触发建新项前热度大休
    image_new_project_heat_uploads_1h: int = 15  # 近 1h 上传 >= 15 次触发建新项前热度大休
    image_new_project_heat_rest_min_sec: float = 720.0  # 建新项目前高热排空大休下限（12m，保留热会话不强杀 Chrome）
    image_new_project_heat_rest_max_sec: float = 1080.0  # 建新项目前高热排空大休上限（18m）
    image_daily_heat_rest_every: int = 0
    image_continuous_run_max_sec: float = 7200.0  # 生图连续运行大休周期（2h 无 >=20m 自然大休触发停守护大休 20–30m；0 关闭）
    image_daily_heat_rest_min_sec: float = 1200.0
    image_daily_heat_rest_max_sec: float = 1800.0
    max_recaptcha_hard_ceiling: int = 10
    peak_max_recaptcha_per_window: int = 6
    image_waf_recovery_window_sec: float = 3600.0  # 冷静期解锁后的 WAF 恢复期降档窗口 60 分钟
    character_setup_cooldown_sec: float = 900.0
    waf_recovery_character_cooldown_sec: float = 1800.0
    video_waf_recovery_gap_sec: float = 90.0
    video_s2s_gap_sec: float = 210.0  # 视频提交到提交（S2S）底线 210s（3m30s），防 3–4s 短镜把相邻提交压至 3m 内；0 关闭
    video_s2s_recovery_gap_sec: float = 240.0  # 60m WAF 恢复期视频 S2S 底线 240s（4m）
    video_finish_floor_sec: float = 75.0  # 视频完成到下一次提交（F2S）喘息底线 75s，防长渲染耗尽 S2S 后仅隔 35s 零喘息再打；0 关闭
    video_finish_floor_recovery_sec: float = 90.0  # WAF 恢复期视频 F2S 喘息底线 90s
    video_heat_rest_window_sec: float = 10800.0  # 视频连续热跑大休滚动评估窗（3h）
    video_heat_rest_submits_3h: int = 12  # 近 3h 连续视频提交 >= 12 条（无 >=35m 断档大休）触发停守护大休；0 关闭
    video_continuous_run_max_sec: float = 7200.0  # 视频单进程连续运行大休周期（2h 无 >=35m 自然大休触发停守护大休 35–45m；0 关闭）
    video_new_project_heat_window_sec: float = 5400.0  # 新建视频 Project 前滚动热度评估窗（90m）
    video_new_project_heat_submits_90m: int = 8  # 新建视频 Project 前近 90m 视频提交 >= 8 条触发高热大休（低热 0 额外等待）；0 关闭
    video_heat_rest_min_sec: float = 2100.0  # 视频热度感知大休下限（35m，大休期间须停热守护避免 25m 空闲超时）
    video_heat_rest_max_sec: float = 2700.0  # 视频热度感知大休上限（45m）
    waf_recovery_probe_gap_sec: float = 180.0
    waf_recovery_probe_count: int = 2
    video_peak_gap_sec: float = 35.0
    r2v_extra_gap_sec: float = 20.0
    video_upload_extra_gap_base_sec: float = 15.0  # 视频真含本地上传时的基础缓冲（0上传站内UUID复用不叠加）
    video_upload_extra_gap_per_file_sec: float = 8.0  # 第 2 张起每多 1 张本地上传叠加缓冲
    video_upload_extra_gap_cap_sec: float = 45.0  # 视频本地上传缓冲封顶秒数
    upscale_after_video_cooldown_sec: float = 600.0
    max_content_policy_hits_per_image: int = 2
    content_policy_image_window_sec: float = 86400.0
    cross_modal_cooldown_sec: float = 900.0
    waf_recovery_cross_modal_cooldown_sec: float = 1800.0
    max_chrome_launches_15m: int = 2
    waf_recovery_max_chrome_launches_15m: int = 1
    max_chrome_launches_day: int = 8
    chrome_launch_overnight_rest_sec: float = 1800.0  # 30m 连续静默大休（仅限非养号、非熔断、非恢复期且 24h 内 0 次 403 时清零日冷启计数）
    chrome_launch_nurture_rest_sec: float = 0.0  # 养号期默认禁用日内大休清零（0 = 严守滚动 24h max_chrome_launches_day 硬帽）
    chrome_launch_long_tail_recovery_rest_sec: float = 27000.0  # 跨日长尾养号恢复期（24h 0次403且过探针/基础窗）仍维持 7.5h 隔夜大休
    max_chrome_launches_24h_hard: int = 20  # 24h 滚动冷启硬顶兜底（不受大休清零影响，防异常循环狂启；0 关闭）
    nurture_max_chrome_launches_24h_hard: int = 2  # 养号期账号 24h 滚动冷启硬顶自动收紧至 <= max_chrome_launches_day（默认 2 次）
    waf_recovery_max_chrome_launches_day: int = 4  # Legacy policy field
    waf_recovery_max_chrome_launches_window: int = 2
    waf_recovery_probe_gap_max_sec: float = 300.0


_NURTURE_CAP_FIELDS: frozenset[str] = frozenset({
    "max_per_hour",
    "waf_recovery_max_per_hour",
    "image_max_per_hour",
    "image_waf_recovery_max_per_hour",
    "max_recaptcha_per_window",
    "peak_max_recaptcha_per_window",
    "max_chrome_launches_15m",
    "waf_recovery_max_chrome_launches_15m",
    "max_chrome_launches_day",
    "max_chrome_launches_24h_hard",
    "waf_recovery_max_chrome_launches_day",
    "waf_recovery_max_chrome_launches_window",
    "image_daily_heat_rest_every",
    "image_continuous_run_max_sec",
    "image_new_project_heat_submits_90m",
    "image_new_project_heat_submits_1h",
    "image_new_project_heat_uploads_1h",
    "video_heat_rest_submits_3h",
    "video_continuous_run_max_sec",
    "video_new_project_heat_submits_90m",
})

_NURTURE_FLOOR_FIELDS: frozenset[str] = frozenset({
    "min_gap_sec",
    "image_min_gap_sec",
    "image_waf_recovery_gap_sec",
    "image_s2s_gap_sec",
    "image_s2s_peak_gap_sec",
    "image_s2s_recovery_gap_sec",
    "image_finish_floor_sec",
    "image_finish_floor_recovery_sec",
    "image_i2i_extra_gap_min_sec",
    "image_i2i_extra_gap_max_sec",
    "image_pack_switch_rest_min_sec",
    "image_pack_switch_rest_max_sec",
    "image_pack_switch_recovery_rest_min_sec",
    "image_pack_switch_recovery_rest_max_sec",
    "image_new_project_heat_rest_min_sec",
    "image_new_project_heat_rest_max_sec",
    "video_waf_recovery_gap_sec",
    "video_s2s_gap_sec",
    "video_s2s_recovery_gap_sec",
    "video_finish_floor_sec",
    "video_finish_floor_recovery_sec",
    "video_heat_rest_min_sec",
    "video_heat_rest_max_sec",
    "waf_recovery_probe_gap_sec",
    "waf_recovery_probe_gap_max_sec",
    "waf_recovery_probe_count",
    "waf_recovery_image_min_sec",
    "waf_recovery_image_min_ok",
    "waf_recovery_video_min_sec",
    "waf_recovery_video_min_ok",
    "image_waf_recovery_window_sec",
    "cross_modal_cooldown_sec",
    "waf_recovery_cross_modal_cooldown_sec",
    "chrome_launch_overnight_rest_sec",
})


def apply_account_nurture_policy(
    policy: TrafficPolicy,
    profile: str | None,
    *,
    current_ts: float | None = None,
    config_path: str | Path | None = None,
) -> tuple[TrafficPolicy, dict[str, Any]]:
    """按账号注册表中的 nurture 块自动施加有时限的低分养号保护（过期后自动恢复默认策略，只收紧不放宽）。"""
    inactive: dict[str, Any] = {
        "nurture_active": False,
        "nurture_until_iso": "",
        "nurture_remaining_sec": 0.0,
        "nurture_reason": "",
        "nurture_applied_fields": [],
    }
    target_profile = str(profile or "").strip()
    if not target_profile:
        return policy, inactive
    try:
        binding = resolve_account_binding(
            target_profile, config_path=config_path, require_registered=False
        )
    except Exception:
        return policy, inactive
    if binding is None or not isinstance(binding.nurture, dict) or not binding.nurture:
        return policy, inactive
    nurture = binding.nurture
    if not bool(nurture.get("enabled", True)):
        return policy, inactive

    ts = now_ts() if current_ts is None else float(current_ts)
    until_iso = str(nurture.get("until_iso") or "").strip()
    until_ts = 0.0
    if until_iso:
        try:
            dt = datetime.fromisoformat(until_iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            until_ts = dt.timestamp()
        except ValueError:
            until_ts = 0.0
        if until_ts > 0.0 and ts >= until_ts:
            return policy, inactive

    overrides = nurture.get("policy_overrides")
    if not isinstance(overrides, dict):
        overrides = {}

    updates: dict[str, Any] = {}
    for key, raw_val in overrides.items():
        if raw_val is None or not hasattr(policy, key):
            continue
        cur = getattr(policy, key)
        if key in _NURTURE_CAP_FIELDS:
            try:
                val_i = int(raw_val)
            except (TypeError, ValueError):
                continue
            if val_i <= 0:
                continue
            cur_i = int(cur)
            updates[key] = min(cur_i, val_i) if cur_i > 0 else val_i
        elif key in _NURTURE_FLOOR_FIELDS:
            try:
                if isinstance(cur, int) and not isinstance(cur, bool):
                    val_n: int | float = int(raw_val)
                else:
                    val_n = float(raw_val)
            except (TypeError, ValueError):
                continue
            updates[key] = max(cur, val_n)

    nurture_rest = float(getattr(policy, "chrome_launch_nurture_rest_sec", 0.0))
    if "chrome_launch_overnight_rest_sec" not in overrides:
        if nurture_rest <= 0.0:
            if float(policy.chrome_launch_overnight_rest_sec) > 0.0:
                updates["chrome_launch_overnight_rest_sec"] = 0.0
        else:
            cur_rest = float(updates.get("chrome_launch_overnight_rest_sec", policy.chrome_launch_overnight_rest_sec))
            if cur_rest < nurture_rest:
                updates["chrome_launch_overnight_rest_sec"] = nurture_rest
    eff_day_cap = int(updates.get("max_chrome_launches_day", policy.max_chrome_launches_day))
    nurture_hard = int(getattr(policy, "nurture_max_chrome_launches_24h_hard", 2))
    hard_targets = [x for x in (nurture_hard, eff_day_cap) if x > 0]
    if hard_targets and "max_chrome_launches_24h_hard" not in overrides:
        target_hard = min(hard_targets)
        cur_hard = int(updates.get("max_chrome_launches_24h_hard", policy.max_chrome_launches_24h_hard))
        tightened_hard = min(cur_hard, target_hard) if cur_hard > 0 else target_hard
        if tightened_hard != cur_hard:
            updates["max_chrome_launches_24h_hard"] = tightened_hard

    eff_policy = replace(policy, **updates) if updates else policy
    rem_sec = round(max(0.0, until_ts - ts), 1) if until_ts > 0.0 else 0.0
    meta = {
        "nurture_active": True,
        "nurture_until_iso": until_iso,
        "nurture_remaining_sec": rem_sec,
        "nurture_reason": str(nurture.get("reason") or "").strip(),
        "nurture_applied_fields": sorted(updates.keys()),
    }
    return eff_policy, meta


def _is_waf_event(ev: dict[str, Any]) -> bool:
    if isinstance(ev.get("is_waf"), bool):
        return ev["is_waf"]
    code = int(ev.get("exit_code") or 0)
    if code == 22:
        return False
    if str(ev.get("outcome") or "").upper() == "WAF_403":
        return True
    return is_waf_failure(code or 1, stderr=f"{ev.get('reason', '')} {ev.get('error', '')}")


def _is_chrome_launch_event(ev: dict[str, Any]) -> bool:
    """判定该账本事件是否发生过 Chrome 冷启（向后兼容未标注的老格式事件）。"""
    explicit = ev.get("chrome_launch")
    if explicit is True:
        return True
    if explicit is False:
        return False
    if str(ev.get("session_mode") or "").strip() in {"warm_reused", "daemon_reused"}:
        return False
    action = str(ev.get("action") or "").strip().lower()
    if _event_recaptcha_tokens(ev) == 0 and action != "character":
        return False
    return True


def _event_upload_tokens(event: dict[str, Any]) -> int:
    """读取单条事件真实消耗或待对账的 UPLOAD_IMAGE 令牌数（允许上传已发而生成未发独立入账）。"""
    raw = max(0, int(event.get("upload_tokens", 0) or 0))
    if raw <= 0:
        return 0
    if event.get("uploads_sent") is True or event.get("upload_uncertain") is True:
        return raw
    if _is_local_unsubmitted_event(event):
        return 0
    return raw


def _summarize_telemetry(
    all_events: list[dict[str, Any]],
    policy: TrafficPolicy,
    ts: float,
) -> dict[str, int]:
    """汇总 10m/1h 上传辅助令牌（与滑动窗采用同一严格开区间起点 > cutoff）。"""
    win_sec = max(60.0, float(policy.waf_window_sec))
    win_cutoff = ts - win_sec
    hour_cutoff = ts - 3600.0
    waf_upload = sum(
        _event_upload_tokens(e)
        for e in all_events
        if float(e.get("ts") or 0.0) > win_cutoff
        and e.get("action") in RECAPTCHA_ACTIONS
    )
    hour_upload = sum(
        _event_upload_tokens(e)
        for e in all_events
        if float(e.get("ts") or 0.0) > hour_cutoff
    )
    return {
        "waf_window_upload_tokens": waf_upload,
        "hour_upload_tokens": hour_upload,
    }


def _calc_waf_slot_wait_sec(
    win_entries: list[tuple[float, int]],
    used: int,
    cap: int,
    win_sec: float,
    ts: float,
    req_tokens: int = 1,
) -> float:
    """计算在滑动窗内释放足够令牌以容纳 req_tokens 所需的等待秒数。"""
    need = max(1, int(req_tokens))
    if not win_entries:
        return 0.0
    if used < cap and (need <= 1 or used + need <= cap):
        return 0.0
    target_free = used if need > cap else max(1, (used + need) - cap)
    freed = 0
    for ev_ts, ev_tokens in sorted(win_entries, key=lambda item: item[0]):
        freed += ev_tokens
        if freed >= target_free:
            return max(0.0, (ev_ts + win_sec) - ts)
    latest_ts = max(ev_ts for ev_ts, _ in win_entries)
    return max(0.0, (latest_ts + win_sec) - ts)


def _summarize_chrome_launches(
    events: list[dict[str, Any]], policy: TrafficPolicy, ts: float, recovery: bool,
    last_waf_ts: float = 0.0, recovery_end_ts: float = 0.0,
    recovery_window_sec: float = 0.0, waf_hits_24h: int = 0, breaker_open: bool = False,
    in_waf_probe_phase: bool = False, recovery_remaining_sec: float = 0.0,
) -> dict[str, Any]:
    launches: dict[str | int, float] = {}
    activity_ts: list[float] = []
    for i, event in enumerate(events):
        if event.get("action") not in ALL_FLOW_ACTIONS and event.get("action") != "chrome_launch":
            continue
        when = float(event.get("ts") or 0)
        if ts - 86400.0 < when <= ts:
            activity_ts.append(when)
        if _is_chrome_launch_event(event):
            launch_id = event.get("chrome_launch_id") or i
            launches[launch_id] = min(when, launches.get(launch_id, when))

    if ts - 86400.0 < last_waf_ts <= ts:
        activity_ts.append(last_waf_ts)

    rest_sec = max(0.0, float(getattr(policy, "chrome_launch_overnight_rest_sec", 1800.0)))
    long_tail_rest_sec = max(rest_sec, float(getattr(policy, "chrome_launch_long_tail_recovery_rest_sec", 27000.0)))
    day_lower = ts - 86400.0
    overnight_reset_applied = False
    allow_rest_reset = False
    eff_rest_sec = rest_sec
    if not breaker_open and int(waf_hits_24h) <= 0:
        if not recovery:
            allow_rest_reset = rest_sec > 0.0
            eff_rest_sec = rest_sec
        elif not in_waf_probe_phase and recovery_remaining_sec <= 0.0 and recovery_end_ts <= ts:
            allow_rest_reset = long_tail_rest_sec > 0.0
            eff_rest_sec = long_tail_rest_sec
    if allow_rest_reset and eff_rest_sec > 0.0 and activity_ts:
        points = sorted(activity_ts) + [ts]
        for idx in range(len(points) - 1, 0, -1):
            if points[idx] - points[idx - 1] >= eff_rest_sec:
                day_lower = max(day_lower, points[idx - 1])
                overnight_reset_applied = True
                break

    result: dict[str, Any] = {}
    for label, window in (("15m", 900.0), ("day", 86400.0)):
        cap = getattr(policy, f"max_chrome_launches_{label}")
        effective_cap = min(cap, policy.waf_recovery_max_chrome_launches_15m) if recovery and label == "15m" and cap > 0 else cap
        lower = day_lower if label == "day" else (ts - window)
        recent = sorted(t for t in launches.values() if lower < t <= ts)
        result[f"chrome_launches_{label}"] = len(recent)
        result[f"max_chrome_launches_{label}"] = cap
        result[f"effective_max_chrome_launches_{label}"] = effective_cap
        wait = recent[-effective_cap] + window - ts if 0 < effective_cap <= len(recent) else 0.0
        if label == "15m" and recovery_end_ts > ts and 0 < effective_cap < cap:
            normal_wait = recent[-cap] + window - ts if len(recent) >= cap else 0.0
            wait = max(normal_wait, min(wait, recovery_end_ts - ts))
        result[f"next_chrome_launch_{label}_wait_sec"] = wait
    hard_cap = 0 if getattr(policy, "max_chrome_launches_day", 8) <= 0 else max(0, int(getattr(policy, "max_chrome_launches_24h_hard", 20)))
    hard_recent = sorted(t for t in launches.values() if ts - 86400.0 < t <= ts)
    hard_wait = max(0.0, hard_recent[-hard_cap] + 86400.0 - ts) if 0 < hard_cap <= len(hard_recent) else 0.0
    result["chrome_launches_24h_hard"] = len(hard_recent)
    result["max_chrome_launches_24h_hard"] = hard_cap
    result["next_chrome_launch_24h_hard_wait_sec"] = hard_wait
    result["chrome_launch_overnight_rest_sec"] = eff_rest_sec
    result["chrome_launch_overnight_reset_applied"] = overnight_reset_applied
    result["chrome_launch_day_window_start_ts"] = round(day_lower, 3)
    window_cap = int(policy.waf_recovery_max_chrome_launches_window)
    rec_win = float(recovery_window_sec) if recovery_window_sec > 0.0 else max(900.0, float(policy.waf_recovery_image_min_sec))
    rec_lower = max(last_waf_ts, ts - rec_win)
    rec_recent = sorted(t for t in launches.values() if rec_lower < t <= ts) if recovery and last_waf_ts > 0 else []
    count = len(rec_recent)
    if recovery and 0 < window_cap <= count:
        wait = max(0.0, rec_recent[-window_cap] + rec_win - ts)
    else:
        wait = 0.0
    result.update(chrome_launches_recovery=count, max_chrome_launches_recovery=window_cap,
                  next_chrome_launch_recovery_wait_sec=wait)
    result["next_chrome_launch_wait_sec"] = max(
        result["next_chrome_launch_15m_wait_sec"],
        result["next_chrome_launch_day_wait_sec"],
        hard_wait,
        wait,
    )
    return result


def _summarize_modalities(events: list[dict[str, Any]], policy: TrafficPolicy, ts: float, recovery: bool, target: str) -> dict[str, Any]:
    modal_events = [
        (float(e.get("submit_start_ts") or e.get("ts") or 0), _event_modality(e.get("action")))
        for e in events if _event_modality(e.get("action"))
    ]
    modal_events = [(t, m) for t, m in modal_events if 0 < t <= ts]
    last_modality = max(reversed(modal_events), default=(0.0, ""), key=lambda event: event[0])[1]
    last_image_ts = max((t for t, m in modal_events if m == "image"), default=0.0)
    last_video_ts = max((t for t, m in modal_events if m == "video"), default=0.0)
    base = policy.cross_modal_cooldown_sec
    cooldown = max(base, policy.waf_recovery_cross_modal_cooldown_sec) if recovery and base > 0 else max(0.0, base)
    opposite_ts = last_video_ts if target == "image" else last_image_ts
    day = [m for t, m in modal_events if ts - 86400.0 < t <= ts and m != "character"]
    return {
        "all_modal_day_count": len(day),
        "all_modal_hour_count": sum(1 for t, m in modal_events if ts - 3600.0 < t <= ts and m != "character"),
        "image_day_count": day.count("image"),
        "video_day_count": day.count("video"),
        "last_modality": last_modality,
        "last_image_ts": last_image_ts,
        "last_video_ts": last_video_ts,
        "cross_modal_cooldown_sec": base,
        "effective_cross_modal_cooldown_sec": cooldown,
        "cross_modal_cooldown_remaining_sec": max(0.0, opposite_ts + cooldown - ts) if opposite_ts and cooldown else 0.0,
    }


def _resolve_waf_recovery_modality(
    requested_modality: str,
    post_waf_ok_events: list[dict[str, Any]],
    all_events: list[dict[str, Any]],
    last_waf_ts: float,
) -> str:
    norm = str(requested_modality or "").strip().lower()
    if norm in ("video", "image"):
        return norm
    vid_cnt = sum(1 for ev in post_waf_ok_events if ev.get("action") in VIDEO_ACTIONS)
    img_cnt = sum(1 for ev in post_waf_ok_events if ev.get("action") in IMAGE_ACTIONS)
    if vid_cnt > 0 and img_cnt == 0:
        return "video"
    if img_cnt > 0 and vid_cnt == 0:
        return "image"
    if vid_cnt > 0 and img_cnt > 0:
        last_act = str(post_waf_ok_events[-1].get("action") or "")
        return "image" if last_act in IMAGE_ACTIONS else "video"
    for ev in reversed(all_events):
        if _is_waf_event(ev) and abs(float(ev.get("ts") or 0.0) - last_waf_ts) <= 10.0:
            return "image" if ev.get("action") in IMAGE_ACTIONS else "video"
    return "video"


def _compute_waf_and_char_state(
    data: dict[str, Any],
    all_events: list[dict[str, Any]],
    submitted_events: list[dict[str, Any]],
    policy: TrafficPolicy,
    ts: float,
    modality: str = "auto",
) -> dict[str, Any]:
    event_waf_ts_list = [
        float(ev.get("ts") or 0.0)
        for ev in all_events
        if _is_waf_event(ev) and 0.0 < float(ev.get("ts") or 0.0) <= ts
    ]
    stored_waf_raw = float(data.get("last_waf_ts", 0.0) or 0.0)
    stored_waf_ts = stored_waf_raw if 0.0 < stored_waf_raw <= ts else 0.0
    stored_waf_ts_list = [
        float(t)
        for t in (data.get("waf_timestamps") or [])
        if 0.0 < float(t or 0.0) <= ts
    ]

    all_waf_candidates = ([stored_waf_ts] if stored_waf_ts > 0.0 else []) + stored_waf_ts_list + event_waf_ts_list
    last_waf_ts = max(all_waf_candidates, default=0.0)

    event_hits_24h = [t for t in event_waf_ts_list if 0.0 <= (ts - t) <= 86400.0]
    breaker_hits_24h = [t for t in stored_waf_ts_list if 0.0 <= (ts - t) <= 86400.0]
    if stored_waf_ts > 0.0 and 0.0 <= (ts - stored_waf_ts) <= 86400.0:
        if not any(abs(bt - stored_waf_ts) <= 10.0 for bt in breaker_hits_24h):
            breaker_hits_24h.append(stored_waf_ts)

    # 1-to-1 配对去重：同一次失败若既写 event 又调 trip_breaker（<=10s）只计 1 次；
    # 若连续两次直接调 trip_breaker(is_waf=True) 且无对应 event，则各自独立计次。
    used_event_indices: set[int] = set()
    extra_breaker_hits = 0
    for bt in breaker_hits_24h:
        matched_idx = -1
        for idx, et in enumerate(event_hits_24h):
            if idx not in used_event_indices and abs(bt - et) <= 10.0:
                matched_idx = idx
                break
        if matched_idx >= 0:
            used_event_indices.add(matched_idx)
        else:
            extra_breaker_hits += 1
    waf_hits_24h = len(event_hits_24h) + extra_breaker_hits

    post_waf_ok_events = sorted(
        (
            ev
            for ev in submitted_events
            if last_waf_ts > 0.0
            and float(ev.get("ts") or 0.0) > last_waf_ts
            and float(ev.get("ts") or 0.0) <= ts
            and str(ev.get("outcome") or "").upper() == "OK"
            and str(ev.get("action") or "").lower() != "character"
            and ev.get("action") in RECAPTCHA_ACTIONS
        ),
        key=lambda ev: float(ev.get("ts") or 0.0),
    )
    eff_modality = _resolve_waf_recovery_modality(modality, post_waf_ok_events, all_events, last_waf_ts)
    if eff_modality == "image":
        req_dur_sec = max(0.0, float(getattr(policy, "waf_recovery_image_min_sec", 3600.0)))
        # 兼容调用方显式覆写旧字段 image_waf_recovery_window_sec
        legacy_win = float(getattr(policy, "image_waf_recovery_window_sec", 3600.0))
        if legacy_win != 3600.0 and req_dur_sec == 3600.0:
            req_dur_sec = max(0.0, legacy_win)
        req_ok_count = max(0, int(getattr(policy, "waf_recovery_image_min_ok", 15)))
    else:
        req_dur_sec = max(0.0, float(getattr(policy, "waf_recovery_video_min_sec", 5400.0)))
        req_ok_count = max(0, int(getattr(policy, "waf_recovery_video_min_ok", 8)))

    stored_cooldown_until = float(data.get("last_waf_cooldown_until_ts", 0.0) or 0.0)
    stored_graduated_ts = float(data.get("waf_graduated_ts", 0.0) or 0.0)
    idle_expire_sec = max(0.0, float(getattr(policy, "waf_recovery_idle_expire_sec", 172800.0)))
    br = data.get("breaker") or {}
    br_open_now = bool(br.get("requires_manual_reset")) or (
        bool(br.get("active")) and float(br.get("until_ts") or 0.0) > ts
    ) or (float(br.get("silence_until_ts") or 0.0) > ts)

    first_ok_ts = float(post_waf_ok_events[0].get("ts") or 0.0) if post_waf_ok_events else 0.0
    post_waf_ok_count = len(post_waf_ok_events)
    active_elapsed_sec = max(0.0, ts - first_ok_ts) if first_ok_ts > 0.0 else 0.0

    # 双达标恢复毕业门禁（AND）：从首条成功探针起算，同时满足稳跑时长与连续成功条数（且期间 0 次 403）才退出恢复期；
    # 若距上次 403/冷静期结束已静置超 48h（事件留存上限）且熔断已闭，则兼容旧账本视为已过期。
    persisted_graduated = bool(last_waf_ts > 0.0 and stored_graduated_ts > last_waf_ts and stored_graduated_ts <= ts)
    dynamic_graduated = bool(
        last_waf_ts > 0.0
        and (
            (req_dur_sec <= 0.0 and req_ok_count <= 0)
            or (first_ok_ts > 0.0 and active_elapsed_sec >= req_dur_sec and post_waf_ok_count >= req_ok_count)
        )
    )
    anchor_for_idle = (
        stored_cooldown_until
        if (last_waf_ts > 0.0 and stored_cooldown_until > last_waf_ts and abs(stored_waf_ts - last_waf_ts) <= 10.0)
        else last_waf_ts
    )
    idle_aged_out = bool(
        last_waf_ts > 0.0
        and not br_open_now
        and post_waf_ok_count == 0
        and idle_expire_sec > 0.0
        and (ts - anchor_for_idle) >= idle_expire_sec
    )
    waf_graduated = bool(last_waf_ts <= 0.0 or persisted_graduated or dynamic_graduated or idle_aged_out)
    recent_waf_recovery = bool(last_waf_ts > 0.0 and ts >= last_waf_ts and not waf_graduated)

    if recent_waf_recovery:
        if first_ok_ts > 0.0:
            recovery_end_ts = first_ok_ts + req_dur_sec
            recovery_remaining_sec = max(0.0, recovery_end_ts - ts)
        else:
            # 尚未打第 1 条探针：预计完成时刻至少为 max(ts, anchor_for_idle) + req_dur_sec，绝不因晚开机静默跳过
            recovery_end_ts = max(ts, anchor_for_idle) + req_dur_sec
            recovery_remaining_sec = req_dur_sec
    else:
        recovery_end_ts = 0.0
        recovery_remaining_sec = 0.0
        post_waf_ok_count = 0

    in_waf_probe_phase = bool(recent_waf_recovery and post_waf_ok_count < int(policy.waf_recovery_probe_count))
    stored_tier = int(data.get("waf_escalation_tier") or 0)
    if recent_waf_recovery:
        eff_tier = max(1, min(3, stored_tier)) if stored_tier > 0 else max(1, min(2, waf_hits_24h or 1))
    else:
        eff_tier = 0
    ok_remaining = max(0, req_ok_count - post_waf_ok_count) if recent_waf_recovery else 0

    last_char_ts = max(
        (
            float(ev.get("ts") or 0.0)
            for ev in all_events
            if str(ev.get("action") or "").lower() == "character"
            and 0.0 < float(ev.get("ts") or 0.0) <= ts
        ),
        default=0.0,
    )
    base_char_cd = float(policy.character_setup_cooldown_sec)
    if base_char_cd <= 0.0:
        effective_char_cooldown_sec = 0.0
        char_cooldown_remaining_sec = 0.0
    else:
        effective_char_cooldown_sec = (
            max(base_char_cd, float(policy.waf_recovery_character_cooldown_sec))
            if recent_waf_recovery
            else base_char_cd
        )
        if last_char_ts > 0.0:
            char_cooldown_remaining_sec = max(0.0, effective_char_cooldown_sec - max(0.0, ts - last_char_ts))
        else:
            char_cooldown_remaining_sec = 0.0

    probe_min = probe_max = 0.0
    if in_waf_probe_phase and post_waf_ok_count > 0:
        probe_min = float(policy.waf_recovery_probe_gap_sec)
        probe_max = max(probe_min, float(policy.waf_recovery_probe_gap_max_sec))
    return {
        "last_waf_ts": round(last_waf_ts, 3),
        "waf_recovery_end_ts": round(recovery_end_ts, 3),
        "waf_probe_gap_min_sec": probe_min,
        "waf_probe_gap_max_sec": probe_max,
        "chrome_launch_summary": _summarize_chrome_launches(data.get("events", []), policy, ts, recent_waf_recovery,
                                                           last_waf_ts, recovery_end_ts, req_dur_sec,
                                                           waf_hits_24h=waf_hits_24h, breaker_open=br_open_now,
                                                           in_waf_probe_phase=in_waf_probe_phase,
                                                           recovery_remaining_sec=recovery_remaining_sec),
        "waf_hits_24h": waf_hits_24h,
        "waf_escalation_tier": eff_tier,
        "waf_graduated": waf_graduated,
        "waf_graduated_ts": round(stored_graduated_ts, 3) if persisted_graduated else (round(ts, 3) if dynamic_graduated else 0.0),
        "waf_recovery_started_ts": round(first_ok_ts, 3) if recent_waf_recovery and first_ok_ts > 0.0 else 0.0,
        "waf_recovery_modality": eff_modality,
        "waf_recovery_required_sec": round(req_dur_sec, 1),
        "waf_recovery_required_ok": req_ok_count,
        "waf_recovery_elapsed_sec": round(active_elapsed_sec, 1) if recent_waf_recovery else 0.0,
        "waf_recovery_ok_remaining": ok_remaining,
        "recent_waf_recovery": recent_waf_recovery,
        "waf_recovery_until_ts": round(recovery_end_ts, 1) if recent_waf_recovery else 0.0,
        "waf_recovery_until_iso": iso_now(recovery_end_ts) if recent_waf_recovery else "",
        "waf_recovery_remaining_sec": round(recovery_remaining_sec, 1) if recent_waf_recovery else 0.0,
        "post_waf_ok_count": post_waf_ok_count,
        "in_waf_probe_phase": in_waf_probe_phase,
        "last_char_ts": last_char_ts,
        "effective_char_cooldown_sec": round(effective_char_cooldown_sec, 1),
        "char_cooldown_remaining_sec": round(char_cooldown_remaining_sec, 1),
    }


class TrafficGovernor:
    """持久化滚动流量控制器与熔断器（视频 + 生图双域分治，跨集、跨会话生效）。"""

    def __init__(self, ledger_path: Path = DEFAULT_LEDGER_PATH, *, profile: str | None = None) -> None:
        self.ledger_path = Path(ledger_path)
        self.profile = str(profile or "").strip()

    def load(self) -> dict[str, Any]:
        raw = load_json_safe(self.ledger_path, default=None)
        if not isinstance(raw, dict):
            return {
                "version": 2,
                "breaker": {
                    "active": False,
                    "requires_manual_reset": False,
                    "until_ts": 0.0,
                    "until_iso": "",
                    "reason": "",
                    "tripped_at": "",
                },
                "upload_breaker": {
                    "active": False,
                    "until_ts": 0.0,
                    "until_iso": "",
                    "reason": "",
                    "tripped_at": "",
                },
                "rate_limit_timestamps": [],
                "upload_rate_limit_timestamps": [],
                "model_breakers": {},
                "last_waf_ts": 0.0,
                "last_waf_cooldown_until_ts": 0.0,
                "waf_escalation_tier": 0,
                "waf_graduated_ts": 0.0,
                "last_heat_rest_ts": 0.0,
                "events": [],
            }
        raw.setdefault("breaker", {})
        raw.setdefault(
            "upload_breaker",
            {
                "active": False,
                "until_ts": 0.0,
                "until_iso": "",
                "reason": "",
                "tripped_at": "",
            },
        )
        raw.setdefault("rate_limit_timestamps", [])
        raw.setdefault("upload_rate_limit_timestamps", [])
        raw.setdefault("model_breakers", {})
        raw.setdefault("last_waf_ts", 0.0)
        raw.setdefault("last_waf_cooldown_until_ts", 0.0)
        raw.setdefault("waf_escalation_tier", 0)
        raw.setdefault("waf_graduated_ts", 0.0)
        raw.setdefault("last_heat_rest_ts", 0.0)
        raw.setdefault("events", [])
        return raw

    def save(self, data: dict[str, Any]) -> None:
        # 仅保留近 48 小时事件，避免账本无限增长
        ts = now_ts()
        cutoff = ts - 48 * 3600
        events = [e for e in data.get("events", []) if float(e.get("ts") or 0.0) >= cutoff]
        data["events"] = events
        for rl_key in ("rate_limit_timestamps", "upload_rate_limit_timestamps"):
            data[rl_key] = [
                float(t)
                for t in (data.get(rl_key) or [])
                if float(t or 0.0) >= cutoff
            ]
        # 清理已过期的单模型熔断记录
        mbs = data.get("model_breakers") or {}
        data["model_breakers"] = {
            k: v for k, v in mbs.items()
            if isinstance(v, dict) and float(v.get("until_ts") or 0.0) > ts
        }
        data["version"] = 2
        data["updated_at"] = iso_now(ts)
        atomic_write_json(self.ledger_path, data)

    def _collect_recaptcha_window_entries(
        self,
        all_events: list[dict[str, Any]],
        win_sec: float,
        ts: float,
    ) -> list[tuple[float, int, int]]:
        cutoff = ts - win_sec
        entries: list[tuple[float, int, int]] = []
        for e in all_events:
            if e.get("action") not in RECAPTCHA_ACTIONS:
                continue
            ev_ts = float(e.get("ts") or 0.0)
            if ev_ts <= cutoff:
                continue
            sub_tok = _event_submit_tokens(e)
            up_tok = _event_upload_tokens(e)
            if sub_tok + up_tok > 0:
                entries.append((ev_ts, sub_tok, up_tok))
        return entries

    def _summarize_recaptcha_window(
        self,
        all_events: list[dict[str, Any]],
        policy: TrafficPolicy,
        ts: float,
        *,
        effective_cap: int | None = None,
    ) -> dict[str, Any]:
        win_sec = max(60.0, float(policy.waf_window_sec))
        configured_cap = min(
            max(1, int(policy.max_recaptcha_per_window)),
            max(1, int(policy.max_recaptcha_hard_ceiling)),
        )
        cap = max(1, int(effective_cap)) if effective_cap is not None else configured_cap
        entries = self._collect_recaptcha_window_entries(all_events, win_sec, ts)
        submit_used = sum(sub_tok for _, sub_tok, _ in entries)
        upload_used = sum(up_tok for _, _, up_tok in entries)
        # 10m 生成令牌窗仅按真实生成/放大提交 submit_tokens 计量；
        # POST /assets 图片上传不扣生成侧令牌，upload_used 仅保留作上传通道独立观测。
        used = submit_used
        submit_pairs = [(ev_ts, sub_tok) for ev_ts, sub_tok, _ in entries if sub_tok > 0]
        next_wait = _calc_waf_slot_wait_sec(
            submit_pairs,
            used=used,
            cap=cap,
            win_sec=win_sec,
            ts=ts,
            req_tokens=1,
        )
        return {
            "waf_window_sec": round(win_sec, 1),
            "waf_window_tokens": used,
            "waf_window_submit_tokens": submit_used,
            "waf_window_upload_tokens": upload_used,
            "max_recaptcha_per_window": configured_cap,
            "effective_max_recaptcha_per_window": cap,
            "next_waf_slot_wait_sec": max(0.001, round(next_wait, 3)) if next_wait > 0.0 else 0.0,
        }

    def _next_waf_wait_for_request(
        self,
        policy: TrafficPolicy,
        ts: float,
        eff_waf_cap: int,
        req_tokens: int,
    ) -> float:
        win_sec = max(60.0, float(policy.waf_window_sec))
        data = self.load()
        all_events = [e for e in data.get("events", []) if e.get("action") in ALL_FLOW_ACTIONS]
        entries = self._collect_recaptcha_window_entries(all_events, win_sec, ts)
        pairs = [(ev_ts, sub_tok) for ev_ts, sub_tok, _ in entries if sub_tok > 0]
        used = sum(tok for _, tok in pairs)
        raw_wait = _calc_waf_slot_wait_sec(pairs, used, eff_waf_cap, win_sec, ts, req_tokens=max(1, int(req_tokens)))
        return max(0.001, round(raw_wait, 3)) if raw_wait > 0.0 else 0.0

    def summarize(
        self,
        policy: TrafficPolicy,
        current_ts: float | None = None,
        *,
        creating_new_project: bool = False,
    ) -> dict[str, Any]:
        ts = now_ts() if current_ts is None else current_ts
        policy, nurture_meta = apply_account_nurture_policy(policy, self.profile, current_ts=ts)
        data = self.load()
        br = data.get("breaker") or {}
        manual = bool(br.get("requires_manual_reset"))
        until_ts = float(br.get("until_ts") or 0.0)
        breaker_open = manual or (bool(br.get("active")) and until_ts > ts) or self._silence_until(data) > ts
        rem_breaker_sec = max(0.0, until_ts - ts) if (not manual and breaker_open) else 0.0

        ub = data.get("upload_breaker") or {}
        ub_until_ts = float(ub.get("until_ts") or 0.0)
        upload_breaker_open = bool(ub.get("active")) and ub_until_ts > ts
        upload_breaker_rem = max(0.0, ub_until_ts - ts) if upload_breaker_open else 0.0

        all_events = [e for e in data.get("events", []) if e.get("action") in ALL_FLOW_ACTIONS]
        submitted_events = [e for e in all_events if not _is_local_unsubmitted_event(e)]
        peak = is_peak_hours(ts)
        peak_slowdown_active = bool(peak and policy.apply_peak_slowdown)
        waf_state = _compute_waf_and_char_state(data, all_events, submitted_events, policy, ts, modality="video")
        recent_waf_recovery = bool(waf_state["recent_waf_recovery"])
        post_waf_ok_count = int(waf_state["post_waf_ok_count"])
        in_waf_probe_phase = bool(waf_state["in_waf_probe_phase"])

        eff_waf_cap = min(
            max(1, int(policy.max_recaptcha_per_window)),
            max(1, int(policy.max_recaptcha_hard_ceiling)),
        )
        if peak_slowdown_active or recent_waf_recovery:
            eff_waf_cap = min(eff_waf_cap, max(1, int(policy.peak_max_recaptcha_per_window)))
        waf_win = self._summarize_recaptcha_window(all_events, policy, ts, effective_cap=eff_waf_cap)

        eff_min_gap = float(policy.min_gap_sec)
        if peak_slowdown_active:
            eff_min_gap = max(eff_min_gap, float(policy.video_peak_gap_sec))
        if recent_waf_recovery:
            eff_min_gap = max(eff_min_gap, float(policy.video_waf_recovery_gap_sec))
        if in_waf_probe_phase and post_waf_ok_count > 0:
            eff_min_gap = max(eff_min_gap, float(policy.waf_recovery_probe_gap_sec))

        eff_max_per_hour = int(policy.max_per_hour)
        if recent_waf_recovery and int(policy.max_per_hour) > 0 and int(policy.waf_recovery_max_per_hour) > 0:
            eff_max_per_hour = min(int(policy.max_per_hour), int(policy.waf_recovery_max_per_hour))
        eff_max_per_day = int(policy.max_per_day)
        if recent_waf_recovery and int(policy.max_per_day) > 0 and int(policy.waf_recovery_max_per_day) > 0:
            eff_max_per_day = min(int(policy.max_per_day), int(policy.waf_recovery_max_per_day))

        gen_events = [e for e in submitted_events if e.get("action") in VIDEO_ACTIONS]
        hour_events = [e for e in gen_events if float(e.get("ts") or 0.0) >= ts - 3600.0]
        day_events = [e for e in gen_events if float(e.get("ts") or 0.0) >= ts - 86400.0]
        day_credits = round(sum(float(e.get("credits") or 0.0) for e in day_events), 2)
        # 视频与图像共享最近一次提交时间戳，杜绝跨模式零间隔撞 WAF
        last_ts = max((float(e.get("ts") or 0.0) for e in submitted_events), default=0.0)
        gap_wait = max(0.0, (last_ts + eff_min_gap) - ts) if last_ts > 0 else 0.0

        last_video_gen_ts = max(
            (
                float(ev.get("ts") or 0.0)
                for ev in all_events
                if str(ev.get("action") or "").strip().lower() in ("t2v", "i2v", "r2v")
                and _event_recaptcha_tokens(ev) > 0
                and 0.0 < float(ev.get("ts") or 0.0) <= ts
            ),
            default=0.0,
        )
        last_video_submit_ts = max(
            (
                float(ev["submit_start_ts"]) if ev.get("submit_start_ts") is not None else float(ev.get("ts") or 0.0)
                for ev in all_events
                if str(ev.get("action") or "").strip().lower() in ("t2v", "i2v", "r2v")
                and _event_recaptcha_tokens(ev) > 0
                and 0.0 < float(ev.get("ts") or 0.0) <= ts
            ),
            default=0.0,
        )
        base_video_s2s = max(0.0, float(getattr(policy, "video_s2s_gap_sec", 210.0)))
        if base_video_s2s > 0.0:
            eff_video_s2s = (
                max(base_video_s2s, float(getattr(policy, "video_s2s_recovery_gap_sec", 240.0)))
                if recent_waf_recovery
                else base_video_s2s
            )
            video_s2s_wait = max(0.0, (last_video_submit_ts + eff_video_s2s) - ts) if last_video_submit_ts > 0.0 else 0.0
        else:
            eff_video_s2s = 0.0
            video_s2s_wait = 0.0
        base_video_finish = max(0.0, float(getattr(policy, "video_finish_floor_sec", 75.0)))
        if base_video_finish > 0.0:
            eff_video_finish = (
                max(base_video_finish, float(getattr(policy, "video_finish_floor_recovery_sec", 90.0)))
                if recent_waf_recovery
                else base_video_finish
            )
            video_finish_wait = max(0.0, (last_video_gen_ts + eff_video_finish) - ts) if last_video_gen_ts > 0.0 else 0.0
        else:
            eff_video_finish = 0.0
            video_finish_wait = 0.0
        upscale_cd_cfg = float(getattr(policy, "upscale_after_video_cooldown_sec", 600.0))
        if last_video_gen_ts > 0.0 and upscale_cd_cfg > 0.0:
            upscale_post_video_cd_rem = max(0.0, (last_video_gen_ts + upscale_cd_cfg) - ts)
        else:
            upscale_post_video_cd_rem = 0.0

        video_recaptcha_events = [
            (idx, ev)
            for idx, ev in enumerate(all_events)
            if ev.get("action") in VIDEO_ACTIONS
            and _event_recaptcha_tokens(ev) > 0
            and 0.0 < float(ev.get("ts") or 0.0) <= ts
        ]
        if video_recaptcha_events:
            _, latest_video_ev = max(
                video_recaptcha_events,
                key=lambda pair: (float(pair[1].get("ts") or 0.0), pair[0]),
            )
            last_action = str(latest_video_ev.get("action") or "").strip().lower()
        else:
            last_action = ""

        next_hour_slot_sec = 0.0
        if eff_max_per_hour > 0 and len(hour_events) >= eff_max_per_hour and hour_events:
            oldest = min(float(e.get("ts") or ts) for e in hour_events)
            next_hour_slot_sec = max(0.0, (oldest + 3600.0) - ts)

        telemetry = _summarize_telemetry(all_events, policy, ts)

        # 视频热度感知大休（对称对齐生图域“低热 0 等待 / 高热先大休”原则，防止单 Chrome 连续硬拉 3h+ / 20 镜撞 403）
        last_heat_rest_ts = float(data.get("last_heat_rest_ts") or 0.0)
        v_heat_min = max(0.0, float(getattr(policy, "video_heat_rest_min_sec", 2100.0) or 0.0))
        v_heat_max = max(v_heat_min, float(getattr(policy, "video_heat_rest_max_sec", 2700.0) or v_heat_min))
        v_win_3h = max(60.0, float(getattr(policy, "video_heat_rest_window_sec", 10800.0) or 10800.0))
        v_win_90m = max(60.0, float(getattr(policy, "video_new_project_heat_window_sec", 5400.0) or 5400.0))
        v_gen_times = sorted(
            float(e.get("ts") or 0.0)
            for e in submitted_events
            if e.get("action") in VIDEO_ACTIONS
            and e.get("action") != "upscale"
            and _event_recaptcha_tokens(e) > 0
            and 0.0 < float(e.get("ts") or 0.0) <= ts
        )
        # 识别自然静默大休边界：任意相邻两镜间隔 >= v_heat_min，或距最后一镜已静置 >= v_heat_min 均视为已大休清零
        natural_rest_floor = last_heat_rest_ts
        if v_heat_min > 0.0 and v_gen_times:
            if (ts - v_gen_times[-1]) >= v_heat_min:
                natural_rest_floor = max(natural_rest_floor, ts)
            else:
                for prev_t, cur_t in zip(v_gen_times, v_gen_times[1:]):
                    if (cur_t - prev_t) >= v_heat_min:
                        natural_rest_floor = max(natural_rest_floor, prev_t)
        v_3h_floor = max(ts - v_win_3h, natural_rest_floor)
        v_90m_floor = max(ts - v_win_90m, natural_rest_floor)
        video_heat_submits_3h = sum(1 for t in v_gen_times if t > v_3h_floor)
        video_heat_submits_90m = sum(1 for t in v_gen_times if t > v_90m_floor)
        active_v_times = [t for t in v_gen_times if t > natural_rest_floor]
        video_continuous_run_sec = 0.0
        if active_v_times:
            run_start_ts = active_v_times[0]
            launch_ts_list = [
                float(e.get("ts") or 0.0)
                for e in all_events
                if str(e.get("action") or "") == "chrome_launch"
                and natural_rest_floor < float(e.get("ts") or 0.0) <= run_start_ts
                and (run_start_ts - float(e.get("ts") or 0.0)) <= 1800.0
            ]
            if launch_ts_list:
                run_start_ts = min(run_start_ts, max(launch_ts_list))
            video_continuous_run_sec = max(0.0, ts - run_start_ts)
        v_lim_3h = max(0, int(getattr(policy, "video_heat_rest_submits_3h", 12) or 0))
        v_cont_max = max(0.0, float(getattr(policy, "video_continuous_run_max_sec", 7200.0) or 0.0))
        v_lim_90m = max(0, int(getattr(policy, "video_new_project_heat_submits_90m", 8) or 0))
        v_heat_reasons: list[str] = []
        if v_cont_max > 0.0 and video_continuous_run_sec >= v_cont_max:
            v_heat_reasons.append(f"连续运行={video_continuous_run_sec / 60.0:.0f}m/{v_cont_max / 60.0:.0f}m")
        if v_lim_3h > 0 and video_heat_submits_3h >= v_lim_3h:
            v_heat_reasons.append(f"3h连续提交={video_heat_submits_3h}/{v_lim_3h}")
        v_np_heat_due = bool(creating_new_project and v_lim_90m > 0 and video_heat_submits_90m >= v_lim_90m and v_heat_min > 0.0)
        if v_np_heat_due:
            v_heat_reasons.append(f"建新项前90m提交={video_heat_submits_90m}/{v_lim_90m}")
        video_heat_rest_due = bool(v_heat_min > 0.0 and (bool(v_heat_reasons)))
        if video_heat_rest_due and v_gen_times:
            video_heat_rest_remaining_sec = max(0.0, (v_gen_times[-1] + v_heat_min) - ts)
            if video_heat_rest_remaining_sec <= 0.0:
                video_heat_rest_due = False
                v_np_heat_due = False
                v_heat_reasons = []
        else:
            video_heat_rest_remaining_sec = 0.0

        return {
            "ledger_path": str(self.ledger_path).replace("\\", "/"),
            "breaker_open": breaker_open,
            "breaker_requires_manual_reset": manual,
            "breaker_reason": str(br.get("reason") or ""),
            "breaker_remaining_sec": round(rem_breaker_sec, 1),
            "breaker_until_iso": str(br.get("until_iso") or ""),
            "upload_breaker_open": upload_breaker_open,
            "upload_breaker_remaining_sec": round(upload_breaker_rem, 1),
            "upload_breaker_until_iso": str(ub.get("until_iso") or "") if upload_breaker_open else "",
            "upload_breaker_reason": str(ub.get("reason") or "") if upload_breaker_open else "",
            "hour_count": len(hour_events),
            "max_per_hour": policy.max_per_hour,
            "effective_max_per_hour": eff_max_per_hour,
            "day_count": len(day_events),
            "max_per_day": policy.max_per_day,
            "effective_max_per_day": eff_max_per_day,
            "day_credits": day_credits,
            "max_daily_credits": policy.max_daily_credits,
            "recent_waf_recovery": recent_waf_recovery,
            "waf_recovery_until_iso": waf_state["waf_recovery_until_iso"],
            "waf_recovery_remaining_sec": waf_state["waf_recovery_remaining_sec"],
            "waf_escalation_tier": waf_state["waf_escalation_tier"],
            "waf_graduated": waf_state["waf_graduated"],
            "waf_graduated_ts": waf_state["waf_graduated_ts"],
            "waf_recovery_started_ts": waf_state["waf_recovery_started_ts"],
            "waf_recovery_modality": waf_state["waf_recovery_modality"],
            "waf_recovery_required_sec": waf_state["waf_recovery_required_sec"],
            "waf_recovery_required_ok": waf_state["waf_recovery_required_ok"],
            "waf_recovery_elapsed_sec": waf_state["waf_recovery_elapsed_sec"],
            "waf_recovery_ok_remaining": waf_state["waf_recovery_ok_remaining"],
            "is_peak_hours": peak,
            "apply_peak_slowdown": bool(policy.apply_peak_slowdown),
            "last_waf_ts": waf_state["last_waf_ts"],
            "waf_hits_24h": waf_state["waf_hits_24h"],
            "post_waf_ok_count": post_waf_ok_count,
            "in_waf_probe_phase": in_waf_probe_phase,
            "effective_min_gap_sec": round(eff_min_gap, 1),
            "min_gap_wait_sec": round(gap_wait, 1),
            "last_video_submit_ts": last_video_submit_ts,
            "effective_video_s2s_gap_sec": round(eff_video_s2s, 1),
            "video_s2s_wait_sec": round(video_s2s_wait, 1),
            "last_video_finish_ts": last_video_gen_ts,
            "effective_video_finish_floor_sec": round(eff_video_finish, 1),
            "video_finish_floor_wait_sec": round(video_finish_wait, 1),
            "last_ts": last_ts,
            "last_action": last_action,
            "upscale_post_video_cooldown_remaining_sec": round(upscale_post_video_cd_rem, 1),
            "last_char_ts": waf_state["last_char_ts"],
            "effective_char_cooldown_sec": waf_state["effective_char_cooldown_sec"],
            "char_cooldown_remaining_sec": waf_state["char_cooldown_remaining_sec"],
            "next_hour_slot_wait_sec": max(0.001, round(next_hour_slot_sec, 3)) if next_hour_slot_sec > 0.0 else 0.0,
            **telemetry,
            **waf_win,
            **_summarize_modalities(submitted_events, policy, ts, recent_waf_recovery, "video"),
            "waf_recovery_end_ts": waf_state["waf_recovery_end_ts"],
            "waf_probe_gap_min_sec": waf_state["waf_probe_gap_min_sec"],
            "waf_probe_gap_max_sec": waf_state["waf_probe_gap_max_sec"],
            "last_heat_rest_ts": last_heat_rest_ts,
            "video_continuous_run_sec": round(video_continuous_run_sec, 1),
            "video_continuous_run_max_sec": round(v_cont_max, 1),
            "video_heat_submits_3h": video_heat_submits_3h,
            "video_heat_rest_submits_3h_limit": v_lim_3h,
            "video_heat_submits_90m": video_heat_submits_90m,
            "video_new_project_heat_submits_90m_limit": v_lim_90m,
            "video_heat_rest_due": video_heat_rest_due,
            "video_new_project_heat_rest_due": v_np_heat_due,
            "video_heat_rest_reasons": v_heat_reasons,
            "video_heat_rest_remaining_sec": round(video_heat_rest_remaining_sec, 1),
            "effective_video_heat_rest_min_sec": round(v_heat_min, 1),
            "effective_video_heat_rest_max_sec": round(v_heat_max, 1),
            **waf_state["chrome_launch_summary"],
            **nurture_meta,
        }

    def summarize_image(self, policy: TrafficPolicy, current_ts: float | None = None) -> dict[str, Any]:
        ts = now_ts() if current_ts is None else current_ts
        policy, nurture_meta = apply_account_nurture_policy(policy, self.profile, current_ts=ts)
        data = self.load()
        br = data.get("breaker") or {}
        manual = bool(br.get("requires_manual_reset"))
        until_ts = float(br.get("until_ts") or 0.0)
        breaker_open = manual or (bool(br.get("active")) and until_ts > ts) or self._silence_until(data) > ts
        rem_breaker_sec = max(0.0, until_ts - ts) if (not manual and breaker_open) else 0.0

        ub = data.get("upload_breaker") or {}
        ub_until_ts = float(ub.get("until_ts") or 0.0)
        upload_breaker_open = bool(ub.get("active")) and ub_until_ts > ts
        upload_breaker_rem = max(0.0, ub_until_ts - ts) if upload_breaker_open else 0.0

        all_events = [e for e in data.get("events", []) if e.get("action") in ALL_FLOW_ACTIONS]
        submitted_events = [e for e in all_events if not _is_local_unsubmitted_event(e)]
        img_day = [
            e for e in all_events
            if e.get("action") in IMAGE_ACTIONS
            and float(e.get("ts") or 0.0) >= ts - 86400.0
            and e.get("outcome") in ("OK", "SAME_IMAGE_SUSPECT")
        ]
        pools = {"nano3_1k": 0, "nano_pro": 0, "nano2_shared": 0, "image_upscale_2k": 0, "image_upscale_4k": 0}
        for e in img_day:
            p = str(e.get("quota_pool") or "")
            if not p:
                try:
                    p = image_quota_pool(str(e.get("action") or "t2i"), str(e.get("model") or "nano2"))
                except ValueError:
                    p = "nano2_shared"
            if p in pools:
                pools[p] += max(1, int(e.get("quota_units") or 1))

        waf_state = _compute_waf_and_char_state(data, all_events, submitted_events, policy, ts, modality="image")
        last_waf_ts = float(waf_state["last_waf_ts"])
        recent_waf_recovery = bool(waf_state["recent_waf_recovery"])
        post_waf_ok_count = int(waf_state["post_waf_ok_count"])
        in_waf_probe_phase = bool(waf_state["in_waf_probe_phase"])
        peak = is_peak_hours(ts)
        peak_slowdown_active = bool(peak and policy.apply_peak_slowdown)

        eff_waf_cap = min(
            max(1, int(policy.max_recaptcha_per_window)),
            max(1, int(policy.max_recaptcha_hard_ceiling)),
        )
        if peak_slowdown_active or recent_waf_recovery:
            eff_waf_cap = min(eff_waf_cap, max(1, int(policy.peak_max_recaptcha_per_window)))
        waf_win = self._summarize_recaptcha_window(all_events, policy, ts, effective_cap=eff_waf_cap)

        eff_min_gap = policy.image_waf_recovery_gap_sec if recent_waf_recovery else policy.image_min_gap_sec
        if peak_slowdown_active:
            eff_min_gap = max(eff_min_gap, 50.0)
        if in_waf_probe_phase and post_waf_ok_count > 0:
            eff_min_gap = max(eff_min_gap, float(policy.waf_recovery_probe_gap_sec))

        last_ts = max((float(e.get("ts") or 0.0) for e in submitted_events), default=0.0)
        gap_wait = max(0.0, (last_ts + eff_min_gap) - ts) if last_ts > 0 else 0.0

        last_submit_ts = max(
            (
                float(e["submit_start_ts"]) if e.get("submit_start_ts") is not None else float(e.get("ts") or 0.0)
                for e in submitted_events
            ),
            default=0.0,
        )
        if recent_waf_recovery:
            eff_s2s_gap = float(policy.image_s2s_recovery_gap_sec)
        elif peak_slowdown_active:
            eff_s2s_gap = float(policy.image_s2s_peak_gap_sec)
        else:
            eff_s2s_gap = float(policy.image_s2s_gap_sec)
        s2s_wait = max(0.0, (last_submit_ts + eff_s2s_gap) - ts) if last_submit_ts > 0 else 0.0
        eff_finish_floor = (
            float(policy.image_finish_floor_recovery_sec)
            if recent_waf_recovery
            else float(policy.image_finish_floor_sec)
        )
        if peak_slowdown_active:
            eff_finish_floor = max(eff_finish_floor, 20.0)
        finish_floor_wait = (
            max(0.0, (last_ts + eff_finish_floor) - ts) if last_ts > 0 else 0.0
        )
        probe_wait = (
            max(0.0, (last_ts + float(policy.waf_recovery_probe_gap_sec)) - ts)
            if (last_ts > 0 and in_waf_probe_phase and post_waf_ok_count > 0)
            else 0.0
        )

        last_img_gen_ev = max(
            (
                e for e in submitted_events
                if e.get("action") in IMAGE_ACTIONS
                and e.get("action") != "image_upscale"
                and float(e.get("ts") or 0.0) > 0.0
            ),
            key=lambda e: float(e.get("ts") or 0.0),
            default=None,
        )
        last_image_episode = str((last_img_gen_ev or {}).get("episode") or "").strip()
        try:
            last_image_wave_id = int((last_img_gen_ev or {}).get("wave_id") or 0)
        except (TypeError, ValueError):
            last_image_wave_id = 0
        last_image_finish_ts = float((last_img_gen_ev or {}).get("ts") or 0.0)
        pack_base_lo = max(0.0, float(policy.image_pack_switch_rest_min_sec))
        pack_base_hi = max(pack_base_lo, float(policy.image_pack_switch_rest_max_sec))
        if recent_waf_recovery:
            eff_pack_rest_min = max(pack_base_lo, float(policy.image_pack_switch_recovery_rest_min_sec))
            eff_pack_rest_max = max(eff_pack_rest_min, pack_base_hi, float(policy.image_pack_switch_recovery_rest_max_sec))
        else:
            eff_pack_rest_min = pack_base_lo
            eff_pack_rest_max = pack_base_hi

        image_hour_events = [
            e for e in submitted_events
            if e.get("action") in IMAGE_ACTIONS
            and float(e.get("ts") or 0.0) >= ts - 3600.0
            and _event_recaptcha_tokens(e) > 0
        ]
        image_hour_count = len(image_hour_events)
        eff_img_max_hour = int(policy.image_max_per_hour)
        if (
            recent_waf_recovery
            and int(policy.image_max_per_hour) > 0
            and int(policy.image_waf_recovery_max_per_hour) > 0
        ):
            eff_img_max_hour = min(
                int(policy.image_max_per_hour),
                int(policy.image_waf_recovery_max_per_hour),
            )
        next_hour_slot_wait_sec = 0.0
        if eff_img_max_hour > 0 and image_hour_count >= eff_img_max_hour and image_hour_events:
            oldest = min(float(e.get("ts") or ts) for e in image_hour_events)
            next_hour_slot_wait_sec = max(0.0, (oldest + 3600.0) - ts)

        daily_image_submits = sum(
            1
            for e in submitted_events
            if e.get("action") in IMAGE_ACTIONS
            and e.get("action") != "image_upscale"
            and float(e.get("ts") or 0.0) >= ts - 86400.0
            and _event_recaptcha_tokens(e) > 0
        )
        last_heat_rest_ts = float(data.get("last_heat_rest_ts") or 0.0)
        heat_every = int(policy.image_daily_heat_rest_every)
        submits_since_heat_rest = sum(
            1
            for e in submitted_events
            if e.get("action") in IMAGE_ACTIONS
            and e.get("action") != "image_upscale"
            and float(e.get("ts") or 0.0) >= ts - 86400.0
            and float(e.get("ts") or 0.0) > last_heat_rest_ts
            and _event_recaptcha_tokens(e) > 0
        )
        img_rest_min = max(0.0, float(getattr(policy, "image_daily_heat_rest_min_sec", 1200.0) or 0.0))
        img_cont_max = max(0.0, float(getattr(policy, "image_continuous_run_max_sec", 7200.0) or 0.0))
        img_gen_times = sorted(
            float(e.get("ts") or 0.0)
            for e in submitted_events
            if e.get("action") in IMAGE_ACTIONS
            and e.get("action") != "image_upscale"
            and _event_recaptcha_tokens(e) > 0
            and 0.0 < float(e.get("ts") or 0.0) <= ts
        )
        img_natural_rest_floor = last_heat_rest_ts
        if img_rest_min > 0.0 and img_gen_times:
            if (ts - img_gen_times[-1]) >= img_rest_min:
                img_natural_rest_floor = max(img_natural_rest_floor, ts)
            else:
                for prev_t, cur_t in zip(img_gen_times, img_gen_times[1:]):
                    if (cur_t - prev_t) >= img_rest_min:
                        img_natural_rest_floor = max(img_natural_rest_floor, prev_t)
        active_img_times = [t for t in img_gen_times if t > img_natural_rest_floor]
        image_continuous_run_sec = 0.0
        if active_img_times:
            img_run_start = active_img_times[0]
            img_launch_ts_list = [
                float(e.get("ts") or 0.0)
                for e in all_events
                if str(e.get("action") or "") == "chrome_launch"
                and img_natural_rest_floor < float(e.get("ts") or 0.0) <= img_run_start
                and (img_run_start - float(e.get("ts") or 0.0)) <= 1800.0
            ]
            if img_launch_ts_list:
                img_run_start = min(img_run_start, max(img_launch_ts_list))
            image_continuous_run_sec = max(0.0, ts - img_run_start)
        image_heat_rest_reasons: list[str] = []
        if heat_every > 0 and submits_since_heat_rest >= heat_every:
            image_heat_rest_reasons.append(f"累计提交={submits_since_heat_rest}/{heat_every}")
        if img_cont_max > 0.0 and img_rest_min > 0.0 and image_continuous_run_sec >= img_cont_max:
            image_heat_rest_reasons.append(f"连续运行={image_continuous_run_sec / 60.0:.0f}m/{img_cont_max / 60.0:.0f}m")
        heat_rest_due = bool(image_heat_rest_reasons)

        np_heat_win_sec = max(60.0, float(policy.image_new_project_heat_window_sec))
        np_heat_90m_floor = max(ts - np_heat_win_sec, last_heat_rest_ts)
        np_heat_1h_floor = max(ts - 3600.0, last_heat_rest_ts)
        heat_submits_90m = sum(
            1
            for e in submitted_events
            if e.get("action") in IMAGE_ACTIONS
            and e.get("action") != "image_upscale"
            and float(e.get("ts") or 0.0) > np_heat_90m_floor
            and _event_recaptcha_tokens(e) > 0
        )
        heat_submits_1h = sum(
            1
            for e in submitted_events
            if e.get("action") in IMAGE_ACTIONS
            and e.get("action") != "image_upscale"
            and float(e.get("ts") or 0.0) > np_heat_1h_floor
            and _event_recaptcha_tokens(e) > 0
        )
        heat_uploads_1h = sum(
            _event_upload_tokens(e)
            for e in all_events
            if float(e.get("ts") or 0.0) > np_heat_1h_floor
        )
        np_lim_90m = int(policy.image_new_project_heat_submits_90m)
        np_lim_1h = int(policy.image_new_project_heat_submits_1h)
        np_lim_up = int(policy.image_new_project_heat_uploads_1h)
        np_rest_min = max(0.0, float(policy.image_new_project_heat_rest_min_sec))
        np_rest_max = max(np_rest_min, float(policy.image_new_project_heat_rest_max_sec))
        new_project_heat_reasons: list[str] = []
        if np_lim_90m > 0 and heat_submits_90m >= np_lim_90m:
            new_project_heat_reasons.append(f"90m提交={heat_submits_90m}/{np_lim_90m}")
        if np_lim_1h > 0 and heat_submits_1h >= np_lim_1h:
            new_project_heat_reasons.append(f"1h提交={heat_submits_1h}/{np_lim_1h}")
        if np_lim_up > 0 and heat_uploads_1h >= np_lim_up:
            new_project_heat_reasons.append(f"1h上传={heat_uploads_1h}/{np_lim_up}")
        new_project_heat_high = bool(new_project_heat_reasons and np_rest_min > 0.0)

        active_model_breakers: dict[str, dict[str, Any]] = {}
        for pool_name, info in (data.get("model_breakers") or {}).items():
            if isinstance(info, dict) and float(info.get("until_ts") or 0.0) > ts:
                active_model_breakers[pool_name] = {
                    "until_iso": str(info.get("until_iso") or ""),
                    "remaining_sec": round(float(info.get("until_ts") or 0.0) - ts, 1),
                    "reason": str(info.get("reason") or ""),
                }

        telemetry = _summarize_telemetry(all_events, policy, ts)

        return {
            "ledger_path": str(self.ledger_path).replace("\\", "/"),
            "breaker_open": breaker_open,
            "breaker_requires_manual_reset": manual,
            "breaker_reason": str(br.get("reason") or ""),
            "breaker_remaining_sec": round(rem_breaker_sec, 1),
            "breaker_until_iso": str(br.get("until_iso") or ""),
            "upload_breaker_open": upload_breaker_open,
            "upload_breaker_remaining_sec": round(upload_breaker_rem, 1),
            "upload_breaker_until_iso": str(ub.get("until_iso") or "") if upload_breaker_open else "",
            "upload_breaker_reason": str(ub.get("reason") or "") if upload_breaker_open else "",
            "model_breakers": active_model_breakers,
            "recent_waf_recovery": recent_waf_recovery,
            "waf_recovery_until_iso": waf_state["waf_recovery_until_iso"],
            "waf_recovery_remaining_sec": waf_state["waf_recovery_remaining_sec"],
            "waf_escalation_tier": waf_state["waf_escalation_tier"],
            "waf_graduated": waf_state["waf_graduated"],
            "waf_graduated_ts": waf_state["waf_graduated_ts"],
            "waf_recovery_started_ts": waf_state["waf_recovery_started_ts"],
            "waf_recovery_modality": waf_state["waf_recovery_modality"],
            "waf_recovery_required_sec": waf_state["waf_recovery_required_sec"],
            "waf_recovery_required_ok": waf_state["waf_recovery_required_ok"],
            "waf_recovery_elapsed_sec": waf_state["waf_recovery_elapsed_sec"],
            "waf_recovery_ok_remaining": waf_state["waf_recovery_ok_remaining"],
            "is_peak_hours": peak,
            "apply_peak_slowdown": bool(policy.apply_peak_slowdown),
            "last_waf_ts": last_waf_ts,
            "waf_hits_24h": waf_state["waf_hits_24h"],
            "post_waf_ok_count": post_waf_ok_count,
            "in_waf_probe_phase": in_waf_probe_phase,
            "last_char_ts": waf_state["last_char_ts"],
            "effective_char_cooldown_sec": waf_state["effective_char_cooldown_sec"],
            "char_cooldown_remaining_sec": waf_state["char_cooldown_remaining_sec"],
            "effective_min_gap_sec": round(eff_min_gap, 1),
            "min_gap_wait_sec": round(gap_wait, 1),
            "last_ts": last_ts,
            "last_submit_ts": last_submit_ts,
            "effective_s2s_gap_sec": round(eff_s2s_gap, 1),
            "s2s_wait_sec": round(s2s_wait, 1),
            "effective_finish_floor_sec": round(eff_finish_floor, 1),
            "finish_floor_wait_sec": round(finish_floor_wait, 1),
            "probe_wait_sec": round(probe_wait, 1),
            "last_image_episode": last_image_episode,
            "last_image_wave_id": last_image_wave_id,
            "last_image_finish_ts": last_image_finish_ts,
            "effective_pack_switch_rest_min_sec": round(eff_pack_rest_min, 1),
            "effective_pack_switch_rest_max_sec": round(eff_pack_rest_max, 1),
            "image_i2i_extra_gap_min_sec": round(max(0.0, float(policy.image_i2i_extra_gap_min_sec)), 1),
            "image_i2i_extra_gap_max_sec": round(max(0.0, float(policy.image_i2i_extra_gap_max_sec)), 1),
            "image_hour_count": image_hour_count,
            "image_max_per_hour": int(policy.image_max_per_hour),
            "effective_image_max_per_hour": eff_img_max_hour,
            "next_hour_slot_wait_sec": max(0.001, round(next_hour_slot_wait_sec, 3)) if next_hour_slot_wait_sec > 0.0 else 0.0,
            "daily_image_submits": daily_image_submits,
            "image_daily_heat_rest_every": heat_every,
            "image_continuous_run_sec": round(image_continuous_run_sec, 1),
            "image_continuous_run_max_sec": round(img_cont_max, 1),
            "image_heat_rest_reasons": image_heat_rest_reasons,
            "submits_since_heat_rest": submits_since_heat_rest,
            "heat_rest_due": heat_rest_due,
            "last_heat_rest_ts": last_heat_rest_ts,
            "heat_submits_90m": heat_submits_90m,
            "heat_submits_1h": heat_submits_1h,
            "heat_uploads_1h": heat_uploads_1h,
            "new_project_heat_high": new_project_heat_high,
            "new_project_heat_reasons": new_project_heat_reasons,
            "effective_new_project_heat_rest_min_sec": round(np_rest_min, 1),
            "effective_new_project_heat_rest_max_sec": round(np_rest_max, 1),
            **telemetry,
            **waf_win,
            **_summarize_modalities(submitted_events, policy, ts, recent_waf_recovery, "image"),
            "waf_recovery_end_ts": waf_state["waf_recovery_end_ts"],
            "waf_probe_gap_min_sec": waf_state["waf_probe_gap_min_sec"],
            "waf_probe_gap_max_sec": waf_state["waf_probe_gap_max_sec"],
            **waf_state["chrome_launch_summary"],
            **nurture_meta,
            "pools": {
                "nano3_1k": {"used": pools["nano3_1k"], "cap": policy.image_nano3_daily_cap},
                "nano_pro": {"used": pools["nano_pro"], "cap": policy.image_pro_daily_cap},
                "nano2_shared": {"used": pools["nano2_shared"], "cap": policy.image_nano2_shared_daily_cap},
                "image_upscale_2k": {"used": pools["image_upscale_2k"], "cap": policy.image_upscale_2k_daily_cap},
                "image_upscale_4k": {"used": pools["image_upscale_4k"], "cap": policy.image_upscale_4k_daily_cap},
            },
        }

    def check_image_pre_submit(
        self,
        action: str,
        model: str,
        policy: TrafficPolicy,
        scale: str = "",
        current_ts: float | None = None,
        count: int = 1,
        has_uploads: bool | None = None,
        est_uploads: int | None = None,
        fallback_uploads: int = 0,
        episode: str = "",
        wave_id: int | None = None,
        creating_new_project: bool = False,
    ) -> tuple[bool, float, str, int, dict[str, Any]]:
        """图像/图片放大提交前统一守卫，返回 (allowed, wait_sec, reason, exit_code, summary)。"""
        eff_ts = now_ts() if current_ts is None else float(current_ts)
        policy, _ = apply_account_nurture_policy(policy, self.profile, current_ts=eff_ts)
        s = self.summarize_image(policy, current_ts=eff_ts)
        eff_action = str(action or "").strip().lower()
        eff_fb_uploads = max(0, int(fallback_uploads or 0))
        if est_uploads is not None:
            eff_est_uploads = max(0, int(est_uploads))
            is_upload_req = eff_est_uploads > 0
        elif has_uploads is not None:
            is_upload_req = bool(has_uploads)
            eff_est_uploads = 1 if is_upload_req else 0
        else:
            is_upload_req = eff_action in ("i2i", "image_i2i")
            eff_est_uploads = 1 if is_upload_req else 0
        if s["breaker_open"]:
            if s["breaker_requires_manual_reset"]:
                return (
                    False,
                    0.0,
                    f"全局熔断器已锁定（需人工处理后重置）：{s['breaker_reason']}。请先在 Chrome 人工交互/重登后再执行 reset-breaker。",
                    EXIT_AUTH_OR_CAPTCHA,
                    s,
                )
            mins = round(s["breaker_remaining_sec"] / 60.0, 1)
            return (
                False,
                0.0,
                f"限流熔断冷静期未结束（剩余约 {mins} 分钟，至 {s['breaker_until_iso']}）：{s['breaker_reason']}",
                EXIT_TRAFFIC_CAP,
                s,
            )

        cross_wait = s["cross_modal_cooldown_remaining_sec"]
        if cross_wait > 0.0:
            return False, cross_wait, f"跨模态冷却（视频转图片）剩余 {cross_wait:.1f} 秒，请等待共享流量窗口冷却。", EXIT_TRAFFIC_CAP, s

        if s.get("upload_breaker_open") and is_upload_req:
            mins = round(float(s.get("upload_breaker_remaining_sec", 0.0)) / 60.0, 1)
            return (
                False,
                0.0,
                f"资产上传桶限流熔断未结束（剩余约 {mins} 分钟，至 {s.get('upload_breaker_until_iso', '')}）：{s.get('upload_breaker_reason', '')}（纯 t2i/image_upscale/站内UUID复用不受影响）",
                EXIT_TRAFFIC_CAP,
                s,
            )

        if s["is_peak_hours"] and policy.block_peak_hours:
            return (
                False,
                0.0,
                "当前处于 Flow 全球高峰期（北京时间 22:00-01:00 / UTC 14:00-17:00）且已开启 --block-peak，已自动停机避峰。",
                EXIT_TRAFFIC_CAP,
                s,
            )

        eff_waf_cap = int(s["effective_max_recaptcha_per_window"])
        cur_waf_tokens = int(s["waf_window_tokens"])
        # 10m 生成令牌窗仅计生成/放大提交本身（1 token），参考图上传不占用生成令牌窗。
        req_tokens = 1
        s["waf_request_tokens"] = req_tokens
        s["oversized_waf_request"] = False
        s["waf_upload_need"] = eff_est_uploads + eff_fb_uploads
        if cur_waf_tokens >= eff_waf_cap:
            raw_wait_slot = float(s["next_waf_slot_wait_sec"])
            if raw_wait_slot <= 0.0:
                raw_wait_slot = max(raw_wait_slot, self._next_waf_wait_for_request(policy, eff_ts, eff_waf_cap, req_tokens))
            wait_slot = max(0.001, round(raw_wait_slot, 3)) if raw_wait_slot > 0.0 else 0.0
            s["next_waf_slot_wait_sec_for_request"] = wait_slot
            mins = round(wait_slot / 60.0, 1)
            win_m = int(round(float(s["waf_window_sec"]) / 60.0))
            detail = (
                f"{cur_waf_tokens}/{eff_waf_cap} 次生成提交令牌"
                f"（独立观测上传 {s.get('waf_window_upload_tokens', 0)} 张，不占生成窗）"
            )
            return (
                False,
                wait_slot,
                f"已触及视频+图像合并 {win_m} 分钟 WAF 令牌安全上限 ({detail})，"
                f"已主动停机避风，建议约 {mins} 分钟后再续跑。",
                EXIT_TRAFFIC_CAP,
                s,
            )

        eff_img_max_hour = int(s.get("effective_image_max_per_hour", policy.image_max_per_hour))
        img_hour_cnt = int(s.get("image_hour_count", 0))
        if eff_img_max_hour > 0 and img_hour_cnt >= eff_img_max_hour:
            wait_sec = float(s.get("next_hour_slot_wait_sec", 0.0))
            mins = round(wait_sec / 60.0, 1)
            downgrade_note = "（WAF 60m恢复期自动降档）" if s.get("recent_waf_recovery") and eff_img_max_hour < int(policy.image_max_per_hour) else ""
            return (
                False,
                wait_sec,
                f"已触及图像滚动 1 小时安全上限{downgrade_note} ({img_hour_cnt}/{eff_img_max_hour})，建议约 {mins} 分钟后再续跑。",
                EXIT_TRAFFIC_CAP,
                s,
            )

        char_rem = float(s.get("char_cooldown_remaining_sec", 0.0))
        if char_rem > 0.0:
            eff_cd = float(s.get("effective_char_cooldown_sec", 900.0))
            cd_mode = "WAF 60m恢复期 30 分钟" if s.get("recent_waf_recovery") else "常规 15 分钟"
            return (
                False,
                0.0,
                f"建卡后冷却中（{cd_mode}静置规则，总冷却 {int(round(eff_cd))}s，剩余 {round(char_rem, 1)}s），"
                f"禁止在角色建卡后立即发起生图/放大请求；如需覆盖请显式传 --char-cooldown-sec。",
                EXIT_TRAFFIC_CAP,
                s,
            )

        pool = image_quota_pool(action, model, scale=scale)
        mb = (s.get("model_breakers") or {}).get(pool)
        if mb:
            return (
                False,
                0.0,
                f"模型池 {pool} 已触发当日配额隔离（至 {mb['until_iso']}）：{mb['reason']}",
                EXIT_MODEL_QUOTA,
                s,
            )

        pool_info = (s.get("pools") or {}).get(pool) or {"used": 0, "cap": 560}
        need = max(1, int(count))
        if int(pool_info["used"]) + need > int(pool_info["cap"]):
            return (
                False,
                0.0,
                f"本地账本显示模型池 {pool} 将超过 24h 安全上限 ({pool_info['used']}+{need}/{pool_info['cap']})，已停止提交。",
                EXIT_MODEL_QUOTA,
                s,
            )

        # V2 图像节拍以 S2S + Finish-to-Start 底线 + 恢复期探针 + 跨包/跨波切换波间冷却为准，避免被旧版固定 35s/60s min_gap 锁死随机抖动
        cur_ep = str(episode or "").strip()
        prev_ep = str(s.get("last_image_episode") or "").strip()
        prev_wave = int(s.get("last_image_wave_id") or 0)
        prev_img_ts = float(s.get("last_image_finish_ts") or 0.0)
        cur_wave_num = int(wave_id) if (wave_id is not None and int(wave_id) > 0) else 0
        ep_switched = bool(cur_ep and prev_ep and cur_ep != prev_ep)
        wave_switched = bool(cur_ep and prev_ep and cur_ep == prev_ep and cur_wave_num > 0 and prev_wave > 0 and cur_wave_num != prev_wave)
        eff_pack_min = float(s.get("effective_pack_switch_rest_min_sec") or 0.0)
        pack_switch_detected = bool((ep_switched or wave_switched) and prev_img_ts > 0.0 and eff_action != "image_upscale" and eff_pack_min > 0.0)
        pack_switch_wait = round(max(0.0, (prev_img_ts + eff_pack_min) - eff_ts), 1) if pack_switch_detected else 0.0
        s["pack_switch_detected"] = pack_switch_detected
        s["pack_switch_kind"] = ("episode" if ep_switched else ("wave" if wave_switched else ""))
        s["pack_switch_from_episode"] = prev_ep if pack_switch_detected else ""
        s["pack_switch_to_episode"] = cur_ep if pack_switch_detected else ""
        s["pack_switch_from_wave"] = prev_wave if pack_switch_detected else 0
        s["pack_switch_to_wave"] = cur_wave_num if pack_switch_detected else 0
        s["pack_switch_wait_sec"] = pack_switch_wait

        np_rest_min_val = float(s.get("effective_new_project_heat_rest_min_sec") or 0.0)
        np_rest_max_val = max(np_rest_min_val, float(s.get("effective_new_project_heat_rest_max_sec") or np_rest_min_val))
        np_elapsed = max(0.0, eff_ts - prev_img_ts) if prev_img_ts > 0.0 else 0.0
        new_project_heat_rest_due = bool(
            creating_new_project
            and s.get("new_project_heat_high")
            and prev_img_ts > 0.0
            and eff_action != "image_upscale"
            and np_rest_min_val > 0.0
            and np_elapsed < np_rest_max_val
        )
        new_project_heat_rest_wait = (
            round(max(0.0, (prev_img_ts + np_rest_min_val) - eff_ts), 1)
            if new_project_heat_rest_due
            else 0.0
        )
        s["creating_new_project"] = bool(creating_new_project)
        s["new_project_heat_rest_due"] = new_project_heat_rest_due
        s["new_project_heat_rest_wait_sec"] = new_project_heat_rest_wait

        wait_sec = max(
            float(s.get("s2s_wait_sec") or 0.0),
            float(s.get("finish_floor_wait_sec") or 0.0),
            float(s.get("probe_wait_sec") or 0.0),
            pack_switch_wait,
            new_project_heat_rest_wait,
        )
        if float(policy.image_min_gap_sec) > 35.0:
            wait_sec = max(wait_sec, float(s.get("min_gap_wait_sec") or 0.0))
        extra_min = max(0.0, float(policy.image_i2i_extra_gap_min_sec))
        if is_upload_req and extra_min > 0.0:
            last_ts_val = float(s.get("last_ts") or 0.0)
            last_sub_val = float(s.get("last_submit_ts") or 0.0)
            if last_sub_val > 0.0:
                eff_s2s_val = float(s.get("effective_s2s_gap_sec") or policy.image_s2s_gap_sec)
                wait_sec = max(wait_sec, round(max(0.0, (last_sub_val + eff_s2s_val + extra_min) - eff_ts), 1))
            if last_ts_val > 0.0:
                eff_fl_val = float(s.get("effective_finish_floor_sec") or policy.image_finish_floor_sec)
                wait_sec = max(wait_sec, round(max(0.0, (last_ts_val + eff_fl_val + extra_min) - eff_ts), 1))
        return True, round(wait_sec, 1), "OK", EXIT_OK, s

    def check_pre_submit(
        self,
        est_credits: float,
        session_credits: float,
        policy: TrafficPolicy,
        now_ts: float | None = None,
        action: str = "",
        input_image_hashes: list[str] | None = None,
        *,
        current_ts: float | None = None,
        action_type: str = "",
        has_uploads: bool = False,
        est_uploads: int | None = None,
        fallback_uploads: int = 0,
    ) -> tuple[bool, float, str, int]:
        """
        返回 (allowed, wait_sec_before_submit, reason, exit_code)
        - allowed=True 时，调用方需先 sleep(wait_sec_before_submit) 再提交。
        - allowed=False 时，必须立即停机落盘，绝不继续请求 Flow。
        """
        eff_ts = now_ts if now_ts is not None else current_ts
        ts = float(globals()["now_ts"]()) if eff_ts is None else float(eff_ts)
        policy, _ = apply_account_nurture_policy(policy, self.profile, current_ts=ts)
        eff_action = str(action or action_type or "").strip().lower()
        s = self.summarize(policy, current_ts=ts)
        if s["breaker_open"]:
            if s["breaker_requires_manual_reset"]:
                return (
                    False,
                    0.0,
                    f"熔断器已锁定（需人工处理后手动解锁）：{s['breaker_reason']}。"
                    f"请先在 Chrome 手动完成登录/验证，再执行 reset-breaker。",
                    EXIT_AUTH_OR_CAPTCHA,
                )
            mins = round(s["breaker_remaining_sec"] / 60.0, 1)
            return (
                False,
                0.0,
                f"限流熔断冷静期未结束（剩余约 {mins} 分钟，至 {s['breaker_until_iso']}）：{s['breaker_reason']}",
                EXIT_TRAFFIC_CAP,
            )

        cross_wait = s["cross_modal_cooldown_remaining_sec"]
        if cross_wait > 0.0 and eff_action != "character":
            return False, cross_wait, f"跨模态冷却（图片转视频）剩余 {cross_wait:.1f} 秒，请等待共享流量窗口冷却。", EXIT_TRAFFIC_CAP

        if est_uploads is not None:
            eff_est_uploads = max(0, int(est_uploads))
            is_upload_req = eff_est_uploads > 0
        elif has_uploads:
            is_upload_req = True
            eff_est_uploads = 1
        else:
            is_upload_req = eff_action in ("i2v", "r2v", "i2i", "image_i2i")
            eff_est_uploads = 0

        if s.get("upload_breaker_open") and is_upload_req:
            mins = round(float(s.get("upload_breaker_remaining_sec", 0.0)) / 60.0, 1)
            return (
                False,
                0.0,
                f"资产上传桶限流熔断未结束（剩余约 {mins} 分钟，至 {s.get('upload_breaker_until_iso', '')}）：{s.get('upload_breaker_reason', '')}（纯 t2v/upscale/站内UUID复用不受影响）",
                EXIT_TRAFFIC_CAP,
            )

        if s["is_peak_hours"] and policy.block_peak_hours:
            return (
                False,
                0.0,
                "命中全球高峰期阻断（UTC 14:00–17:00 / 北京时间 22:00–01:00），已按 --block-peak 拦截，请错峰执行",
                EXIT_TRAFFIC_CAP,
            )

        if input_image_hashes and int(policy.max_content_policy_hits_per_image) > 0:
            unique_hashes = list(dict.fromkeys(str(h).strip() for h in input_image_hashes if str(h or "").strip()))
            if unique_hashes:
                data = self.load()
                cleared_ts = float((data.get("breaker") or {}).get("content_policy_cleared_ts", 0.0) or 0.0)
                cutoff = max(ts - float(policy.content_policy_image_window_sec), cleared_ts)
                all_events = [e for e in data.get("events", []) if e.get("action") in ALL_FLOW_ACTIONS]
                for h in unique_hashes:
                    h_low = h.lower()
                    cnt = sum(
                        1
                        for ev in all_events
                        if float(ev.get("ts", 0) or 0.0) >= cutoff
                        and (ev.get("outcome") == "CONTENT_POLICY" or int(ev.get("exit_code", 0) or 0) in (5, 41, 47))
                        and h_low in {str(x).strip().lower() for x in (ev.get("input_image_hashes") or []) if str(x or "").strip()}
                    )
                    if cnt >= int(policy.max_content_policy_hits_per_image):
                        return (
                            False,
                            0.0,
                            f"输入图 SHA256={h[:12]} 近 24h 已连续命中内容过滤 {cnt} 次（上限 {policy.max_content_policy_hits_per_image}），"
                            f"已阻止原图硬撞；请改图/换参考图，或人工核实后执行 breaker-reset 清除",
                            EXIT_CONTENT_POLICY,
                        )

        if eff_action == "upscale" and float(policy.upscale_after_video_cooldown_sec) > 0:
            rem = float(s.get("upscale_post_video_cooldown_remaining_sec", 0.0) or 0.0)
            if rem > 0.0:
                return (
                    False,
                    rem,
                    f"距离上次生视频不足 {int(policy.upscale_after_video_cooldown_sec)}s（还需冷却 {int(rem)}s），"
                    f"请先与生视频阶段隔离后再单独跑 1080p 超分",
                    EXIT_TRAFFIC_CAP,
                )

        if eff_action != "character":
            eff_waf_cap = int(s["effective_max_recaptcha_per_window"])
            cur_waf_tokens = int(s["waf_window_tokens"])
            req_tokens = 1
            if cur_waf_tokens >= eff_waf_cap:
                raw_wait_slot = float(s["next_waf_slot_wait_sec"])
                if raw_wait_slot <= 0.0:
                    raw_wait_slot = max(raw_wait_slot, self._next_waf_wait_for_request(policy, ts, eff_waf_cap, req_tokens))
                wait_slot = max(0.001, round(raw_wait_slot, 3)) if raw_wait_slot > 0.0 else 0.0
                mins = round(wait_slot / 60.0, 1)
                win_m = int(round(float(s["waf_window_sec"]) / 60.0))
                cap_reasons: list[str] = []
                if s.get("is_peak_hours") and policy.apply_peak_slowdown:
                    cap_reasons.append("高峰期")
                if s.get("recent_waf_recovery"):
                    cap_reasons.append("WAF 60m恢复期")
                reason_suffix = f"（含{'/'.join(cap_reasons)}主动压回 {eff_waf_cap}）" if cap_reasons else ""
                detail = (
                    f"{cur_waf_tokens}/{eff_waf_cap} 次生成提交令牌"
                    f"（独立观测上传 {s.get('waf_window_upload_tokens', 0)} 张，不占生成窗）"
                )
                return (
                    False,
                    wait_slot,
                    f"已触及视频+图像合并 {win_m} 分钟 WAF 令牌安全上限 ({detail}){reason_suffix}，"
                    f"已主动停机避风，建议约 {mins} 分钟后再续跑。",
                    EXIT_TRAFFIC_CAP,
                )

        char_rem = float(s.get("char_cooldown_remaining_sec", 0.0))
        if eff_action != "character" and char_rem > 0.0:
            eff_cd = float(s.get("effective_char_cooldown_sec", 900.0))
            cd_mode = "WAF 60m恢复期 30 分钟" if s.get("recent_waf_recovery") else "常规 15 分钟"
            return (
                False,
                0.0,
                f"建卡后冷却中（{cd_mode}静置规则，总冷却 {int(round(eff_cd))}s，剩余 {round(char_rem, 1)}s），"
                f"禁止立即发起生视频请求；如需覆盖请显式传 --char-cooldown-sec。",
                EXIT_TRAFFIC_CAP,
            )

        eff_max_hour = int(s.get("effective_max_per_hour", policy.max_per_hour))
        if eff_max_hour > 0 and s["hour_count"] >= eff_max_hour:
            mins = round(s["next_hour_slot_wait_sec"] / 60.0, 1)
            downgrade_note = (
                "（WAF 60m恢复期自动降档）"
                if s.get("recent_waf_recovery") and eff_max_hour < int(policy.max_per_hour)
                else ""
            )
            return (
                False,
                0.0,
                f"已触及滚动 1 小时安全上限 / 单 Profile 每小时视频上限{downgrade_note} ({s['hour_count']}/{eff_max_hour})，"
                f"已主动分断停机，建议约 {mins} 分钟后再跑下一波。",
                EXIT_TRAFFIC_CAP,
            )

        eff_max_day = int(s.get("effective_max_per_day", policy.max_per_day))
        if eff_max_day > 0 and s["day_count"] >= eff_max_day:
            downgrade_note = (
                "（WAF 60m恢复期自动降档）"
                if s.get("recent_waf_recovery") and eff_max_day < int(policy.max_per_day)
                else ""
            )
            return (
                False,
                0.0,
                f"已触及显式设置的 24 小时防过度次数上限{downgrade_note} ({s['day_count']}/{eff_max_day})，"
                f"已主动分断停机。",
                EXIT_TRAFFIC_CAP,
            )

        if policy.max_daily_credits > 0 and (s["day_credits"] + est_credits) > policy.max_daily_credits + 1e-6:
            return (
                False,
                0.0,
                f"本段预计消耗 {est_credits} 点，将超过显式设置的 24 小时积分预算 "
                f"({s['day_credits']} + {est_credits} > {policy.max_daily_credits})，已停机。",
                EXIT_TRAFFIC_CAP,
            )

        if (session_credits + est_credits) > policy.max_session_credits + 1e-6:
            return (
                False,
                0.0,
                f"本段预计消耗 {est_credits} 点，将超过单次分断积分预算 "
                f"({session_credits} + {est_credits} > {policy.max_session_credits})，已分断收口。",
                EXIT_TRAFFIC_CAP,
            )

        wait_s = float(s["min_gap_wait_sec"])
        last_ts = float(s.get("last_ts") or 0.0)
        extra_gap = 0.0
        if (
            last_ts > 0.0
            and (eff_action == "r2v" or s.get("last_action") == "r2v")
            and float(policy.r2v_extra_gap_sec) > 0.0
        ):
            extra_gap = max(extra_gap, float(policy.r2v_extra_gap_sec))
        if (
            last_ts > 0.0
            and eff_est_uploads > 0
            and eff_action in ("i2v", "r2v")
            and float(policy.video_upload_extra_gap_base_sec) > 0.0
        ):
            upload_extra = float(policy.video_upload_extra_gap_base_sec) + max(
                0, eff_est_uploads - 1
            ) * max(0.0, float(policy.video_upload_extra_gap_per_file_sec))
            upload_cap = max(0.0, float(policy.video_upload_extra_gap_cap_sec))
            if upload_cap > 0.0:
                upload_extra = min(upload_extra, upload_cap)
            extra_gap = max(extra_gap, upload_extra)
        if last_ts > 0.0 and extra_gap > 0.0:
            req_gap = float(s["effective_min_gap_sec"]) + extra_gap
            wait_s = max(wait_s, round(max(0.0, (last_ts + req_gap) - ts), 1))
        if eff_action in ("t2v", "i2v", "r2v"):
            wait_s = max(
                wait_s,
                float(s.get("video_s2s_wait_sec") or 0.0),
                float(s.get("video_finish_floor_wait_sec") or 0.0),
            )

        return True, wait_s, "OK", EXIT_OK

    def check_chrome_launch_allowed(
        self, policy: TrafficPolicy, now: float | None = None
    ) -> tuple[bool, str, float]:
        summary = self.summarize(policy, current_ts=now)
        wait = summary["next_chrome_launch_wait_sec"]
        if summary["next_chrome_launch_recovery_wait_sec"] > 0:
            return False, (f"Chrome 冷启恢复窗口 {summary['chrome_launches_recovery']}/{summary['max_chrome_launches_recovery']}，"
                           f"窗口剩余 {summary['next_chrome_launch_recovery_wait_sec']:.1f} 秒，总等待 {wait:.1f} 秒。"), wait
        if summary.get("next_chrome_launch_24h_hard_wait_sec", 0) > 0:
            return False, (f"Chrome 24h 硬顶冷启 {summary['chrome_launches_24h_hard']}/{summary['max_chrome_launches_24h_hard']}，"
                           f"剩余 {summary['next_chrome_launch_24h_hard_wait_sec']:.1f} 秒，请复用共享 daemon。"), wait
        if wait > 0:
            return False, f"Chrome 冷启次数达到上限，剩余 {wait:.1f} 秒，请复用共享 daemon。", wait
        return True, "", 0.0

    def record_chrome_launch(self, launch_id: str, session_mode: str) -> None:
        self.record_event(
            "chrome_launch", "", "", 0, "OK", chrome_launch=True,
            chrome_launch_id=launch_id, session_mode=session_mode,
        )

    def record_event(
        self,
        action: str,
        episode: str,
        segment: str,
        credits: float,
        outcome: str,
        exit_code: int = 0,
        model: str = "",
        quota_pool: str = "",
        recaptcha_tokens: int | None = None,
        quota_units: int = 1,
        submit_start_ts: float | None = None,
        submit_tokens: int | None = None,
        upload_tokens: int = 0,
        chrome_launch: bool | None = None,
        session_mode: str = "",
        input_image_hashes: list[str] | None = None,
        is_waf: bool | None = None,
        chrome_launch_id: str = "",
        request_sent: bool | None = None,
        uploads_sent: bool | None = None,
        upload_uncertain: bool | None = None,
        reconciliation: dict[str, Any] | None = None,
        wave_id: int | None = None,
    ) -> None:
        data = self.load()
        ts = now_ts()
        eff_tokens = (1 if action in RECAPTCHA_ACTIONS else 0) if recaptcha_tokens is None else max(0, int(recaptcha_tokens))
        eff_submit_tokens = eff_tokens if submit_tokens is None else max(0, int(submit_tokens))
        eff_upload_tokens = max(0, int(upload_tokens))
        norm_session_mode = str(session_mode or "").strip()
        rec: dict[str, Any] = {
            "ts": ts,
            "submit_start_ts": float(submit_start_ts if submit_start_ts is not None else ts),
            "iso": iso_now(ts),
            "action": action,
            "episode": episode,
            "segment": segment,
            "credits": round(float(credits), 2),
            "outcome": outcome,
            "exit_code": int(exit_code),
            "recaptcha_tokens": eff_tokens,
            "submit_tokens": eff_submit_tokens,
            "quota_units": max(1, int(quota_units)),
        }
        if reconciliation:
            for key in ("profile", "media_id", "workflow_id", "next_action", "credits_used", "quoted_credits"):
                if key in reconciliation:
                    rec[key] = reconciliation[key]
        if request_sent is not None:
            rec["request_sent"] = request_sent
        has_upload_status = uploads_sent is not None or upload_uncertain is not None
        if has_upload_status:
            rec["uploads_sent"] = None if uploads_sent is None else bool(uploads_sent)
        if has_upload_status or eff_upload_tokens > 0:
            rec["upload_tokens"] = eff_upload_tokens
        if upload_uncertain is not None:
            rec["upload_uncertain"] = bool(upload_uncertain)
        if chrome_launch_id:
            rec["chrome_launch_id"] = chrome_launch_id
        if is_waf is not None:
            rec["is_waf"] = is_waf
        if norm_session_mode:
            rec["session_mode"] = norm_session_mode
        if chrome_launch is not None:
            rec["chrome_launch"] = bool(chrome_launch)
        elif norm_session_mode in ("warm_reused", "daemon_reused"):
            rec["chrome_launch"] = False
        elif norm_session_mode in ("warm_init", "daemon_init", "cold"):
            rec["chrome_launch"] = True
        if model:
            rec["model"] = str(model)
        if quota_pool:
            rec["quota_pool"] = str(quota_pool)
        if wave_id is not None and int(wave_id) > 0:
            rec["wave_id"] = int(wave_id)
        if input_image_hashes:
            norm_hashes = list(dict.fromkeys(str(h).strip() for h in input_image_hashes if str(h or "").strip()))
            if norm_hashes:
                rec["input_image_hashes"] = norm_hashes
        data["events"].append(rec)
        if (
            str(outcome or "").upper() == "OK"
            and action in RECAPTCHA_ACTIONS
            and str(action or "").lower() != "character"
            and not _is_local_unsubmitted_event(rec)
        ):
            all_ev_after = [e for e in data.get("events", []) if e.get("action") in ALL_FLOW_ACTIONS]
            sub_ev_after = [e for e in all_ev_after if not _is_local_unsubmitted_event(e)]
            ev_mod = "image" if action in IMAGE_ACTIONS else "video"
            post_state = _compute_waf_and_char_state(data, all_ev_after, sub_ev_after, TrafficPolicy(), ts, modality=ev_mod)
            last_waf = float(post_state.get("last_waf_ts") or 0.0)
            if last_waf > 0.0 and post_state.get("waf_graduated") and float(data.get("waf_graduated_ts") or 0.0) <= last_waf:
                data["waf_graduated_ts"] = ts
                data["waf_escalation_tier"] = 0
        self.save(data)

    def record_heat_rest(self, current_ts: float | None = None) -> float:
        data = self.load()
        ts = now_ts() if current_ts is None else float(current_ts)
        data["last_heat_rest_ts"] = ts
        self.save(data)
        return ts

    def trip_upload_breaker(self, reason: str, cooldown_sec: float = 3600.0) -> None:
        data = self.load()
        ts = now_ts()
        until_ts = ts + max(60.0, float(cooldown_sec))
        data["upload_breaker"] = {
            "active": True,
            "until_ts": until_ts,
            "until_iso": iso_now(until_ts),
            "reason": str(reason or ""),
            "tripped_at": iso_now(ts),
        }
        self.save(data)

    def compute_rate_limit_cooldown(
        self,
        policy: TrafficPolicy,
        *,
        is_upload: bool = False,
        retry_after_sec: float = 0.0,
    ) -> float:
        data = self.load()
        ts = now_ts()
        cutoff_6h = ts - 21600.0
        ra = max(0.0, float(retry_after_sec or 0.0))
        if is_upload:
            up_list = [
                float(t)
                for t in (data.get("upload_rate_limit_timestamps") or [])
                if float(t or 0.0) >= cutoff_6h
            ]
            up_list.append(ts)
            data["upload_rate_limit_timestamps"] = up_list
            self.save(data)
            return max(float(policy.upload_rate_cooldown_sec), ra)

        gen_list = [
            float(t)
            for t in (data.get("rate_limit_timestamps") or [])
            if float(t or 0.0) >= cutoff_6h
        ]
        prior_hits = len(gen_list)
        gen_list.append(ts)
        data["rate_limit_timestamps"] = gen_list
        self.save(data)
        base = (
            float(policy.rate_limit_repeat_cooldown_sec)
            if prior_hits >= 1
            else float(policy.breaker_cooldown_sec)
        )
        return max(base, ra)

    def trip_breaker(
        self,
        reason: str,
        requires_manual_reset: bool,
        cooldown_sec: float = 2100.0,
        is_waf: bool = False,
        policy: TrafficPolicy | None = None,
    ) -> None:
        data = self.load()
        ts = now_ts()
        until_ts = 0.0 if requires_manual_reset else (ts + max(60.0, float(cooldown_sec)))
        detected_waf = bool(is_waf)
        eff_reason = str(reason or "")
        breaker: dict[str, Any] = {
            "active": True,
            "requires_manual_reset": bool(requires_manual_reset),
            "until_ts": until_ts,
            "until_iso": "" if requires_manual_reset else iso_now(until_ts),
            "reason": eff_reason,
            "tripped_at": iso_now(ts),
        }
        if detected_waf:
            eff_policy = policy if policy is not None else TrafficPolicy()
            raw_all_events = [e for e in data.get("events", []) if e.get("action") in ALL_FLOW_ACTIONS]
            # 排除刚刚（<=10s）随本次 403 写入的同一次 WAF 事件，精准判定撞击前是否处于未毕业恢复/探针态
            prior_all_events = [
                e for e in raw_all_events
                if not (_is_waf_event(e) and 0.0 <= (ts - float(e.get("ts") or 0.0)) <= 10.0)
            ]
            prior_submitted_events = [e for e in prior_all_events if not _is_local_unsubmitted_event(e)]
            prior_waf_state = _compute_waf_and_char_state(
                data, prior_all_events, prior_submitted_events, eff_policy, ts, modality="auto"
            )
            prior_last_waf_ts = float(prior_waf_state.get("last_waf_ts") or 0.0)
            prior_ungraduated = bool(prior_last_waf_ts > 0.0 and not prior_waf_state.get("waf_graduated"))
            prior_in_probe = bool(prior_waf_state.get("in_waf_probe_phase"))
            stored_tier = int(data.get("waf_escalation_tier") or 0)
            if prior_ungraduated:
                prev_tier = max(1, min(3, stored_tier)) if stored_tier > 0 else max(1, min(2, int(prior_waf_state.get("waf_hits_24h") or 1)))
            else:
                prev_tier = 0

            cutoff_7d = ts - 7.0 * 86400.0
            waf_ts_list = [
                float(t)
                for t in (data.get("waf_timestamps") or [])
                if float(t or 0.0) >= cutoff_7d
            ]
            waf_ts_list.append(ts)
            data["waf_timestamps"] = waf_ts_list
            data["last_waf_ts"] = ts
            all_events = raw_all_events
            submitted_events = [e for e in all_events if not _is_local_unsubmitted_event(e)]
            waf_state = _compute_waf_and_char_state(data, all_events, submitted_events, eff_policy, ts, modality="auto")
            waf_hits_24h = int(waf_state["waf_hits_24h"])
            breaker["waf_hits_24h"] = waf_hits_24h

            # 三档状态化冷静期（取代粗糙的“滚动 24h >= 2 一刀切 3h”）：
            # - Tier 1 (45–60m 随机): 正常态首次 403，或上次恢复双达标毕业后的隔期偶发 403
            # - Tier 2 (3h): 探针阶段失败，或降速恢复未毕业期间再次 403
            # - Tier 3 (24h + 强制人工排障): Tier 2 3h 冷却后探针/恢复仍 403，或 24h 内未毕业连撞第 3 次
            if not prior_ungraduated:
                new_tier = 1
                trigger_stage = "isolated_hit"
            elif prev_tier >= 2 or waf_hits_24h >= 3:
                new_tier = 3
                trigger_stage = "tier2_probe_failed" if prior_in_probe else "tier2_recovery_failed"
            else:
                new_tier = 2
                trigger_stage = "probe_failed" if prior_in_probe else "recovery_slowdown_failed"

            data["waf_escalation_tier"] = new_tier
            breaker["waf_escalation_tier"] = new_tier
            breaker["waf_trigger_stage"] = trigger_stage
            if new_tier >= 3:
                rec_cd = max(3600.0, float(getattr(eff_policy, "waf_tier3_cooldown_sec", 86400.0)))
                breaker["recommended_cooldown_sec"] = rec_cd
                breaker["recommended_silent_until_iso"] = iso_now(ts + rec_cd)
                breaker["manual_remediation_required"] = True
                breaker["remediation_checklist"] = [
                    "清理 flow.google.com 与 labs.google 站点数据（切忌全清 Google 账号 Cookie）",
                    "核查当前固定静态住宅 IP 出口与代理链路一致性",
                    "在真 Chrome 手动正常浏览交互养分后再复位并走两阶探针",
                ]
                if "24 小时" not in eff_reason and "Tier 3" not in eff_reason:
                    breaker["reason"] = (
                        f"{eff_reason}；Tier 3（3h 冷却后仍撞 403 / 24h 未毕业连撞第 {max(3, waf_hits_24h)} 次），"
                        f"强制无线电静默 24 小时（至少至 {breaker['recommended_silent_until_iso']}），"
                        f"必须人工排障（清 flow.google.com/labs.google 站点数据 + 核固定住宅 IP + 真 Chrome 人工浏览）后再复位。"
                    ).lstrip("；")
            elif new_tier == 2:
                rec_cd = max(60.0, float(eff_policy.waf_repeat_cooldown_sec))
                breaker["recommended_cooldown_sec"] = rec_cd
                breaker["recommended_silent_until_iso"] = iso_now(ts + rec_cd)
                stage_note = (
                    "探针阶段再撞 403"
                    if trigger_stage == "probe_failed"
                    else "降速恢复未毕业期间再撞 403（需停机核查根因/降低节拍，禁自动试错）"
                )
                if "强制停火" not in eff_reason and "3 小时" not in eff_reason:
                    breaker["reason"] = (
                        f"{eff_reason}；Tier 2（{stage_note}，24h 累计 {waf_hits_24h} 次 WAF/403），"
                        f"强制停火 3 小时（至少至 {breaker['recommended_silent_until_iso']}）后再人工检查恢复。"
                    ).lstrip("；")
            else:
                lo = float(getattr(eff_policy, "waf_first_cooldown_min_sec", eff_policy.waf_first_cooldown_sec))
                hi = float(getattr(eff_policy, "waf_first_cooldown_max_sec", eff_policy.waf_first_cooldown_sec))
                if float(eff_policy.waf_first_cooldown_sec) != 2700.0 and lo == 2700.0 and hi == 3600.0:
                    rec_cd = max(60.0, float(eff_policy.waf_first_cooldown_sec))
                else:
                    lo = max(60.0, lo)
                    hi = max(lo, hi)
                    rec_cd = round(random.uniform(lo, hi), 1) if hi > lo else lo
                breaker["recommended_cooldown_sec"] = rec_cd
                breaker["recommended_silent_until_iso"] = iso_now(ts + rec_cd)
                mins_cd = round(rec_cd / 60.0, 1)
                if "建议停" not in eff_reason and "冷静期" not in eff_reason and "45" not in eff_reason and "静默" not in eff_reason:
                    breaker["reason"] = (
                        f"{eff_reason}；Tier 1 触发 WAF/403，冷静期 {mins_cd} 分钟（45–60 分钟随机，至少至 {breaker['recommended_silent_until_iso']}）后再人工检查恢复。"
                    ).lstrip("；")
        if detected_waf:
            data["last_waf_cooldown_until_ts"] = ts + rec_cd
            breaker["silence_until_ts"] = ts + rec_cd
            breaker["until_ts"] = ts + rec_cd
            breaker["until_iso"] = iso_now(ts + rec_cd)
        else:
            breaker["silence_until_ts"] = self._silence_until(data)
        data["breaker"] = breaker
        self.save(data)

    def trip_model_breaker(self, pool: str, reason: str, until_ts: float | None = None) -> None:
        data = self.load()
        ts = now_ts()
        u_ts = next_utc_midnight_ts(ts) if until_ts is None else float(until_ts)
        data.setdefault("model_breakers", {})[str(pool)] = {
            "until_ts": u_ts,
            "until_iso": iso_now(u_ts),
            "reason": reason,
            "tripped_at": iso_now(ts),
        }
        self.save(data)

    @staticmethod
    def _silence_until(data: dict[str, Any]) -> float:
        breaker = data.get("breaker") or {}
        stored = breaker.get("silence_until_ts")
        if stored is not None:
            return float(stored)
        legacy = breaker.get("recommended_silent_until_iso")
        if isinstance(legacy, str):
            with contextlib.suppress(ValueError):
                return datetime.fromisoformat(legacy).timestamp()
        return 0.0

    def network_block(self) -> tuple[int, str] | None:
        """Shared read-only gate for browser startup, probes and CLI calls."""
        data = self.load()
        br = data.get("breaker") or {}
        current = now_ts()
        silence_until = self._silence_until(data)
        if silence_until > current:
            return EXIT_AUTH_OR_CAPTCHA, f"WAF 静默期至 {iso_now(silence_until)}：{br.get('reason', '')}"
        if br.get("requires_manual_reset"):
            return EXIT_AUTH_OR_CAPTCHA, f"Flow 熔断待人工复位：{br.get('reason', '')}"
        if br.get("active") and float(br.get("until_ts") or 0) > current:
            return EXIT_TRAFFIC_CAP, f"Flow 限流冷却中：{br.get('reason', '')}"
        return None

    def reset_breaker(self, pool: str = "", *, force: bool = False) -> None:
        data = self.load()
        silent_until = self._silence_until(data)
        if not pool and not force and silent_until > now_ts():
            raise ValueError(f"WAF 静默期至 {iso_now(silent_until)}，暂不可复位")
        if pool:
            (data.get("model_breakers") or {}).pop(pool, None)
        else:
            data["breaker"] = {
                "active": False,
                "requires_manual_reset": False,
                "until_ts": 0.0,
                "until_iso": "",
                "reason": "",
                "tripped_at": "",
                "reset_at": iso_now(),
                "content_policy_cleared_ts": time.time(),
            }
            data["upload_breaker"] = {
                "active": False,
                "until_ts": 0.0,
                "until_iso": "",
                "reason": "",
                "tripped_at": "",
            }
            data["rate_limit_timestamps"] = []
            data["upload_rate_limit_timestamps"] = []
            data["model_breakers"] = {}
        self.save(data)


FlowTrafficGovernor = TrafficGovernor


def resolve_default_gflow_profile_offline(explicit: str = "") -> str:
    """按 gflow_cli/profile_store.py 规则无子进程解析有效默认 profile。"""
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    env_p = os.environ.get("GFLOW_CLI_PROFILE", "").strip()
    if env_p:
        return env_p
    env_home = os.environ.get("GFLOW_CLI_HOME", "").strip()
    if env_home:
        home = Path(env_home).expanduser()
    elif sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        home = base / "ffroliva" / "gflow-cli"
    elif sys.platform == "darwin":
        home = Path.home() / "Library" / "Application Support" / "ffroliva" / "gflow-cli"
    else:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
        home = base / "ffroliva" / "gflow-cli"
    cfg = home / "config.toml"
    if cfg.is_file():
        try:
            with cfg.open("rb") as fh:
                parsed = tomllib.load(fh)
            val = parsed.get("default_profile")
            if isinstance(val, str) and val.strip():
                return val.strip()
        except (OSError, tomllib.TOMLDecodeError):
            pass
    if home.is_dir():
        try:
            found = [
                e.name[len("profile_"):]
                for e in sorted(home.iterdir())
                if e.is_dir() and e.name.startswith("profile_") and e.name[len("profile_"):]
            ]
            if len(found) == 1:
                return found[0]
        except OSError:
            pass
    return ""


@dataclass
class UploadEventTracker:
    """请求作用域 SDK structlog 上传/复用回执计数器（零侵入观测真实媒体附着事件）。"""

    confirmed_uploads: int = 0
    deduped_local_refs: int = 0
    existing_image_ref_selections: int = 0
    existing_frame_selections: int = 0
    fallback_upload_triggers: int = 0
    incomplete_uploads: int = 0
    events: list[str] = field(default_factory=list)

    def record(self, event_name: str, event_dict: dict[str, Any]) -> None:
        ev = str(event_name or "").strip()
        if not ev:
            return
        self.events.append(ev)
        if ev in ("ui_automation_video.image_uploaded", "migrated.frame_uploaded"):
            raw_status = event_dict.get("status")
            try:
                status_ok = raw_status is None or (200 <= int(raw_status) < 400)
            except (TypeError, ValueError):
                status_ok = False
            if status_ok:
                self.confirmed_uploads += 1
        elif ev in ("migrated.upload_recovered", "migrated.reference_uploaded"):
            self.confirmed_uploads += 1
        elif ev == "ui_automation_video.reference_deduped_by_filename":
            self.deduped_local_refs += 1
        elif ev == "ui_automation_video.image_ref_selected_existing":
            self.existing_image_ref_selections += 1
        elif ev == "migrated.existing_references_attached":
            try:
                cnt = max(0, int(event_dict.get("count") or 0))
            except (TypeError, ValueError):
                cnt = 0
            self.existing_image_ref_selections += cnt
        elif ev in ("ui_automation_video.frame_ref_attached", "migrated.existing_frame_bound"):
            self.existing_frame_selections += 1
        elif ev in ("ui_automation_video.frame_ref_upload_fallback", "ui_automation_video.image_ref_upload_fallback"):
            self.fallback_upload_triggers += 1
        elif ev in ("ui_automation_video.upload_incomplete", "migrated.upload_readback_unverified"):
            self.incomplete_uploads += 1


_ACTIVE_UPLOAD_TRACKER: contextvars.ContextVar[UploadEventTracker | None] = contextvars.ContextVar(
    "_ACTIVE_UPLOAD_TRACKER", default=None,
)
_ACTIVE_OBSERVER_DEPTH = 0


def _flow_upload_structlog_processor(_logger: Any, _method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    tracker = _ACTIVE_UPLOAD_TRACKER.get()
    if tracker is not None and isinstance(event_dict, dict):
        tracker.record(str(event_dict.get("event") or ""), event_dict)
    return event_dict


@contextlib.contextmanager
def observe_sdk_upload_events(structlog_mod: Any = None):
    """在单次 SDK 调用作用域内通过 structlog processor 无侵入监听真实上传/回退/复用事件。"""
    global _ACTIVE_OBSERVER_DEPTH
    tracker = UploadEventTracker()
    if structlog_mod is None:
        with contextlib.suppress(ImportError):
            import structlog as structlog_mod  # type: ignore[no-redef]
    token = _ACTIVE_UPLOAD_TRACKER.set(tracker)
    saved_cfg: dict[str, Any] | None = None
    installed = False
    if structlog_mod is not None and hasattr(structlog_mod, "get_config") and hasattr(structlog_mod, "configure"):
        try:
            if _ACTIVE_OBSERVER_DEPTH == 0:
                cfg = dict(structlog_mod.get_config())
                saved_cfg = {
                    "processors": list(cfg.get("processors") or []),
                    "wrapper_class": cfg.get("wrapper_class"),
                }
                procs = [p for p in saved_cfg["processors"] if p is not _flow_upload_structlog_processor]
                new_kw: dict[str, Any] = {"processors": [_flow_upload_structlog_processor, *procs]}
                if hasattr(structlog_mod, "make_filtering_bound_logger"):
                    new_kw["wrapper_class"] = structlog_mod.make_filtering_bound_logger(20)
                structlog_mod.configure(**new_kw)
            _ACTIVE_OBSERVER_DEPTH += 1
            installed = True
        except Exception:
            saved_cfg = None
            installed = False
    try:
        yield tracker
    finally:
        _ACTIVE_UPLOAD_TRACKER.reset(token)
        if installed:
            _ACTIVE_OBSERVER_DEPTH = max(0, _ACTIVE_OBSERVER_DEPTH - 1)
            if _ACTIVE_OBSERVER_DEPTH == 0 and saved_cfg is not None:
                with contextlib.suppress(Exception):
                    structlog_mod.configure(
                        processors=saved_cfg["processors"],
                        wrapper_class=saved_cfg["wrapper_class"],
                    )


_SHA256_HEX_GUARD_RE = re.compile(r"^[0-9a-f]{64}$")


def _default_gflow_cli_home_dir() -> Path:
    env_home = os.environ.get("GFLOW_CLI_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        return base / "ffroliva" / "gflow-cli"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "ffroliva" / "gflow-cli"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
    return base / "ffroliva" / "gflow-cli"


def _resolve_readonly_gflow_db(explicit: str | Path | None = None) -> Path | None:
    if explicit is not None and str(explicit).strip():
        raw = str(explicit).strip()
        if raw.lower() in {"none", "off", "disable", "disabled"}:
            return None
        cand = Path(raw).expanduser()
        return cand.resolve() if cand.is_file() else None
    for env_key in ("GFLOW_CLI_DB_PATH", "GFLOW_DB_PATH"):
        env_raw = os.environ.get(env_key, "").strip()
        if env_raw:
            if env_raw.lower() in {"none", "off", "disable", "disabled"}:
                return None
            cand = Path(env_raw).expanduser()
            return cand.resolve() if cand.is_file() else None
    cand = _default_gflow_cli_home_dir() / "gflow.db"
    try:
        return cand.resolve() if cand.is_file() else None
    except OSError:
        return None


def _sqlite_ro_uri(db_path: Path) -> str:
    raw_str = str(db_path)
    if sys.platform == "win32" and (raw_str.startswith("\\\\") or raw_str.startswith("//")):
        trimmed = raw_str.replace("\\", "/").lstrip("/")
        return f"file:////{urllib.parse.quote(trimmed, safe='/')}?mode=ro"
    posix = db_path.as_posix()
    if posix.startswith("/"):
        return f"file:{urllib.parse.quote(posix, safe='/')}?mode=ro"
    return f"file:///{urllib.parse.quote(posix, safe='/:')}?mode=ro"


def count_verified_uuid_fallback_uploads(
    media_inputs: Any,
    *,
    profile: str = "",
    db_path: str | Path | None = None,
    use_gflow_db: bool = True,
    runtime_records: dict[str, list[tuple[str, str]]] | None = None,
    sha_cache: dict[Any, str] | None = None,
) -> int:
    """统计含校验通过本地副本（SDK 允许触发 frame_ref_upload_fallback / image_ref_upload_fallback）的站内 UUID 槽位数。"""
    uuid_slots = [str(v).strip().lower() for v in (media_inputs or ()) if is_media_uuid(str(v or "").strip())]
    if not uuid_slots:
        return 0
    cache = sha_cache if sha_cache is not None else {}

    def _file_sha_ok(path_str: str, expected_sha: str, expected_size: int | None = None) -> bool:
        s_exp = str(expected_sha or "").strip().lower()
        if not _SHA256_HEX_GUARD_RE.fullmatch(s_exp):
            return False
        p = Path(path_str)
        try:
            if not p.is_file():
                return False
            st = p.stat()
            if expected_size is not None and int(expected_size) >= 0 and st.st_size != int(expected_size):
                return False
            ck = (str(p.resolve()), st.st_size, st.st_mtime_ns)
        except OSError:
            return False
        cur = cache.get(ck)
        if cur is None:
            try:
                h = hashlib.sha256()
                with p.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(65536), b""):
                        h.update(chunk)
                cur = h.hexdigest().lower()
            except OSError:
                cur = ""
            cache[ck] = cur
        return cur == s_exp

    verified_uuids: set[str] = set()
    if runtime_records:
        for uid_low in set(uuid_slots):
            for lp_str, rec_sha in (runtime_records.get(uid_low) or []):
                if lp_str and _file_sha_ok(lp_str, rec_sha):
                    verified_uuids.add(uid_low)
                    break

    remaining = sorted(set(uuid_slots) - verified_uuids)
    if remaining and use_gflow_db:
        resolved_db = _resolve_readonly_gflow_db(db_path)
        if resolved_db is not None:
            eff_profile = str(profile or "").strip() or resolve_default_gflow_profile_offline("")
            uri = _sqlite_ro_uri(resolved_db)
            try:
                with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
                    cur = conn.cursor()
                    lf_cols = {str(r[1]).lower() for r in cur.execute("PRAGMA table_info(local_files)").fetchall()}
                    placeholders = ",".join("?" for _ in remaining)
                    where_parts = [f"LOWER(a.flow_media_id) IN ({placeholders})", "a.kind = 'image'"]
                    params: list[Any] = list(remaining)
                    if eff_profile:
                        where_parts.append("a.profile_name = ?")
                        params.append(eff_profile)
                        if "profile_name" in lf_cols:
                            where_parts.append("lf.profile_name = ?")
                            params.append(eff_profile)
                    if "superseded_at" in lf_cols:
                        where_parts.append("lf.superseded_at IS NULL")
                    if "storage_provider" in lf_cols:
                        where_parts.append("lf.storage_provider IS NULL")
                    sel_bytes = "lf.bytes" if "bytes" in lf_cols else "NULL"
                    sql = (
                        f"SELECT LOWER(a.flow_media_id), lf.path, lf.sha256, {sel_bytes} "
                        f"FROM assets AS a INNER JOIN local_files AS lf ON lf.asset_id = a.id "
                        f"WHERE {' AND '.join(where_parts)}"
                    )
                    for mid_low, lf_path, lf_sha, lf_bytes in cur.execute(sql, tuple(params)).fetchall():
                        u_key = str(mid_low or "").strip().lower()
                        if u_key and u_key not in verified_uuids and lf_path:
                            if _file_sha_ok(str(lf_path), str(lf_sha or ""), lf_bytes):
                                verified_uuids.add(u_key)
            except (sqlite3.Error, OSError):
                pass

    return sum(1 for u in uuid_slots if u in verified_uuids)
